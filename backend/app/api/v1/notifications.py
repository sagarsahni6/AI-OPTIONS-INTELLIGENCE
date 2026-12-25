from __future__ import annotations

import hmac
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Header, Query
from sqlalchemy import desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole, get_settings
from app.core.exceptions import AppError, NotFoundError, SafetyViolationError
from app.core.locks import acquire_sqlite_write_lock
from app.core.logging import get_logger
from app.core.time_utils import to_utc, utc_now
from app.database.session import get_db_session
from app.models.paper import PaperAccount, PaperPosition
from app.models.system import NotificationEvent
from app.models.user import User
from app.notifications.dispatcher import deliver_event_now, delivery_health
from app.notifications.scanner import run_trade_suggestion_scan
from app.notifications.service import NotificationService, NotificationType, telegram_configured
from app.notifications.telegram import (
    TelegramNotificationChannel,
    consume_action_token,
    peek_action_token,
    sender_is_allowed,
    verify_telegram_action,
)
from app.paper_trading.engine import PaperTradingEngine

logger = get_logger(__name__)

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
    async with acquire_sqlite_write_lock(db):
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
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    s = get_settings()
    configured = telegram_configured()
    warning: str | None = None
    if s.telegram_enabled and not configured:
        warning = (
            "Telegram is enabled but not fully configured (bot token and/or chat id missing) — "
            "alerts will not be delivered."
        )
    health = await delivery_health(db)
    webhook = await TelegramNotificationChannel().webhook_info() if configured else {"registered": False, "url": None}
    return {
        "in_app_enabled": True,
        "telegram_enabled": bool(s.telegram_enabled),
        "telegram_configured": configured,
        "telegram_webhook_secret_set": bool((s.telegram_webhook_secret or "").strip()),
        "telegram_webhook_registered": bool(webhook.get("registered")),
        "telegram_webhook_url": webhook.get("url"),
        "telegram_warning": warning,
        **health,
    }


@router.post("/telegram/test")
async def send_telegram_test_alert(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    if not telegram_configured():
        raise SafetyViolationError(
            "Telegram notifications are not enabled/configured",
            code="TELEGRAM_NOT_CONFIGURED",
        )
    ev = await NotificationService().emit(
        db,
        user_id=current_user.id,
        event_type=NotificationType.NEW_OPPORTUNITY,
        severity="INFO",
        title="Telegram Connectivity Test",
        message="AI Options Intelligence notifications verified cleanly.",
        dedup_key=f"tg-test-{utc_now().strftime('%Y%m%d%H%M%S%f')}",
    )
    await db.commit()
    if ev is None:
        return {"sent": False, "channel": "telegram", "error": "duplicate test suppressed"}
    # Report the real Bot API outcome, not merely that the event was queued.
    result = await deliver_event_now(db, ev)
    if result is None:
        return {"sent": False, "channel": "telegram", "error": "no delivery row created"}
    return {
        "sent": result.ok,
        "channel": "telegram",
        "status_code": result.status_code,
        "error": result.error,
        "provider_message_id": result.provider_message_id,
    }


@router.post("/telegram/register-webhook")
async def register_telegram_webhook(
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN))],
) -> dict[str, Any]:
    result = await TelegramNotificationChannel().register_webhook()
    return {"registered": result.ok, "error": result.error, "status_code": result.status_code}


