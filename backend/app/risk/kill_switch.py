from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter
from app.core.config import TradingMode, get_settings
from app.core.exceptions import BrokerError
from app.core.logging import get_logger
from app.core.time_utils import IST, utc_now
from app.models.paper import PaperAccount, PaperOrder, PaperPosition
from app.models.risk import DailyRiskSnapshot, KillSwitchEvent, RiskEvent, RiskProfile
from app.models.trading import BrokerOrder, BrokerOrderEvent, Position
from app.notifications.service import NotificationService, NotificationType

logger = get_logger(__name__)


async def get_or_create_risk_profile(db: AsyncSession, user_id: uuid.UUID) -> RiskProfile:
    profile = await db.scalar(select(RiskProfile).where(RiskProfile.user_id == user_id))
    if profile is not None:
        return profile
    # Concurrent first calls (e.g. the dashboard firing heatmap + cockpit together
    # for a brand-new user) can race to insert the unique-per-user profile. Use
    # INSERT ... ON CONFLICT DO NOTHING so the loser neither errors nor rolls
    # back — a rollback would expire every loaded object in the session
    # (including current_user) and surface later as MissingGreenlet.
    insert_fn = pg_insert if db.bind is not None and db.bind.dialect.name == "postgresql" else sqlite_insert
    await db.execute(insert_fn(RiskProfile).values(user_id=user_id).on_conflict_do_nothing(index_elements=["user_id"]))
    profile = await db.scalar(select(RiskProfile).where(RiskProfile.user_id == user_id))
    if profile is None:  # pragma: no cover - row must exist after upsert
        raise RuntimeError("RiskProfile upsert did not produce a row")
    return profile


