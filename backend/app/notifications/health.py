"""Periodic health checks that emit safety alerts (E3/E5).

Broker connectivity, history-recorder freshness, shadow-settlement backlog,
and margin-utilization warnings. Every check is fail-soft and deduplicated
so a persistent fault alerts once per episode, not every poll.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.factory import get_broker_adapter
from app.core.logging import get_logger
from app.core.time_utils import IST, utc_now
from app.models.paper import PaperAccount
from app.models.risk import RiskProfile
from app.models.shadow import ShadowCandidate
from app.notifications.service import NotificationService, NotificationType

logger = get_logger(__name__)

SETTLEMENT_STALE_HOURS = 26  # intraday candidates should settle same day
MARGIN_WARNING_THRESHOLDS = (80, 90)

# Module-level episode state for broker connectivity transitions.
_broker_healthy: bool | None = None


async def _active_user_ids(db: AsyncSession) -> list[uuid.UUID]:
    rows = (await db.scalars(select(RiskProfile.user_id))).all()
    return list(rows)


async def check_broker_health(db: AsyncSession) -> dict[str, Any]:
    """Probe broker connectivity; alert on healthy<->unhealthy transitions."""
    global _broker_healthy
    broker = get_broker_adapter()
    healthy = True
    error: str | None = None
    try:
        await broker.get_funds()
    except Exception as exc:  # broker/session failure is exactly what we alert on
        healthy = False
        error = str(exc)[:300]

    previous = _broker_healthy
    _broker_healthy = healthy
    if previous is None or previous == healthy:
        return {"healthy": healthy, "transition": None, "error": error}

    notifier = NotificationService()
    today = utc_now().astimezone(IST).strftime("%Y%m%d%H%M")
    for user_id in await _active_user_ids(db):
        if not healthy:
            await notifier.emit(
                db,
                user_id=user_id,
                event_type=NotificationType.BROKER_DISCONNECTED,
                severity="CRITICAL",
                title="Broker Disconnected",
                message=f"Broker session check failed: {error or 'unknown error'}. Live orders/exits may be affected.",
                dedup_key=f"broker-down-{today}",
                payload={"error": error},
            )
        else:
            await notifier.emit(
                db,
                user_id=user_id,
                event_type=NotificationType.BROKER_RECONNECTED,
                severity="INFO",
                title="Broker Reconnected",
                message="Broker session check is passing again.",
                dedup_key=f"broker-up-{today}",
            )
    await db.commit()
    return {"healthy": healthy, "transition": "down" if not healthy else "up", "error": error}


async def recorder_last_bar_age_seconds(db: AsyncSession) -> float | None:
    """Age of the freshest recorded chain snapshot, or None when none exists.

    Delegates to the recorder workstream's :func:`get_recorder_health` so
    every consumer (stall alert, digest, notifications API) reads one
    authoritative freshness signal instead of re-deriving it.
    """
    from app.market_data.recorder import get_recorder_health

    health = await get_recorder_health(db)
    age = health.get("last_snapshot_age_seconds")
    return float(age) if age is not None else None


async def check_recorder_stall(db: AsyncSession) -> dict[str, Any]:
    """Alert when the history recorder stalls during market hours.

    Single alert path: delegates to the recorder's own stall check
    (``MARKET_DATA_STALE``, deduped per IST hour) so the recorder loop and
    this notification loop can never double-alert the same stall.
    """
    from app.market_data.recorder import check_recorder_stall as _recorder_stall_check

    health = await _recorder_stall_check(db)
    if not health.get("market_open"):
        return {"checked": False, "reason": "market_closed"}
    return {
        "checked": True,
        "stalled": bool(health.get("stalled")),
        "age_seconds": health.get("last_snapshot_age_seconds"),
        "alert_emitted": bool(health.get("alert_emitted")),
    }


async def check_settlement_backlog(db: AsyncSession) -> dict[str, Any]:
    """Alert when shadow candidates stay OPEN far past their horizon."""
    cutoff = utc_now() - timedelta(hours=SETTLEMENT_STALE_HOURS)
    stale = int(
        await db.scalar(
            select(func.count(ShadowCandidate.id)).where(
                ShadowCandidate.status == "OPEN",
                ShadowCandidate.entry_ts < cutoff,
            )
        )
        or 0
    )
    if stale == 0:
        return {"stale_open": 0}
    today = utc_now().astimezone(IST).strftime("%Y%m%d")
    notifier = NotificationService()
    for user_id in await _active_user_ids(db):
        await notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.DATA_PIPELINE_STALL,
            severity="WARNING",
            title="Shadow Settlement Backlog",
            message=(
                f"{stale} shadow candidate(s) are still OPEN more than "
                f"{SETTLEMENT_STALE_HOURS}h after entry. Settlement may be stalled or missing marks."
            ),
            dedup_key=f"settlement-backlog-{today}",
            payload={"stale_open": stale},
        )
    await db.commit()
    return {"stale_open": stale}


async def _paper_margin_utilization_pct(db: AsyncSession, user_id: uuid.UUID) -> Decimal | None:
    acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
    if acc is None:
        return None
    equity = acc.cash_balance_inr + acc.reserved_margin_inr
    if equity <= 0:
        return None
    return (acc.reserved_margin_inr / equity * Decimal("100")).quantize(Decimal("0.1"))


async def check_margin_warnings(db: AsyncSession) -> dict[str, Any]:
    """Warn when margin utilization crosses 80%/90% (paper account + live funds)."""
    today = utc_now().astimezone(IST).strftime("%Y%m%d")
    notifier = NotificationService()
    warned: list[str] = []
    live_util: Decimal | None = None
    try:
        funds = await get_broker_adapter().get_funds()
        total = funds.net_available_inr + funds.utilized_margin_inr
        if total > 0:
            live_util = (funds.utilized_margin_inr / total * Decimal("100")).quantize(Decimal("0.1"))
    except Exception:
        live_util = None

    for user_id in await _active_user_ids(db):
        utils: list[tuple[str, Decimal]] = []
        paper_util = await _paper_margin_utilization_pct(db, user_id)
        if paper_util is not None:
            utils.append(("PAPER", paper_util))
        if live_util is not None:
            utils.append(("LIVE", live_util))
        for mode, util in utils:
            for threshold in MARGIN_WARNING_THRESHOLDS:
                if util >= Decimal(threshold):
                    ev = await notifier.emit(
                        db,
                        user_id=user_id,
                        event_type=NotificationType.MARGIN_WARNING,
                        severity="CRITICAL" if threshold >= 90 else "WARNING",
                        title=f"Margin Utilization {util}% ({mode})",
                        message=(
                            f"{mode} margin utilization crossed {threshold}% (now {util}%). "
                            "New entries may be rejected; consider reducing exposure."
                        ),
                        dedup_key=f"margin-{mode.lower()}-{threshold}-{today}",
                        payload={"mode": mode, "utilization_pct": str(util), "threshold": threshold},
                    )
                    if ev is not None:
                        warned.append(f"{mode}:{threshold}")
    if warned:
        await db.commit()
    return {"warned": warned}
