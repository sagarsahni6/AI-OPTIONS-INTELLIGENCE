from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import to_utc, utc_now
from app.models.system import NotificationDelivery, NotificationEvent
from app.websocket.hub import publish_ws_event

logger = get_logger(__name__)


class NotificationType(StrEnum):
    NEW_OPPORTUNITY = "NEW_OPPORTUNITY"
    GAMMA_BLAST_ALERT = "GAMMA_BLAST_ALERT"
    OPPORTUNITY_REJECTED = "OPPORTUNITY_REJECTED"
    TRADE_APPROVAL_PENDING = "TRADE_APPROVAL_PENDING"
    APPROVAL_REMINDER = "APPROVAL_REMINDER"
    APPROVAL_EXPIRED = "APPROVAL_EXPIRED"
    ORDER_ACCEPTED = "ORDER_ACCEPTED"
    ORDER_REJECTED = "ORDER_REJECTED"
    ORDER_PARTIALLY_FILLED = "ORDER_PARTIALLY_FILLED"
    POSITION_EXITED = "POSITION_EXITED"
    STOP_LOSS_TRIGGERED = "STOP_LOSS_TRIGGERED"
    NEAR_STOP_LOSS = "NEAR_STOP_LOSS"
    TARGET_REACHED = "TARGET_REACHED"
    DAILY_RISK_APPROACHED = "DAILY_RISK_APPROACHED"
    DAILY_RISK_LOCKOUT = "DAILY_RISK_LOCKOUT"
    RISK_ALERT = "RISK_ALERT"
    KILL_SWITCH_ACTIVATED = "KILL_SWITCH_ACTIVATED"
    KILL_SWITCH_DEACTIVATED = "KILL_SWITCH_DEACTIVATED"
    MARGIN_WARNING = "MARGIN_WARNING"
    BROKER_DISCONNECTED = "BROKER_DISCONNECTED"
    BROKER_RECONNECTED = "BROKER_RECONNECTED"
    MARKET_DATA_STALE = "MARKET_DATA_STALE"
    DATA_PIPELINE_STALL = "DATA_PIPELINE_STALL"
    NVIDIA_NIM_UNAVAILABLE = "NVIDIA_NIM_UNAVAILABLE"
    TRADING_SESSION_CLOSED = "TRADING_SESSION_CLOSED"
    SESSION_HEARTBEAT = "SESSION_HEARTBEAT"
    EOD_DIGEST = "EOD_DIGEST"
    SCRIP_MASTER_UPDATE = "SCRIP_MASTER_UPDATE"
    PREDICTOR_FORECAST = "PREDICTOR_FORECAST"
    PREDICTOR_GAP_UPDATE = "PREDICTOR_GAP_UPDATE"


@dataclass(frozen=True)
class DeliveryResult:
    """Outcome of one channel delivery attempt."""

    ok: bool
    status_code: int | None = None
    error: str | None = None
    retry_after_seconds: float | None = None
    provider_message_id: str | None = None
    # True when retrying cannot help (e.g. chat not found, bot blocked).
    permanent: bool = False


class NotificationChannel(ABC):
    """Extensible delivery interface so Telegram or email channels can plug in cleanly."""

    channel_name: str = "base"

    @abstractmethod
    async def send(self, event: NotificationEvent) -> DeliveryResult: ...


class InAppWebSocketChannel(NotificationChannel):
    channel_name = "in_app"

    async def send(self, event: NotificationEvent) -> DeliveryResult:
        if event.user_id is None:
            return DeliveryResult(ok=True)
        await publish_ws_event(
            f"user:{event.user_id}:notifications",
            "NOTIFICATION",
            {
                "id": str(event.id),
                "event_type": event.event_type,
                "severity": event.severity,
                "title": event.title,
                "message": event.message,
                "sent_at": to_utc(event.sent_at).isoformat(),
                "payload": event.payload,
            },
        )
        return DeliveryResult(ok=True)


def telegram_configured() -> bool:
    s = get_settings()
    return bool(s.telegram_enabled and (s.telegram_bot_token or "").strip() and (s.telegram_chat_id or "").strip())


def resolve_channels() -> list[NotificationChannel]:
    """Resolve delivery channels from *current* settings.

    Called on every emit so runtime settings changes (Settings UI, vault
    restore) take effect without a process restart — module-level
    ``NotificationService()`` instances must not freeze stale config.
    """
    resolved: list[NotificationChannel] = [InAppWebSocketChannel()]
    if telegram_configured():
        from app.notifications.telegram import TelegramNotificationChannel

        resolved.append(TelegramNotificationChannel())
    return resolved


class NotificationService:
    """Deduplicated notification manager with a durable delivery outbox.

    ``emit()`` persists the event plus one outbox row per external channel in
    the caller's transaction; the outbox dispatcher (see
    ``app.notifications.dispatcher``) performs the actual sends after commit
    with retry/backoff. Trading paths therefore never block on Telegram and
    never announce rolled-back work. The in-app WebSocket push stays inline.
    """

    def __init__(self, channels: list[NotificationChannel] | None = None) -> None:
        self._explicit_channels = channels

    @property
    def channels(self) -> list[NotificationChannel]:
        if self._explicit_channels is not None:
            return self._explicit_channels
        return resolve_channels()

    async def emit(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        event_type: NotificationType,
        title: str,
        message: str,
        dedup_key: str,
        severity: str = "INFO",
        payload: dict[str, Any] | None = None,
    ) -> NotificationEvent | None:
        existing = await db.scalar(
            select(NotificationEvent).where(
                NotificationEvent.user_id == user_id,
                NotificationEvent.dedup_key == dedup_key,
            )
        )
        if existing is not None:
            return None

        event = NotificationEvent(
            user_id=user_id,
            event_type=event_type.value,
            severity=severity,
            title=title,
            message=message,
            dedup_key=dedup_key,
            channel="in_app",
            is_read=False,
            payload=payload or {},
            sent_at=utc_now(),
        )
        db.add(event)
        await db.flush()

        channels = self.channels
        # Queue external deliveries in the same transaction; the dispatcher
        # only sees the row after the caller commits.
        for ch in channels:
            if ch.channel_name == "in_app":
                continue
            db.add(
                NotificationDelivery(
                    event_id=event.id,
                    channel=ch.channel_name,
                    status="PENDING",
                    attempts=0,
                    next_attempt_at=utc_now(),
                )
            )
        await db.flush()

        for ch in channels:
            if ch.channel_name == "in_app":
                try:
                    await ch.send(event)
                except Exception as exc:  # WS push must never break the caller
                    logger.warning("in_app_notification_push_failed", error=str(exc))
        return event