async def activate_kill_switch(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    trigger_source: str,
    reason: str,
    broker: BrokerAdapter | None = None,
) -> dict[str, Any]:
    """Commit kill_switch_active=True first in its own transaction, then cancel orders safely."""
    profile = await get_or_create_risk_profile(db, user_id)
    profile.kill_switch_active = True
    await record_audit_log(
        db,
        action="KILL_SWITCH_ACTIVATED",
        resource_type="risk_profile",
        actor_user_id=user_id,
        resource_id=str(profile.id),
        details={"trigger_source": trigger_source, "reason": reason, "stage": "FLAG_COMMITTED"},
    )
    # Persist kill-switch activation in its own durable transaction before any broker calls
    await db.commit()

    cancelled_count = 0
    uncertain_count = 0
    uncertain_order_ids: list[str] = []

    # 1. Cancel open paper orders
    paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
    if paper_acc is not None:
        open_paper = (
            await db.scalars(
                select(PaperOrder).where(
                    PaperOrder.paper_account_id == paper_acc.id,
                    PaperOrder.status.in_(["OPEN", "PARTIAL"]),
                )
            )
        ).all()
        for po in open_paper:
            po.status = "CANCELLED"
            po.rejection_reason = f"KILL_SWITCH:{reason}"
            cancelled_count += 1

    # 2. Cancel pending live broker orders — catch per-order errors and never roll back the flag
    pending_live = (
        await db.scalars(
            select(BrokerOrder).where(
                BrokerOrder.user_id == user_id,
                BrokerOrder.status.in_(["PENDING_SUBMIT", "SUBMITTED", "OPEN", "PARTIAL", "TRIGGER_PENDING"]),
            )
        )
    ).all()
    for bo in pending_live:
        if broker is not None and bo.broker_order_id:
            try:
                variety = "STOPLOSS" if bo.order_purpose == "STOPLOSS" else "NORMAL"
                res = await broker.cancel_order(bo.broker_order_id, variety=variety)
                if res.accepted:
                    bo.status = "CANCEL_REQUESTED"
                    cancelled_count += 1
                    db.add(
                        BrokerOrderEvent(
                            broker_order_id_fk=bo.id,
                            event_type="KILL_SWITCH_CANCEL_REQUESTED",
                            status=bo.status,
                            payload={"broker_order_id": bo.broker_order_id, "reason": reason},
                        )
                    )
                else:
                    uncertain_count += 1
                    uncertain_order_ids.append(str(bo.id))
                    bo.status = "UNCERTAIN_RECONCILE"
                    db.add(
                        BrokerOrderEvent(
                            broker_order_id_fk=bo.id,
                            event_type="KILL_SWITCH_CANCEL_UNCERTAIN",
                            status=bo.status,
                            payload={"broker_order_id": bo.broker_order_id, "message": res.message},
                        )
                    )
            except (BrokerError, Exception) as exc:
                uncertain_count += 1
                uncertain_order_ids.append(str(bo.id))
                bo.status = "UNCERTAIN_RECONCILE"
                logger.warning(
                    "kill_switch_cancel_order_failed",
                    order_id=str(bo.id),
                    broker_order_id=bo.broker_order_id,
                    error=str(exc),
                )
                db.add(
                    BrokerOrderEvent(
                        broker_order_id_fk=bo.id,
                        event_type="KILL_SWITCH_CANCEL_ERROR",
                        status=bo.status,
                        payload={"broker_order_id": bo.broker_order_id, "error": str(exc)},
                    )
                )
        else:
            uncertain_count += 1
            uncertain_order_ids.append(str(bo.id))
            bo.status = "UNCERTAIN_RECONCILE"

    # Persist order cancellations before flattening open positions
    await db.commit()

    # 3. Flatten any open live positions using the marketable-limit exit engine
    flattened_positions: list[dict[str, Any]] = []
    flatten_errors: list[str] = []
    if broker is not None:
        from app.execution.live_exit import submit_live_position_exit

        open_pos_ids = (
            await db.scalars(
                select(Position.id).where(
                    Position.user_id == user_id,
                    Position.status == "OPEN",
                )
            )
        ).all()
        for pid in open_pos_ids:
            pos = await db.get(Position, pid)
            if pos is None or pos.status != "OPEN":
                continue
            try:
                flat_res = await submit_live_position_exit(
                    db,
                    broker=broker,
                    pos=pos,
                    user_id=user_id,
                    actor_user_id=user_id,
                    reason=f"KILL_SWITCH:{trigger_source}",
                )
                flattened_positions.append(flat_res)
            except Exception as exc:
                flatten_errors.append(f"{pos.id}:{exc}")
                logger.warning("kill_switch_flatten_failed", position_id=str(pid), error=str(exc))

    db.add(
        KillSwitchEvent(
            user_id=user_id,
            action="ACTIVATED",
            trigger_source=trigger_source,
            reason=reason,
            cancelled_orders_count=cancelled_count,
            occurred_at=utc_now(),
        )
    )
    db.add(
        RiskEvent(
            user_id=user_id,
            event_type="KILL_SWITCH_ACTIVATED",
            severity="CRITICAL",
            message=reason,
            metadata_payload={
                "trigger_source": trigger_source,
                "cancelled_orders_count": cancelled_count,
                "uncertain_cancellations": uncertain_count,
                "uncertain_order_ids": uncertain_order_ids,
                "flattened_positions_count": len(flattened_positions),
                "flatten_errors": flatten_errors,
            },
            occurred_at=utc_now(),
        )
    )
    settings_now = get_settings()
    if (settings_now.live_execution_enabled or settings_now.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED) and (
        trigger_source.upper() != "MANUAL" or uncertain_count > 0 or bool(flatten_errors)
    ):
        from app.strategies.scaling_ladder import trigger_safety_incident_live_lock

        await trigger_safety_incident_live_lock(
            db,
            user_id=user_id,
            incident_code="KILL_SWITCH_INCIDENT",
            reason=f"{trigger_source}: {reason}",
            details={
                "uncertain_cancellations": uncertain_count,
                "flatten_errors": flatten_errors,
            },
        )
    await record_audit_log(
        db,
        action="KILL_SWITCH_CANCELS_RECORDED",
        resource_type="risk_profile",
        actor_user_id=user_id,
        resource_id=str(profile.id),
        details={
            "trigger_source": trigger_source,
            "reason": reason,
            "cancelled_orders_count": cancelled_count,
            "uncertain_cancellations": uncertain_count,
            "uncertain_order_ids": uncertain_order_ids,
            "flattened_positions_count": len(flattened_positions),
            "flattened_positions": flattened_positions,
            "flatten_errors": flatten_errors,
        },
    )
    await NotificationService().emit(
        db,
        user_id=user_id,
        event_type=NotificationType.KILL_SWITCH_ACTIVATED,
        severity="CRITICAL",
        title="Kill Switch Activated",
        message=(
            f"Kill switch activated ({trigger_source}): {reason}. "
            f"Cancelled {cancelled_count} order(s), {uncertain_count} uncertain, "
            f"flattened {len(flattened_positions)} position(s)"
            + (f", {len(flatten_errors)} flatten error(s)" if flatten_errors else "")
            + "."
        ),
        dedup_key=f"kill-switch-on-{utc_now().strftime('%Y%m%d%H%M%S')}",
        payload={
            "trigger_source": trigger_source,
            "reason": reason,
            "cancelled_orders_count": cancelled_count,
            "uncertain_cancellations": uncertain_count,
            "flattened_positions_count": len(flattened_positions),
            "flatten_errors": flatten_errors,
        },
    )
    await db.commit()
    return {
        "kill_switch_active": True,
        "cancelled_orders_count": cancelled_count,
        "uncertain_cancellations": uncertain_count,
        "uncertain_order_ids": uncertain_order_ids,
        "flattened_positions_count": len(flattened_positions),
        "flattened_positions": flattened_positions,
        "flatten_errors": flatten_errors,
        "reason": reason,
    }


