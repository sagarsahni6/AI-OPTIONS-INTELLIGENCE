"""Scheduled trader-facing alerts: approval sweeper, 09:00 heartbeat, 15:45 digest.

All functions are idempotent via dedup keys and safe to call repeatedly from
the background alerts loop.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.market_session import is_nse_trading_day
from app.core.time_utils import IST, to_utc, utc_now
from app.models.risk import DailyRiskSnapshot, RiskProfile
from app.models.shadow import ShadowCandidate
from app.models.trading import TradeJournal, TradeProposal
from app.notifications.health import _active_user_ids, recorder_last_bar_age_seconds
from app.notifications.service import NotificationService, NotificationType

logger = get_logger(__name__)

APPROVAL_REMINDER_LEAD_SECONDS = 30


def _proposal_payload(proposal: TradeProposal) -> dict[str, Any]:
    snap = proposal.analysis_snapshot or {}
    return {
        "proposal_id": str(proposal.id),
        "instrument": proposal.underlying_name,
        "trading_symbol": proposal.trading_symbol,
        "strategy_code": snap.get("strategy_code"),
        "side": proposal.side,
        "quantity": proposal.quantity,
        "entry_price": str(proposal.proposed_entry_price),
        "stop_loss_price": str(proposal.stop_loss_price) if proposal.stop_loss_price is not None else None,
        "target_price": str(proposal.target_price) if proposal.target_price is not None else None,
        "max_loss_inr": str(proposal.max_loss_inr),
        "estimated_margin_inr": str(proposal.estimated_margin_inr),
        "margin_is_estimated": bool(proposal.margin_is_estimated),
        "estimated_charges_inr": str(proposal.estimated_charges_inr),
        "reward_to_risk": str(proposal.reward_to_risk) if proposal.reward_to_risk is not None else None,
        "expected_value_inr": snap.get("expected_value_inr"),
        "legs": list(proposal.legs_payload or []),
        "expires_at": to_utc(proposal.expires_at).isoformat(),
    }


async def sweep_approvals(db: AsyncSession) -> dict[str, int]:
    """Remind at T-30s and proactively expire proposals at their deadline."""
    notifier = NotificationService()
    now = utc_now()
    reminded = 0
    expired = 0
    proposals = list(
        (
            await db.scalars(
                select(TradeProposal).where(
                    TradeProposal.status == "PROPOSED",
                    TradeProposal.expires_at <= now + timedelta(seconds=APPROVAL_REMINDER_LEAD_SECONDS),
                )
            )
        ).all()
    )
    for proposal in proposals:
        expires_at = to_utc(proposal.expires_at)
        if expires_at <= now:
            proposal.status = "EXPIRED"
            ev = await notifier.emit(
                db,
                user_id=proposal.user_id,
                event_type=NotificationType.APPROVAL_EXPIRED,
                severity="WARNING",
                title="Trade Approval Expired",
                message=f"Proposal {proposal.trading_symbol} expired before confirmation.",
                dedup_key=f"exp-{proposal.id}",
                payload=_proposal_payload(proposal),
            )
            if ev is not None:
                expired += 1
        else:
            remaining = int((expires_at - now).total_seconds())
            ev = await notifier.emit(
                db,
                user_id=proposal.user_id,
                event_type=NotificationType.APPROVAL_REMINDER,
                severity="WARNING",
                title="Approval Expiring Soon",
                message=f"{proposal.side} {proposal.quantity} {proposal.trading_symbol} expires in {remaining}s.",
                dedup_key=f"proposal-remind-{proposal.id}",
                payload=_proposal_payload(proposal),
            )
            if ev is not None:
                reminded += 1
    if proposals:
        await db.commit()
    return {"reminded": reminded, "expired": expired}


def _next_tuesday_expiry(today: date) -> date:
    """NSE index weekly expiry is Tuesday; holiday shifts are handled by the
    trading-day check at send time (heads-up only, never an order input)."""
    days_ahead = (1 - today.weekday()) % 7  # Tuesday == 1
    candidate = today + timedelta(days=days_ahead)
    if candidate == today:
        return candidate
    return candidate


async def send_session_heartbeat(db: AsyncSession) -> dict[str, Any]:
    """09:00 IST 'armed' ping per active user (trading days only)."""
    today = utc_now().astimezone(IST).date()
    if not is_nse_trading_day(today):
        return {"sent": 0, "reason": "not_trading_day"}
    from app.brokers.factory import get_broker_adapter
    from app.notifications.dispatcher import delivery_health
    from app.notifications.service import telegram_configured

    broker_ok = True
    broker_note = "connected"
    try:
        await get_broker_adapter().get_funds()
    except Exception as exc:
        broker_ok = False
        broker_note = f"FAILED ({str(exc)[:80]})"
    recorder_age = await recorder_last_bar_age_seconds(db)
    recorder_note = "no bars yet" if recorder_age is None else f"last bar {int(recorder_age // 60)} min ago"
    health = await delivery_health(db)
    telegram_note = (
        f"configured, {health['pending_deliveries']} pending, {health['dead_deliveries']} dead"
        if telegram_configured()
        else "NOT configured"
    )

    notifier = NotificationService()
    sent = 0
    for user_id in await _active_user_ids(db):
        profile = await db.scalar(select(RiskProfile).where(RiskProfile.user_id == user_id))
        tier = profile.profile_tier if profile else "STANDARD"
        capital = profile.capital_inr if profile else Decimal("0")
        kill = "ACTIVE" if (profile and profile.kill_switch_active) else "off"
        message = (
            f"Broker: {broker_note} · Recorder: {recorder_note} · "
            f"Tier: {tier} · Capital ₹{capital:,.0f} · Kill switch: {kill} · Telegram: {telegram_note}"
        )
        ev = await notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.SESSION_HEARTBEAT,
            severity="INFO" if broker_ok else "CRITICAL",
            title="Session Armed — 09:00 Check",
            message=message,
            dedup_key=f"heartbeat-{today.isoformat()}",
            payload={"broker_ok": broker_ok, "recorder_age_seconds": recorder_age},
        )
        if ev is not None:
            sent += 1
    if sent:
        await db.commit()
    return {"sent": sent, "broker_ok": broker_ok}


async def send_eod_digest(db: AsyncSession) -> dict[str, Any]:
    """15:45 IST end-of-day digest + session-closed marker (trading days)."""
    today = utc_now().astimezone(IST).date()
    if not is_nse_trading_day(today):
        return {"sent": 0, "reason": "not_trading_day"}
    from app.shadow.service import shadow_summary

    summary = await shadow_summary(db)
    validation = summary.get("validation") or {}
    gates = validation.get("gates") or {}
    settled_today = int(
        await db.scalar(
            select(func.count(ShadowCandidate.id)).where(
                ShadowCandidate.status == "SETTLED",
                ShadowCandidate.settled_at.is_not(None),
                func.date(ShadowCandidate.settled_at) == today,
            )
        )
        or 0
    )
    vetoed_today = int(
        await db.scalar(
            select(func.count(ShadowCandidate.id)).where(
                ShadowCandidate.decision.in_(["VETOED", "REJECTED", "WAIT"]),
                func.date(ShadowCandidate.entry_ts) == today,
            )
        )
        or 0
    )
    scalp_bits = []
    for row in summary.get("scalp_gate") or []:
        scalp_bits.append(f"{row['strategy_code']} {row['settled_samples']}/{row['required_samples']}")
    tomorrow = today + timedelta(days=1)
    expiry = _next_tuesday_expiry(today)
    expiry_note = ""
    if tomorrow == expiry:
        expiry_note = " Tomorrow is Tuesday 0DTE expiry."
    elif expiry == today:
        expiry_note = " Today was expiry day."

    expectancy = validation.get("net_expectancy_inr")
    expectancy_txt = f"₹{expectancy}" if expectancy is not None else "unavailable (no settled paper trades)"
    dd = validation.get("max_drawdown_pct")
    dd_txt = f"{dd}%" if dd is not None else "unavailable"

    notifier = NotificationService()
    sent = 0
    for user_id in await _active_user_ids(db):
        snap = await db.scalar(
            select(DailyRiskSnapshot).where(
                DailyRiskSnapshot.user_id == user_id,
                DailyRiskSnapshot.trading_date == today,
                DailyRiskSnapshot.execution_mode == "PAPER",
            )
        )
        day_pnl = snap.realized_pnl_inr if snap else Decimal("0.00")
        trades_today = int(
            await db.scalar(
                select(func.count(TradeJournal.id)).where(
                    TradeJournal.user_id == user_id,
                    func.date(TradeJournal.exit_ts) == today,
                )
            )
            or 0
        )
        message = (
            f"Paper P&L today ₹{day_pnl:,.2f} · Trades closed {trades_today} · "
            f"Shadow settled today {settled_today} · Vetoed/wait today {vetoed_today} · "
            f"Gates: days {gates.get('days', {}).get('current', 0)}/42, "
            f"trades {gates.get('trades', {}).get('current', 0)}/50 · "
            f"Expectancy {expectancy_txt} · Max DD {dd_txt}"
        )
        if scalp_bits:
            message += f" · Scalp unlock: {'; '.join(scalp_bits)}"
        message += expiry_note
        ev = await notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.EOD_DIGEST,
            severity="INFO",
            title="End of Day — Shadow Scoreboard",
            message=message,
            dedup_key=f"eod-digest-{today.isoformat()}",
            payload={
                "day_pnl_inr": str(day_pnl),
                "trades_today": trades_today,
                "settled_today": settled_today,
                "vetoed_today": vetoed_today,
                "validation": validation,
            },
        )
        if ev is not None:
            sent += 1
        await notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.TRADING_SESSION_CLOSED,
            severity="INFO",
            title="Trading Session Closed",
            message=f"NSE session for {today.isoformat()} has closed.",
            dedup_key=f"session-closed-{today.isoformat()}",
        )
    if sent:
        await db.commit()
    return {"sent": sent}
