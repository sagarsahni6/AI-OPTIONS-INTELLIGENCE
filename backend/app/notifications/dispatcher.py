"""Telegram delivery outbox dispatcher.

Delivers queued ``NotificationDelivery`` rows with:
- exponential backoff honouring Telegram ``retry_after`` on 429,
- per-chat pacing (~1 msg/s per chat, well under Telegram limits),
- coalescing of stale opportunity alerts superseded by a newer one,
- one repeat of unacknowledged CRITICAL alerts after 5 minutes,
- dead-lettering after ``telegram_delivery_max_attempts`` attempts.

Everything here is fail-soft: a dispatcher failure must never affect trading.
"""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import to_utc, utc_now
from app.models.system import NotificationDelivery, NotificationEvent
from app.notifications.service import DeliveryResult, telegram_configured
from app.notifications.telegram import TelegramNotificationChannel

logger = get_logger(__name__)

# Telegram allows ~1 msg/s per chat and ~30 msg/s per bot; stay under both.
_MIN_CHAT_INTERVAL_SECONDS = 1.05
_MAX_GLOBAL_PER_SECOND = 20
_CRITICAL_REPEAT_AFTER_SECONDS = 5 * 60
_COALESCE_EVENT_TYPES = {"NEW_OPPORTUNITY", "GAMMA_BLAST_ALERT"}

_last_send_monotonic: float = 0.0
_pacing_lock = asyncio.Lock()


def _backoff_seconds(attempts: int, retry_after: float | None) -> float:
    if retry_after is not None:
        return min(max(retry_after, 1.0), 300.0)
    return float(min(5.0 * (2 ** max(0, attempts - 1)), 300.0))


async def _pace() -> None:
    """Serialize sends to respect the per-chat Telegram rate limit."""
    global _last_send_monotonic
    async with _pacing_lock:
        now = time.monotonic()
        wait = _MIN_CHAT_INTERVAL_SECONDS - (now - _last_send_monotonic)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_send_monotonic = time.monotonic()


async def _coalesce_superseded(db: AsyncSession, due: list[NotificationDelivery]) -> list[NotificationDelivery]:
    """Drop opportunity alerts superseded by a newer pending one for the same
    user + instrument; only the freshest setup is worth a phone buzz."""
    if len(due) < 2:
        return due
    event_ids = [d.event_id for d in due]
    events = {
        e.id: e for e in (await db.scalars(select(NotificationEvent).where(NotificationEvent.id.in_(event_ids)))).all()
    }
    newest_by_subject: dict[tuple[str, str], NotificationDelivery] = {}
    for delivery in due:
        event = events.get(delivery.event_id)
        if event is None or event.event_type not in _COALESCE_EVENT_TYPES:
            continue
        instrument = str((event.payload or {}).get("instrument") or "")
        key = (str(event.user_id), instrument)
        current = newest_by_subject.get(key)
        if current is None or (
            event.sent_at and events[current.event_id].sent_at and event.sent_at > events[current.event_id].sent_at
        ):
            newest_by_subject[key] = delivery
    keep: list[NotificationDelivery] = []
    for delivery in due:
        event = events.get(delivery.event_id)
        if event is not None and event.event_type in _COALESCE_EVENT_TYPES:
            instrument = str((event.payload or {}).get("instrument") or "")
            if newest_by_subject.get((str(event.user_id), instrument)) is not delivery:
                delivery.status = "COALESCED"
                delivery.last_error = "superseded by a newer opportunity alert"
                continue
        keep.append(delivery)
    return keep


async def _deliver_one(
    db: AsyncSession,
    delivery: NotificationDelivery,
    event: NotificationEvent,
    channel: TelegramNotificationChannel,
    *,
    pace: bool = True,
) -> DeliveryResult:
    if pace:
        await _pace()
    # M-21: CAS-claim the row (PENDING/RETRY -> SENDING) so two dispatcher
    # processes cannot send the same delivery twice.
    claim = await db.execute(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.id == delivery.id,
            NotificationDelivery.status.in_(["PENDING", "RETRY"]),
        )
        .values(status="SENDING", attempts=NotificationDelivery.attempts + 1)
    )
    if (cast("CursorResult[Any]", claim).rowcount or 0) == 0:
        return DeliveryResult(ok=False, error="delivery already claimed by another dispatcher")
    await db.refresh(delivery)
    result = await channel.send(event, db=db)
    now = utc_now()
    if result.ok:
        delivery.status = "DELIVERED"
        delivery.delivered_at = now
        delivery.provider_message_id = result.provider_message_id
        delivery.last_error = None
        delivery.next_attempt_at = None
    else:
        delivery.last_error = (result.error or "delivery failed")[:500]
        max_attempts = get_settings().telegram_delivery_max_attempts
        if result.permanent or delivery.attempts >= max_attempts:
            delivery.status = "DEAD"
            delivery.next_attempt_at = None
            logger.warning(
                "telegram_delivery_dead",
                event_id=str(event.id),
                attempts=delivery.attempts,
                error=delivery.last_error,
            )
        else:
            delivery.status = "RETRY"
            delivery.next_attempt_at = now + timedelta(
                seconds=_backoff_seconds(delivery.attempts, result.retry_after_seconds)
            )
    await db.flush()
    return result