async def _handle_bot_command(db: AsyncSession, chat_id: str, text: str) -> dict[str, Any]:
    """Read-only bot commands behind the sender allowlist."""
    cmd = text.strip().split()[0].lower() if text.strip() else ""
    channel = TelegramNotificationChannel()
    if cmd in {"/status", "/start", "/help"}:
        from app.notifications.health import recorder_last_bar_age_seconds

        settings = get_settings()
        broker_note = "connected"
        try:
            await get_broker_adapter().get_funds()
        except Exception as exc:
            broker_note = f"FAILED ({str(exc)[:80]})"
        age = await recorder_last_bar_age_seconds(db)
        recorder_note = "no bars yet" if age is None else f"last bar {int(age // 60)} min ago"
        open_paper = int(
            await db.scalar(select(func.count(PaperPosition.id)).where(PaperPosition.status == "OPEN")) or 0
        )
        reply = (
            f"🤖 <b>AI Options Intelligence</b>\n"
            f"Mode: {settings.trading_mode.value} · "
            f"Live exec: {'on' if settings.live_execution_enabled else 'locked'}\n"
            f"Broker: {broker_note}\nRecorder: {recorder_note}\nOpen paper positions: {open_paper}\n"
            f"Commands: /status · /positions · /shadow"
        )
        await channel.send_text(chat_id, reply)
        return {"ok": True, "command": cmd}
    if cmd == "/positions":
        rows = (
            await db.scalars(
                select(PaperPosition)
                .where(PaperPosition.status == "OPEN")
                .order_by(PaperPosition.opened_at.desc())
                .limit(20)
            )
        ).all()
        if not rows:
            reply = "No open paper positions."
        else:
            lines = ["📊 <b>Open paper positions</b>"]
            for p in rows:
                lines.append(
                    f"• <code>{p.trading_symbol}</code> {p.side} {p.quantity} @ ₹{p.average_entry_price} "
                    f"(LTP ₹{p.current_price}, uPnL ₹{p.unrealized_pnl_inr})"
                )
            reply = "\n".join(lines)
        await channel.send_text(chat_id, reply)
        return {"ok": True, "command": cmd}
    if cmd == "/shadow":
        from app.shadow.service import shadow_summary

        summary = await shadow_summary(db)
        validation = summary.get("validation") or {}
        gates = validation.get("gates") or {}
        reply = (
            f"🧪 <b>Shadow validation</b>\n"
            f"Days {gates.get('days', {}).get('current', 0)}/42 · "
            f"Trades {gates.get('trades', {}).get('current', 0)}/50\n"
            f"Expectancy: {validation.get('net_expectancy_inr')} · Max DD: {validation.get('max_drawdown_pct')}%\n"
            f"Candidates: {summary.get('total_candidates', 0)} · "
            f"Settled: {(summary.get('by_status') or {}).get('SETTLED', 0)}"
        )
        await channel.send_text(chat_id, reply)
        return {"ok": True, "command": cmd}
    return {"ok": True, "ignored": True}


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

    channel = TelegramNotificationChannel()

    # Plain messages: handle read-only commands, ack-and-ignore everything else
    # (HTTP 200 so Telegram does not retry).
    message = payload.get("message") or {}
    if message and not payload.get("callback_query"):
        from_id = (message.get("from") or {}).get("id")
        chat_id = (message.get("chat") or {}).get("id")
        if not sender_is_allowed(from_id=from_id, chat_id=chat_id):
            logger.warning("telegram_webhook_sender_rejected", kind="message")
            return {"ok": False, "reason": "SENDER_NOT_ALLOWED"}
        return await _handle_bot_command(db, str(chat_id), str(message.get("text") or ""))

    cb = payload.get("callback_query") or {}
    cb_id = str(cb.get("id") or "")
    cb_data = str(cb.get("data") or "")
    from_id = (cb.get("from") or {}).get("id")
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    message_id = msg.get("message_id")

    async def _ack(text: str) -> None:
        if cb_id:
            await channel.answer_callback_query(cb_id, text)
        if chat_id is not None and message_id is not None:
            await channel.retire_message_buttons(str(chat_id), int(message_id))

    # One-time DB tokens (current buttons) or v2 signed payloads (fallback).
    # Peek first: a rejected sender must not burn a legitimate token.
    verified_action: str | None = None
    token_row = None
    if cb_data.startswith("T:"):
        token_row = await peek_action_token(db, cb_data)
        if token_row is None:
            await _ack("This button has expired or was already used.")
            return {"ok": False, "reason": "TOKEN_INVALID_OR_EXPIRED"}
        verified_action = token_row.action
    else:
        verified_action = verify_telegram_action(cb_data, expected_secret)
        if verified_action is None:
            logger.warning("telegram_webhook_signature_invalid")
            await _ack("This button is no longer valid.")
            return {"ok": False, "reason": "SIGNATURE_INVALID_OR_EXPIRED"}

    # Approvals are never executable from chat, regardless of sender.
    if verified_action.startswith(("APPROVE:", "APPROVE_PROPOSAL:", "REJECT_PROPOSAL:")):
        raise SafetyViolationError(
            "Trade approvals/rejections require explicit confirmation on /approvals, not a chat tap alone.",
            code="APP_CONFIRMATION_REQUIRED",
        )

    if not sender_is_allowed(from_id=from_id, chat_id=chat_id):
        logger.warning("telegram_webhook_sender_rejected", kind="callback")
        await _ack("Not authorized.")
        return {"ok": False, "reason": "SENDER_NOT_ALLOWED"}

    if token_row is not None:
        await consume_action_token(db, token_row)

    engine = PaperTradingEngine(get_broker_adapter())
    try:
        if verified_action.startswith("EXIT_PAPER:"):
            pos_id = uuid.UUID(verified_action.split(":", 1)[1])
            pos = await db.get(PaperPosition, pos_id)
            if pos is None:
                await _ack("Position not found (already closed?).")
                return {"ok": False, "reason": "POSITION_NOT_FOUND"}
            if pos.status != "OPEN":
                await _ack("Already exited.")
                return {"ok": True, "action": "EXIT_PAPER", "result": {"status": pos.status, "already_exited": True}}
            acc = await db.get(PaperAccount, pos.paper_account_id)
            if acc is None:
                await _ack("Account not found.")
                return {"ok": False, "reason": "ACCOUNT_NOT_FOUND"}
            res = await engine.exit_position(
                db, user_id=acc.user_id, position_id=pos_id, exit_reason="TELEGRAM_ONE_TAP_EXIT"
            )
            await _ack(f"Exited. Net P&L ₹{res.get('net_pnl_inr')}")
            return {"ok": True, "action": "EXIT_PAPER", "result": res}
        if verified_action.startswith("EXIT_BASKET:"):
            basket_id = uuid.UUID(verified_action.split(":", 1)[1])
            pos = await db.scalar(select(PaperPosition).where(PaperPosition.basket_id == basket_id).limit(1))
            if pos is None:
                await _ack("Basket not found (already closed?).")
                return {"ok": False, "reason": "BASKET_NOT_FOUND"}
            acc = await db.get(PaperAccount, pos.paper_account_id)
            if acc is None:
                await _ack("Account not found.")
                return {"ok": False, "reason": "ACCOUNT_NOT_FOUND"}
            res = await engine.exit_basket(
                db, user_id=acc.user_id, basket_id=basket_id, exit_reason="TELEGRAM_ONE_TAP_EXIT"
            )
            await _ack("Basket exited.")
            return {"ok": True, "action": "EXIT_BASKET", "result": res}
    except AppError as exc:
        # Idempotency: a double-tap on an already-closed position acks cleanly.
        if getattr(exc, "code", "") == "POSITION_CLOSED":
            await _ack("Already exited.")
            return {"ok": True, "reason": "ALREADY_EXITED"}
        raise

    await _ack("Unsupported action.")
    return {"ok": False, "reason": "UNSUPPORTED_ACTION"}
