from __future__ import annotations

import hmac
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Header, Query
from sqlalchemy import desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole, get_settings
from app.core.exceptions import NotFoundError, SafetyViolationError
from app.core.time_utils import to_utc, utc_now
from app.database.session import get_db_session
from app.models.paper import PaperAccount, PaperPosition
from app.models.system import NotificationEvent
from app.models.user import User
from app.notifications.scanner import run_trade_suggestion_scan
from app.notifications.service import NotificationService, NotificationType
from app.notifications.telegram import TelegramNotificationChannel, verify_telegram_action
from app.paper_trading.engine import PaperTradingEngine

router = APIRouter(prefix="/notifications", tags=["Notifications"])


@router.get("")
async def list_notifications(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=30, ge=1, le=100),
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(NotificationEvent)
            .where(NotificationEvent.user_id == current_user.id)
            .order_by(desc(NotificationEvent.sent_at))
            .limit(limit)
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "event_type": r.event_type,
            "severity": r.severity,
            "title": r.title,
            "message": r.message,
            "payload": r.payload or {},
            "is_read": r.is_read,
            "sent_at": to_utc(r.sent_at).isoformat(),
        }
        for r in rows
    ]


@router.post("/{notification_id}/read")
async def mark_notification_read(
    notification_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    row = await db.scalar(
        select(NotificationEvent).where(
            NotificationEvent.id == notification_id,
            NotificationEvent.user_id == current_user.id,
        )
    )
    if row is None:
        raise NotFoundError("Notification", str(notification_id))
    row.is_read = True
    await db.commit()
    return {"id": str(row.id), "is_read": True}


@router.post("/read-all")
async def mark_all_notifications_read(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    res = await db.execute(
        update(NotificationEvent)
        .where(
            NotificationEvent.user_id == current_user.id,
            NotificationEvent.is_read.is_(False),
        )
        .values(is_read=True)
    )
    await db.commit()
    return {"marked_read": int(getattr(res, "rowcount", 0) or 0)}


@router.post("/scan-now")
async def trigger_trade_suggestion_scan_now(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Run watchlist strategy + AI trade suggestion scan immediately and push notifications."""
    out = await run_trade_suggestion_scan(
        timeframe="5m",
        force=True,
        target_user_id=current_user.id,
        db=db,
    )
    return {
        "scanned_instruments": out["scanned_instruments"],
        "ai_analyzed_count": out["ai_analyzed_count"],
        "notifications_emitted": out["notifications_emitted"],
    }


@router.get("/channels/status")
async def get_notification_channel_status(
    _user: Annotated[User, Depends(get_current_user)],
) -> dict[str, Any]:
    s = get_settings()
    return {
        "in_app_enabled": True,
        "telegram_enabled": bool(s.telegram_enabled),
        "telegram_configured": bool((s.telegram_bot_token or "").strip() and (s.telegram_chat_id or "").strip()),
        "telegram_webhook_secret_set": bool((s.telegram_webhook_secret or "").strip()),
    }


@router.post("/telegram/test")
async def send_telegram_test_alert(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    s = get_settings()
    if not (s.telegram_enabled and (s.telegram_bot_token or "").strip() and (s.telegram_chat_id or "").strip()):
        raise SafetyViolationError(
            "Telegram notifications are not enabled/configured",
            code="TELEGRAM_NOT_CONFIGURED",
        )
    ev = await NotificationService(channels=[TelegramNotificationChannel()]).emit(
        db,
        user_id=current_user.id,
        event_type=NotificationType.NEW_OPPORTUNITY,
        severity="INFO",
        title="Telegram Connectivity Test",
        message="AI Options Intelligence notifications verified cleanly.",
        dedup_key=f"tg-test-{utc_now().strftime('%Y%m%d%H%M%S%f')}",
    )
    await db.commit()
    return {"sent": ev is not None, "channel": "telegram"}


@router.post("/telegram/webhook")
async def telegram_callback_webhook(
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: dict[str, Any] = Body(...),
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, Any]:
    s = get_settings()
    expected_secret = (s.telegram_webhook_secret or "").strip()
    if (
        not expected_secret
        or not x_telegram_bot_api_secret_token
        or not hmac.compare_digest(x_telegram_bot_api_secret_token, expected_secret)
    ):
        raise SafetyViolationError("Invalid Telegram webhook secret token", code="TELEGRAM_WEBHOOK_UNAUTHORIZED")

    cb = payload.get("callback_query") or {}
    cb_data = str(cb.get("data") or "")
    sig_secret = expected_secret or s.jwt_secret_key
    verified_action = verify_telegram_action(cb_data, sig_secret)
    if verified_action is None:
        raise SafetyViolationError("Invalid or tampered callback signature", code="TELEGRAM_SIGNATURE_INVALID")

    engine = PaperTradingEngine(get_broker_adapter())
    if verified_action.startswith("EXIT_PAPER:"):
        pos_id = uuid.UUID(verified_action.split(":", 1)[1])
        pos = await db.get(PaperPosition, pos_id)
        if pos is None:
            raise NotFoundError("PaperPosition", str(pos_id))
        acc = await db.get(PaperAccount, pos.paper_account_id)
        if acc is None:
            raise NotFoundError("PaperAccount", str(pos.paper_account_id))
        res = await engine.exit_position(
            db, user_id=acc.user_id, position_id=pos_id, exit_reason="TELEGRAM_ONE_TAP_EXIT"
        )
        return {"ok": True, "action": "EXIT_PAPER", "result": res}
    if verified_action.startswith("EXIT_BASKET:"):
        basket_id = uuid.UUID(verified_action.split(":", 1)[1])
        pos = await db.scalar(select(PaperPosition).where(PaperPosition.basket_id == basket_id).limit(1))
        if pos is None:
            raise NotFoundError("PaperBasket", str(basket_id))
        acc = await db.get(PaperAccount, pos.paper_account_id)
        if acc is None:
            raise NotFoundError("PaperAccount", str(pos.paper_account_id))
        res = await engine.exit_basket(
            db, user_id=acc.user_id, basket_id=basket_id, exit_reason="TELEGRAM_ONE_TAP_EXIT"
        )
        return {"ok": True, "action": "EXIT_BASKET", "result": res}

    if verified_action.startswith(("APPROVE:", "APPROVE_PROPOSAL:", "REJECT_PROPOSAL:")):
        raise SafetyViolationError(
            "Trade approvals/rejections require MFA step-up on /approvals, not a chat tap alone.",
            code="MFA_STEP_UP_REQUIRED",
        )
    return {"ok": False, "reason": "UNSUPPORTED_ACTION"}
