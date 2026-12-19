from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import CANONICAL_PENDING_ORDER_STATUSES, BrokerAdapter, normalize_broker_order_status
from app.core.config import TradingMode, get_settings
from app.core.exceptions import BrokerError, ConflictError
from app.core.logging import get_logger
from app.core.time_utils import IST, utc_now
from app.models.paper import PaperAccount, PaperOrder, PaperPosition
from app.models.risk import DailyRiskSnapshot, KillSwitchEvent, RiskEvent, RiskProfile
from app.models.trading import BrokerOrder, BrokerOrderEvent, Position, TradeProposal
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
                BrokerOrder.status.in_(sorted(CANONICAL_PENDING_ORDER_STATUSES)),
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
                    # Confirm the cancel reaches a terminal state
                    # (H-05): an async cancel can fill milliseconds
                    # later; flattening must see that fill.
                    confirmed_terminal = False
                    for _attempt in range(8):
                        st = await broker.get_order_status(bo.broker_order_id)
                        if st is None:
                            break
                        norm = normalize_broker_order_status(
                            st.status, filled_quantity=st.filled_quantity, quantity=st.quantity
                        )
                        bo.filled_quantity = max(bo.filled_quantity, int(st.filled_quantity or 0))
                        if st.average_price is not None:
                            bo.average_fill_price = st.average_price
                        if norm in {"CANCELLED", "REJECTED", "COMPLETE"}:
                            bo.status = norm
                            confirmed_terminal = True
                            break
                        import asyncio as _asyncio

                        await _asyncio.sleep(0.01 if get_settings().environment == "test" else 0.25)
                    if not confirmed_terminal:
                        bo.status = "UNCERTAIN_RECONCILE"
                        uncertain_count += 1
                        uncertain_order_ids.append(str(bo.id))
                    else:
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
        from app.execution.reconciler import reconcile_orders_and_trades

        # Materialize any fills that landed during cancellation, then
        # flatten OPEN and EXIT_REJECTED positions (H-05). Two passes
        # catch positions created by late fills. Buy-to-cover (SELL
        # positions) exit first so baskets never sit naked-short (H-04).
        for _pass in range(2):
            try:
                await reconcile_orders_and_trades(db, broker=broker, user_id=user_id)
            except Exception as exc:  # noqa: BLE001
                flatten_errors.append(f"reconcile:{exc}")
            open_positions = (
                await db.scalars(
                    select(Position).where(
                        Position.user_id == user_id,
                        Position.status.in_(["OPEN", "EXIT_REJECTED"]),
                    )
                )
            ).all()
            if not open_positions:
                break
            ordered = sorted(open_positions, key=lambda p: 0 if p.side.upper() == "SELL" else 1)
            for pos in ordered:
                await db.refresh(pos)
                if pos.status not in {"OPEN", "EXIT_REJECTED"}:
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
                    if flat_res.get("status") == "EXIT_REJECTED":
                        flatten_errors.append(f"{pos.id}:exit rejected during kill-switch flatten")
                except Exception as exc:
                    flatten_errors.append(f"{pos.id}:{exc}")
                    logger.warning("kill_switch_flatten_failed", position_id=str(pos.id), error=str(exc))
        # Escalate anything still exposed after both passes.
        remaining = (
            await db.scalars(
                select(Position).where(
                    Position.user_id == user_id,
                    Position.status.in_(["OPEN", "EXIT_PENDING", "EXIT_REJECTED", "UNCERTAIN_RECONCILE"]),
                )
            )
        ).all()
        for pos in remaining:
            if pos.status == "EXIT_PENDING":
                continue  # exit in flight; reconciler/monitor owns it now
            flatten_errors.append(f"{pos.id}:still {pos.status} after kill-switch flatten")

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
    # H-05: never deactivate while uncertain orders/positions exist;
    # the exposure picture is not trustworthy until reconciled.
    uncertain_orders = await db.scalar(
        select(func.count(BrokerOrder.id)).where(
            BrokerOrder.user_id == user_id,
            BrokerOrder.status == "UNCERTAIN_RECONCILE",
        )
    )
    uncertain_positions = await db.scalar(
        select(func.count(Position.id)).where(
            Position.user_id == user_id,
            Position.status == "UNCERTAIN_RECONCILE",
        )
    )
    if int(uncertain_orders or 0) > 0 or int(uncertain_positions or 0) > 0:
        raise ConflictError(
            "Kill switch cannot be deactivated while UNCERTAIN_RECONCILE orders/positions exist; reconcile first",
            code="KILL_SWITCH_DEACTIVATION_BLOCKED",
        )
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
    exclude_proposal_id: uuid.UUID | None = None,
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

    pos_rows = (
        await db.scalars(
            select(Position).where(
                Position.user_id == user_id,
                Position.status.in_(["OPEN", "EXIT_PENDING", "EXIT_REJECTED", "UNCERTAIN_RECONCILE"]),
            )
        )
    ).all()
    counted_keys: set[str] = set()
    counted_proposals: set[uuid.UUID] = set()
    for p in pos_rows:
        counted_keys.add(str(p.basket_id or p.id))
        if p.proposal_id is not None:
            counted_proposals.add(p.proposal_id)
    # H-09: in-flight exposure counts too — EXECUTING proposals and
    # non-terminal ENTRY orders that have not reconciled into positions
    # yet must consume basket slots, or two proposals each pass full-size
    # risk checks before either fill lands.
    inflight_orders = (
        await db.scalars(
            select(BrokerOrder).where(
                BrokerOrder.user_id == user_id,
                BrokerOrder.order_purpose == "ENTRY",
                BrokerOrder.status.in_(sorted(CANONICAL_PENDING_ORDER_STATUSES)),
            )
        )
    ).all()
    for o in inflight_orders:
        if exclude_proposal_id is not None and o.proposal_id == exclude_proposal_id:
            continue
        if o.proposal_id is not None and o.proposal_id in counted_proposals:
            continue
        key = str(o.basket_id or o.proposal_id or o.id)
        counted_keys.add(key)
        if o.proposal_id is not None:
            counted_proposals.add(o.proposal_id)
    executing = (
        await db.scalars(
            select(TradeProposal).where(
                TradeProposal.user_id == user_id,
                TradeProposal.status == "EXECUTING",
            )
        )
    ).all()
    for prop in executing:
        if exclude_proposal_id is not None and prop.id == exclude_proposal_id:
            continue
        if prop.id in counted_proposals:
            continue
        counted_keys.add(str(prop.id))
        counted_proposals.add(prop.id)
    return len(counted_keys)