async def deactivate_kill_switch(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    reason: str,
) -> dict[str, Any]:
    profile = await get_or_create_risk_profile(db, user_id)
    profile.kill_switch_active = False
    db.add(
        KillSwitchEvent(
            user_id=user_id,
            action="DEACTIVATED",
            trigger_source="MANUAL",
            reason=reason,
            cancelled_orders_count=0,
            occurred_at=utc_now(),
        )
    )
    await record_audit_log(
        db,
        action="KILL_SWITCH_DEACTIVATED",
        resource_type="risk_profile",
        actor_user_id=user_id,
        resource_id=str(profile.id),
        details={"reason": reason},
    )
    await NotificationService().emit(
        db,
        user_id=user_id,
        event_type=NotificationType.KILL_SWITCH_DEACTIVATED,
        severity="WARNING",
        title="Kill Switch Deactivated",
        message=f"Kill switch deactivated: {reason}. Trading guards are back to normal limits.",
        dedup_key=f"kill-switch-off-{utc_now().strftime('%Y%m%d%H%M%S')}",
        payload={"reason": reason},
    )
    await db.commit()
    return {"kill_switch_active": False, "reason": reason}


async def count_open_baskets(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    execution_mode: str,
    paper_account_id: uuid.UUID | None = None,
) -> int:
    """Count open logical positions grouping multi-leg baskets as 1 position."""
    if execution_mode == "PAPER":
        acc_id = paper_account_id
        if acc_id is None:
            acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
            if acc is None:
                return 0
            acc_id = acc.id
        cnt = await db.scalar(
            select(func.count(func.distinct(func.coalesce(PaperPosition.basket_id, PaperPosition.id)))).where(
                PaperPosition.paper_account_id == acc_id,
                PaperPosition.status == "OPEN",
            )
        )
        return int(cnt or 0)

    cnt = await db.scalar(
        select(func.count(func.distinct(func.coalesce(Position.basket_id, Position.id)))).where(
            Position.user_id == user_id,
            Position.status.in_(["OPEN", "EXIT_PENDING"]),
        )
    )
    return int(cnt or 0)


async def list_open_symbols(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    execution_mode: str,
    paper_account_id: uuid.UUID | None = None,
) -> list[str]:
    """Return active open symbols for duplicate/averaging risk validation."""
    if execution_mode == "PAPER":
        acc_id = paper_account_id
        if acc_id is None:
            acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
            if acc is None:
                return []
            acc_id = acc.id
        rows = (
            await db.scalars(
                select(PaperPosition.trading_symbol).where(
                    PaperPosition.paper_account_id == acc_id,
                    PaperPosition.status == "OPEN",
                )
            )
        ).all()
        return list(rows)

    rows = (
        await db.scalars(
            select(Position.trading_symbol).where(
                Position.user_id == user_id,
                Position.status.in_(["OPEN", "EXIT_PENDING"]),
            )
        )
    ).all()
    return list(rows)