async def deliver_due(
    db: AsyncSession, *, limit: int = 25, channel: TelegramNotificationChannel | None = None
) -> dict[str, int]:
    """Deliver all due outbox rows. Returns outcome counts."""
    counts = {"delivered": 0, "retried": 0, "dead": 0, "coalesced": 0, "skipped": 0}
    if not telegram_configured():
        return counts
    ch = channel or TelegramNotificationChannel()
    now = utc_now()
    due = list(
        (
            await db.scalars(
                select(NotificationDelivery)
                .where(
                    NotificationDelivery.channel == "telegram",
                    NotificationDelivery.status.in_(["PENDING", "RETRY"]),
                    (NotificationDelivery.next_attempt_at.is_(None)) | (NotificationDelivery.next_attempt_at <= now),
                )
                .order_by(NotificationDelivery.created_at.asc())
                .limit(limit)
            )
        ).all()
    )
    if not due:
        return counts
    before = len(due)
    due = await _coalesce_superseded(db, due)
    counts["coalesced"] = before - len(due)
    for delivery in due:
        event = await db.get(NotificationEvent, delivery.event_id)
        if event is None:
            delivery.status = "DEAD"
            delivery.last_error = "parent event missing"
            counts["dead"] += 1
            continue
        result = await _deliver_one(db, delivery, event, ch)
        if result.ok:
            counts["delivered"] += 1
        elif "already claimed" in (result.error or ""):
            counts["skipped"] += 1
        elif delivery.status == "DEAD":
            counts["dead"] += 1
        else:
            counts["retried"] += 1
    await db.commit()
    return counts


async def deliver_event_now(
    db: AsyncSession, event: NotificationEvent, *, channel: TelegramNotificationChannel | None = None
) -> DeliveryResult | None:
    """Attempt immediate delivery of one event's telegram outbox row.

    Used by the connectivity-test endpoint so it can report the real result.
    """
    delivery = await db.scalar(
        select(NotificationDelivery).where(
            NotificationDelivery.event_id == event.id,
            NotificationDelivery.channel == "telegram",
        )
    )
    if delivery is None:
        return None
    ch = channel or TelegramNotificationChannel()
    result = await _deliver_one(db, delivery, event, ch, pace=False)
    await db.commit()
    return result


async def repeat_unacknowledged_criticals(
    db: AsyncSession, *, channel: TelegramNotificationChannel | None = None
) -> int:
    """Re-send CRITICAL alerts once if still unread 5 minutes after delivery."""
    if not telegram_configured():
        return 0
    ch = channel or TelegramNotificationChannel()
    cutoff = utc_now() - timedelta(seconds=_CRITICAL_REPEAT_AFTER_SECONDS)
    rows = list(
        (
            await db.scalars(
                select(NotificationDelivery)
                .join(NotificationEvent, NotificationEvent.id == NotificationDelivery.event_id)
                .where(
                    NotificationDelivery.channel == "telegram",
                    NotificationDelivery.status == "DELIVERED",
                    NotificationDelivery.repeat_count == 0,
                    NotificationDelivery.delivered_at.is_not(None),
                    NotificationDelivery.delivered_at <= cutoff,
                    NotificationEvent.severity == "CRITICAL",
                    NotificationEvent.is_read.is_(False),
                )
                .limit(10)
            )
        ).all()
    )
    repeated = 0
    for delivery in rows:
        event = await db.get(NotificationEvent, delivery.event_id)
        if event is None:
            continue
        delivery.repeat_count += 1
        await db.flush()
        await _pace()
        result = await ch.send(event, db=db)
        if result.ok:
            repeated += 1
    if rows:
        await db.commit()
    return repeated


async def delivery_health(db: AsyncSession) -> dict[str, object]:
    """Aggregate delivery visibility for the channel-status endpoint."""
    rows = list(
        (
            await db.scalars(
                select(NotificationDelivery)
                .where(NotificationDelivery.channel == "telegram")
                .order_by(NotificationDelivery.created_at.desc())
                .limit(200)
            )
        ).all()
    )
    pending = sum(1 for r in rows if r.status in {"PENDING", "RETRY", "SENDING"})
    dead = sum(1 for r in rows if r.status == "DEAD")
    last_success = next((r for r in rows if r.status == "DELIVERED" and r.delivered_at), None)
    last_failure = next((r for r in rows if r.status in {"DEAD", "RETRY"} and r.last_error), None)
    return {
        "pending_deliveries": pending,
        "dead_deliveries": dead,
        "last_delivered_at": to_utc(last_success.delivered_at).isoformat()
        if last_success and last_success.delivered_at
        else None,
        "last_error": last_failure.last_error if last_failure else None,
    }