async def list_open_symbols(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    execution_mode: str,
    paper_account_id: uuid.UUID | None = None,
    exclude_proposal_id: uuid.UUID | None = None,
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
                Position.status.in_(["OPEN", "EXIT_PENDING", "EXIT_REJECTED", "UNCERTAIN_RECONCILE"]),
            )
        )
    ).all()
    symbols = list(rows)
    # H-09: include in-flight ENTRY order symbols and EXECUTING
    # proposal symbols (all leg symbols) so the duplicate/averaging
    # guard sees exposure before fills reconcile.
    inflight_orders = (
        await db.scalars(
            select(BrokerOrder).where(
                BrokerOrder.user_id == user_id,
                BrokerOrder.order_purpose == "ENTRY",
                BrokerOrder.status.in_(sorted(CANONICAL_PENDING_ORDER_STATUSES)),
            )
        )
    ).all()
    symbols.extend(
        o.trading_symbol
        for o in inflight_orders
        if exclude_proposal_id is None or o.proposal_id != exclude_proposal_id
    )
    executing = (
        await db.scalars(
            select(TradeProposal).where(
                TradeProposal.user_id == user_id,
                TradeProposal.status == "EXECUTING",
            )
        )
    ).all()
    for prop in executing:
        if exclude_proposal_id is not None and prop.id == exclude_proposal_id:
            continue
        symbols.append(prop.trading_symbol)
        for leg in prop.legs_payload or []:
            leg_sym = str(leg.get("trading_symbol") or "")
            if leg_sym:
                symbols.append(leg_sym)
    return symbols