async def record_daily_realized_pnl(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    profile: RiskProfile,
    execution_mode: str,
    realized_delta: Decimal,
) -> DailyRiskSnapshot:
    """Update daily risk snapshot and trigger daily/weekly loss lockouts across PAPER or LIVE."""
    today_ist = utc_now().astimezone(IST).date()
    mode_key = "LIVE" if execution_mode.startswith("LIVE") else "PAPER"
    snap = await db.scalar(
        select(DailyRiskSnapshot).where(
            DailyRiskSnapshot.user_id == user_id,
            DailyRiskSnapshot.trading_date == today_ist,
            DailyRiskSnapshot.execution_mode == mode_key,
        )
    )
    if snap is None:
        snap = DailyRiskSnapshot(
            user_id=user_id,
            trading_date=today_ist,
            execution_mode=mode_key,
            realized_pnl_inr=Decimal("0.00"),
            unrealized_pnl_inr=Decimal("0.00"),
            consecutive_losses=0,
        )
        db.add(snap)

    snap.realized_pnl_inr = (snap.realized_pnl_inr + realized_delta).quantize(Decimal("0.01"))
    if realized_delta < Decimal("0.00"):
        snap.consecutive_losses += 1
    elif realized_delta > Decimal("0.00"):
        snap.consecutive_losses = 0

    notifier = NotificationService()
    daily_limit = (profile.capital_inr * profile.daily_loss_limit_pct / Decimal("100")).quantize(Decimal("0.01"))
    if daily_limit > Decimal("0") and snap.realized_pnl_inr < Decimal("0"):
        daily_used_pct = (-snap.realized_pnl_inr / daily_limit * Decimal("100")).quantize(Decimal("0.1"))
        for threshold in (60, 85):
            if daily_used_pct >= Decimal(threshold) and snap.realized_pnl_inr > -daily_limit:
                await notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.DAILY_RISK_APPROACHED,
                    severity="CRITICAL" if threshold >= 85 else "WARNING",
                    title=f"Daily Loss {daily_used_pct}% of Limit ({mode_key})",
                    message=(
                        f"{mode_key} realized P&L ₹{snap.realized_pnl_inr} has used {daily_used_pct}% "
                        f"of the daily loss limit -₹{daily_limit}. Lockout at 100%."
                    ),
                    dedup_key=f"{mode_key.lower()}-daily-approach-{threshold}-{today_ist.isoformat()}",
                    payload={"mode": mode_key, "used_pct": str(daily_used_pct), "threshold": threshold},
                )
    if snap.realized_pnl_inr <= -daily_limit:
        snap.daily_lockout_triggered = True
        await notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.DAILY_RISK_LOCKOUT,
            severity="CRITICAL",
            title=f"Daily Loss Limit Reached ({mode_key})",
            message=f"{mode_key} realized P&L ₹{snap.realized_pnl_inr} breached -₹{daily_limit}.",
            dedup_key=f"{mode_key.lower()}-daily-lockout-{today_ist.isoformat()}",
        )

    week_start = today_ist - timedelta(days=6)
    past_snaps = (
        await db.scalars(
            select(DailyRiskSnapshot).where(
                DailyRiskSnapshot.user_id == user_id,
                DailyRiskSnapshot.execution_mode == mode_key,
                DailyRiskSnapshot.trading_date >= week_start,
                DailyRiskSnapshot.trading_date < today_ist,
            )
        )
    ).all()
    weekly_pnl = snap.realized_pnl_inr + sum((s.realized_pnl_inr for s in past_snaps), Decimal("0.00"))
    weekly_limit = (profile.capital_inr * profile.weekly_loss_limit_pct / Decimal("100")).quantize(Decimal("0.01"))
    if weekly_limit > Decimal("0") and weekly_pnl < Decimal("0") and weekly_pnl > -weekly_limit:
        weekly_used_pct = (-weekly_pnl / weekly_limit * Decimal("100")).quantize(Decimal("0.1"))
        for threshold in (60, 85):
            if weekly_used_pct >= Decimal(threshold):
                await notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.DAILY_RISK_APPROACHED,
                    severity="CRITICAL" if threshold >= 85 else "WARNING",
                    title=f"Weekly Loss {weekly_used_pct}% of Limit ({mode_key})",
                    message=(
                        f"{mode_key} 7-day realized P&L ₹{weekly_pnl} has used {weekly_used_pct}% "
                        f"of the weekly loss limit -₹{weekly_limit}. Lockout at 100%."
                    ),
                    dedup_key=f"{mode_key.lower()}-weekly-approach-{threshold}-{today_ist.isoformat()}",
                    payload={"mode": mode_key, "used_pct": str(weekly_used_pct), "threshold": threshold},
                )
    if weekly_pnl <= -weekly_limit:
        snap.weekly_lockout_triggered = True
        await notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.DAILY_RISK_LOCKOUT,
            severity="CRITICAL",
            title=f"Weekly Loss Limit Reached ({mode_key})",
            message=f"{mode_key} 7-day realized P&L ₹{weekly_pnl} breached -₹{weekly_limit}.",
            dedup_key=f"{mode_key.lower()}-weekly-lockout-{today_ist.isoformat()}",
        )
    if mode_key == "LIVE" and (snap.daily_lockout_triggered or snap.weekly_lockout_triggered):
        from app.strategies.scaling_ladder import trigger_safety_incident_live_lock

        await trigger_safety_incident_live_lock(
            db,
            user_id=user_id,
            incident_code="LIVE_LOSS_LOCKOUT",
            reason=f"Live daily/weekly loss lockout triggered (daily={snap.realized_pnl_inr}, weekly={weekly_pnl})",
        )
    return snap
