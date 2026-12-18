from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.time_utils import to_utc, utc_now
from app.models.system import NotificationEvent
from app.websocket.hub import publish_ws_event


class NotificationType(StrEnum):
    NEW_OPPORTUNITY = "NEW_OPPORTUNITY"
    GAMMA_BLAST_ALERT = "GAMMA_BLAST_ALERT"
    OPPORTUNITY_REJECTED = "OPPORTUNITY_REJECTED"
    TRADE_APPROVAL_PENDING = "TRADE_APPROVAL_PENDING"
    APPROVAL_EXPIRED = "APPROVAL_EXPIRED"
    ORDER_ACCEPTED = "ORDER_ACCEPTED"
    ORDER_REJECTED = "ORDER_REJECTED"
    ORDER_PARTIALLY_FILLED = "ORDER_PARTIALLY_FILLED"
    STOP_LOSS_TRIGGERED = "STOP_LOSS_TRIGGERED"
    TARGET_REACHED = "TARGET_REACHED"
    DAILY_RISK_APPROACHED = "DAILY_RISK_APPROACHED"
    DAILY_RISK_LOCKOUT = "DAILY_RISK_LOCKOUT"
    BROKER_DISCONNECTED = "BROKER_DISCONNECTED"
    MARKET_DATA_STALE = "MARKET_DATA_STALE"
    NVIDIA_NIM_UNAVAILABLE = "NVIDIA_NIM_UNAVAILABLE"
    TRADING_SESSION_CLOSED = "TRADING_SESSION_CLOSED"
    SCRIP_MASTER_UPDATE = "SCRIP_MASTER_UPDATE"


class NotificationChannel(ABC):
    """Extensible delivery interface so Telegram or email channels can plug in cleanly."""

    channel_name: str = "base"

    @abstractmethod
    async def send(self, event: NotificationEvent) -> None: ...


class InAppWebSocketChannel(NotificationChannel):
    channel_name = "in_app"

    async def send(self, event: NotificationEvent) -> None:
        if event.user_id is None:
            return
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


class NotificationService:
    """Deduplicated in-app notification manager with pluggable delivery channels."""

    def __init__(self, channels: list[NotificationChannel] | None = None) -> None:
        if channels is not None:
            self.channels = channels
            return
        resolved: list[NotificationChannel] = [InAppWebSocketChannel()]
        settings = get_settings()
        if (
            settings.telegram_enabled
            and (settings.telegram_bot_token or "").strip()
            and (settings.telegram_chat_id or "").strip()
        ):
            from app.notifications.telegram import TelegramNotificationChannel

            resolved.append(TelegramNotificationChannel())
        self.channels = resolved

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
        for ch in self.channels:
            await ch.send(event)
        return event