async def record_daily_realized_pnl(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    profile: RiskProfile,
    execution_mode: str,
    realized_delta: Decimal,
    basket_id: uuid.UUID | None = None,
    equity_inr: Decimal | None = None,
) -> DailyRiskSnapshot:
    """Update daily risk snapshot and trigger daily/weekly loss lockouts across PAPER or LIVE.

    M-20: the snapshot update is an atomic upsert (no read-modify-write
    race). M-16: consecutive losses count once per basket, not per leg.
    L-03: LIVE lockout thresholds use broker equity when available.
    """
    today_ist = utc_now().astimezone(IST).date()
    mode_key = "LIVE" if execution_mode.startswith("LIVE") else "PAPER"

    count_loss = realized_delta < Decimal("0.00")
    if count_loss and basket_id is not None:
        recent_markers = (
            await db.scalars(
                select(RiskEvent).where(
                    RiskEvent.user_id == user_id,
                    RiskEvent.event_type == "BASKET_LOSS_COUNTED",
                    RiskEvent.occurred_at >= utc_now() - timedelta(hours=48),
                )
            )
        ).all()
        already_counted = any(
            (m.metadata_payload or {}).get("basket_id") == str(basket_id)
            and (m.metadata_payload or {}).get("trading_date") == today_ist.isoformat()
            and (m.metadata_payload or {}).get("execution_mode") == mode_key
            for m in recent_markers
        )
        if already_counted:
            count_loss = False
        else:
            db.add(
                RiskEvent(
                    user_id=user_id,
                    event_type="BASKET_LOSS_COUNTED",
                    severity="INFO",
                    message=f"Basket {basket_id} loss counted toward consecutive-loss pause ({mode_key})",
                    metadata_payload={
                        "basket_id": str(basket_id),
                        "trading_date": today_ist.isoformat(),
                        "execution_mode": mode_key,
                    },
                )
            )
            await db.flush()

    insert_fn = pg_insert if db.bind is not None and db.bind.dialect.name == "postgresql" else sqlite_insert
    now = utc_now()
    stmt = insert_fn(DailyRiskSnapshot).values(
        id=uuid.uuid4(),
        user_id=user_id,
        trading_date=today_ist,
        execution_mode=mode_key,
        realized_pnl_inr=realized_delta,
        unrealized_pnl_inr=Decimal("0.00"),
        consecutive_losses=1 if count_loss else 0,
        daily_lockout_triggered=False,
        weekly_lockout_triggered=False,
        created_at=now,
        updated_at=now,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["user_id", "trading_date", "execution_mode"],
        set_={
            "realized_pnl_inr": DailyRiskSnapshot.realized_pnl_inr + realized_delta,
            "consecutive_losses": case(
                (realized_delta > Decimal("0.00"), 0),
                (count_loss, DailyRiskSnapshot.consecutive_losses + 1),
                else_=DailyRiskSnapshot.consecutive_losses,
            ),
            "updated_at": now,
        },
    )
    await db.execute(stmt)
    snap = await db.scalar(
        select(DailyRiskSnapshot)
        .where(
            DailyRiskSnapshot.user_id == user_id,
            DailyRiskSnapshot.trading_date == today_ist,
            DailyRiskSnapshot.execution_mode == mode_key,
        )
        .execution_options(populate_existing=True)
    )
    if snap is None:  # pragma: no cover - upsert guarantees the row
        raise RuntimeError("DailyRiskSnapshot upsert did not produce a row")
    snap.realized_pnl_inr = snap.realized_pnl_inr.quantize(Decimal("0.01"))

    # L-03: LIVE thresholds track broker equity, not declared capital.
    limit_base = equity_inr if (equity_inr is not None and equity_inr > Decimal("0")) else None
    if limit_base is None and mode_key == "LIVE":
        try:
            from app.brokers.factory import get_broker_adapter

            funds = await get_broker_adapter().get_funds()
            broker_equity = (funds.net_available_inr + funds.utilized_margin_inr).quantize(Decimal("0.01"))
            if broker_equity > Decimal("0"):
                limit_base = broker_equity
        except Exception:
            limit_base = None
    if limit_base is None:
        limit_base = profile.capital_inr

    notifier = NotificationService()
    daily_limit = (limit_base * profile.daily_loss_limit_pct / Decimal("100")).quantize(Decimal("0.01"))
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
    weekly_limit = (limit_base * profile.weekly_loss_limit_pct / Decimal("100")).quantize(Decimal("0.01"))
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
