from __future__ import annotations

import contextlib
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.slippage import compute_fill_slippage
from app.audit.service import record_audit_log
from app.backtesting.charges import calculate_option_trade_charges
from app.brokers.base import (
    CANONICAL_PENDING_ORDER_STATUSES,
    BrokerAdapter,
    BrokerOrderRequest,
    normalize_broker_order_status,
)
from app.core.config import get_settings
from app.core.exceptions import BrokerError
from app.core.locks import release_lease, try_acquire_lease
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.equity_delivery.risk_manager import calculate_cnc_charges
from app.journal.service import record_journal_entry
from app.models.equity_delivery import DeliveryPosition
from app.models.risk import RiskEvent
from app.models.trading import (
    BrokerOrder,
    BrokerOrderEvent,
    Execution,
    ExecutionIdempotencyClaim,
    Position,
    PositionEvent,
    TradeProposal,
)
from app.monitoring.metrics import execution_slippage_bps
from app.notifications.service import NotificationService, NotificationType
from app.risk.kill_switch import get_or_create_risk_profile, record_daily_realized_pnl
from app.strategies.scaling_ladder import evaluate_and_apply_auto_demotion, trigger_safety_incident_live_lock
from app.websocket.hub import publish_order_update, publish_ws_event

logger = get_logger(__name__)
_notifier = NotificationService()


def _round_to_tick(price: Decimal, tick: Decimal = Decimal("0.05")) -> Decimal:
    return ((price / tick).quantize(Decimal("1")) * tick).quantize(Decimal("0.01"))


def _compute_initial_sl_target(
    *,
    fill_price: Decimal,
    side: str,
    proposal: TradeProposal | None,
    trading_symbol: str,
    fallback_limit: Decimal | None,
) -> tuple[Decimal, Decimal]:
    if proposal is None:
        base_sl = fallback_limit or fill_price
        return base_sl, fill_price

    if not proposal.is_multi_leg:
        return proposal.stop_loss_price, proposal.target_price

    for leg in proposal.legs_payload or []:
        if str(leg.get("trading_symbol", "")).upper() == trading_symbol.upper():
            leg_sl = leg.get("stop_loss_price")
            leg_tgt = leg.get("target_price")
            if leg_sl is not None and leg_tgt is not None:
                return Decimal(str(leg_sl)), Decimal(str(leg_tgt))

    if side.upper() == "BUY":
        sl_px = max(Decimal("0.05"), _round_to_tick(fill_price * Decimal("0.70")))
        tgt_px = _round_to_tick(fill_price * Decimal("1.50"))
    else:
        sl_px = _round_to_tick(fill_price * Decimal("1.35"))
        tgt_px = max(Decimal("0.05"), _round_to_tick(fill_price * Decimal("0.50")))
    return sl_px, tgt_px



async def _sync_broker_sl_quantity(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user_id: uuid.UUID,
    pos: Position,
) -> str | None:
    """Keep the resting broker SL quantity equal to the position quantity.

    Returns the SL broker order id when a live SL with the correct
    quantity exists (after modify/cancel-replace if needed), or None
    when no live SL exists and the caller should place a fresh one.
    """
    sl_oid = pos.sl_broker_order_id
    if not sl_oid:
        pos.sl_broker_order_id = None
        return None
    sl_row = await db.scalar(
        select(BrokerOrder).where(BrokerOrder.broker_order_id == sl_oid)
    )
    if sl_row is None or normalize_broker_order_status(sl_row.status) in {"REJECTED", "CANCELLED", "COMPLETE"}:
        pos.sl_broker_order_id = None
        return None
    if sl_row.quantity == pos.quantity:
        return sl_oid

    sl_side = "SELL" if pos.side.upper() == "BUY" else "BUY"
    trigger_px = _round_to_tick(pos.stop_loss_price)
    _sl_settings = get_settings()
    sl_order_type = (_sl_settings.broker_sl_order_type or "STOPLOSS_LIMIT").strip().upper()
    if sl_order_type not in {"STOPLOSS_LIMIT", "STOPLOSS_MARKET"}:
        sl_order_type = "STOPLOSS_LIMIT"
    _buffer = _sl_settings.broker_sl_limit_buffer_pct / Decimal("100")
    if sl_side == "SELL":
        limit_px = max(Decimal("0.05"), _round_to_tick(trigger_px * (Decimal("1") - _buffer)))
    else:
        limit_px = _round_to_tick(trigger_px * (Decimal("1") + _buffer))
    if sl_order_type == "STOPLOSS_MARKET":
        limit_px = Decimal("0.00")

    req = BrokerOrderRequest(
        exchange=pos.exchange,
        trading_symbol=pos.trading_symbol,
        symbol_token=pos.symbol_token,
        side=sl_side,
        order_type=sl_order_type,
        product_type=pos.product_type,
        variety="STOPLOSS",
        duration="DAY",
        quantity=pos.quantity,
        price=limit_px,
        trigger_price=trigger_px,
        order_tag=sl_row.order_tag,
        idempotency_key=sl_row.idempotency_key,
    )
    try:
        res = await broker.modify_order(sl_oid, req)
    except Exception:  # noqa: BLE001
        res = None
    if res is not None and res.accepted and not res.uncertain:
        sl_row.quantity = pos.quantity
        sl_row.limit_price = limit_px
        sl_row.trigger_price = trigger_px
        db.add(
            BrokerOrderEvent(
                broker_order_id_fk=sl_row.id,
                event_type="STOPLOSS_QTY_SYNCED",
                status=sl_row.status,
                payload={"quantity": pos.quantity},
            )
        )
        return sl_oid

    # Modify failed/uncertain: cancel the stale SL and let the caller
    # place a fresh correctly-sized one. An over-sized resting SL would
    # over-exit/flip the position on trigger (H-22/H-03).
    with contextlib.suppress(Exception):
        await broker.cancel_order(sl_oid, variety="STOPLOSS")
    sl_row.status = "CANCEL_REQUESTED"
    pos.sl_broker_order_id = None
    return None


async def _place_broker_stop_loss(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user_id: uuid.UUID,
    order: BrokerOrder,
    pos: Position,
    pending_order_events: list[dict[str, Any]] | None = None,
) -> str | None:
    """Place a resting broker-side stop order immediately after a live entry fill.

    Order type follows settings.broker_sl_order_type: STOPLOSS_LIMIT (default,
    limit buffered by broker_sl_limit_buffer_pct beyond the trigger) or
    STOPLOSS_MARKET (SL-M: fills at market on trigger, bounding gap-through
    loss to the first available price instead of risking a non-fill)."""
    purpose = getattr(order, "order_purpose", "ENTRY") or "ENTRY"
    if pos.status != "OPEN" or pos.quantity <= 0 or pos.stop_loss_price <= Decimal("0"):
        return None
    if purpose != "ENTRY" and not pos.sl_broker_order_id:
        # Non-entry fills may only sync an existing broker SL (e.g. after
        # a partial exit), never create protection from a closing fill.
        return None
    if pos.sl_broker_order_id:
        synced = await _sync_broker_sl_quantity(db, broker=broker, user_id=user_id, pos=pos)
        if synced is not None:
            return synced
        # Existing SL is gone/terminal: fall through and place a fresh one.

    sl_side = "SELL" if pos.side.upper() == "BUY" else "BUY"
    trigger_px = _round_to_tick(pos.stop_loss_price)
    _sl_settings = get_settings()
    sl_order_type = (_sl_settings.broker_sl_order_type or "STOPLOSS_LIMIT").strip().upper()
    if sl_order_type not in {"STOPLOSS_LIMIT", "STOPLOSS_MARKET"}:
        sl_order_type = "STOPLOSS_LIMIT"
    _buffer = _sl_settings.broker_sl_limit_buffer_pct / Decimal("100")
    if sl_side == "SELL":
        limit_px = max(Decimal("0.05"), _round_to_tick(trigger_px * (Decimal("1") - _buffer)))
    else:
        limit_px = _round_to_tick(trigger_px * (Decimal("1") + _buffer))
    if sl_order_type == "STOPLOSS_MARKET":
        limit_px = Decimal("0.00")

    order_tag = f"SL_{pos.id.hex[:8]}"[:20]
    # Version the idempotency key per attempt (H-22): a fixed key made a
    # retry after a REJECTED SL crash on the unique constraint.
    prior_attempts = await db.scalar(
        select(func.count(BrokerOrder.id)).where(BrokerOrder.order_tag == order_tag)
    )
    idemp_key = f"sl-{pos.id}-{pos.quantity}-{int(prior_attempts or 0) + 1}"
    sl_order = BrokerOrder(
        user_id=user_id,
        proposal_id=pos.proposal_id,
        basket_id=pos.basket_id,
        idempotency_key=idemp_key,
        broker_name=order.broker_name,
        broker_order_id=None,
        order_tag=order_tag,
        order_purpose="STOPLOSS",
        exchange=pos.exchange,
        trading_symbol=pos.trading_symbol,
        symbol_token=pos.symbol_token,
        side=sl_side,
        order_type=sl_order_type,
        product_type=pos.product_type,
        limit_price=limit_px,
        trigger_price=trigger_px,
        quantity=pos.quantity,
        filled_quantity=0,
        average_fill_price=None,
        status="PENDING_SUBMIT",
    )
    db.add(sl_order)
    await db.commit()

    req = BrokerOrderRequest(
        exchange=pos.exchange,
        trading_symbol=pos.trading_symbol,
        symbol_token=pos.symbol_token,
        side=sl_side,
        order_type=sl_order_type,
        product_type=pos.product_type,
        variety="STOPLOSS",
        duration="DAY",
        quantity=pos.quantity,
        price=limit_px,
        trigger_price=trigger_px,
        order_tag=order_tag,
        idempotency_key=idemp_key,
    )
    try:
        res = await broker.place_order(req)
    except (BrokerError, Exception) as exc:
        sl_order.status = "UNCERTAIN_RECONCILE"
        sl_order.rejection_reason = str(exc)
        if pending_order_events is not None:
            pending_order_events.append(
                {"order_id": sl_order.id, "status": sl_order.status, "trading_symbol": sl_order.trading_symbol}
            )
        logger.warning("sl_order_place_error", position_id=str(pos.id), error=str(exc))
        await _notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.ORDER_REJECTED,
            severity="CRITICAL",
            title=f"Broker SL Order Unconfirmed: {pos.trading_symbol}",
            message=f"Resting broker SL order failed to confirm ({exc}). In-app SL monitor remains active.",
            dedup_key=f"sl-fail-{pos.id}",
        )
        if get_settings().live_execution_enabled:
            await trigger_safety_incident_live_lock(
                db,
                user_id=user_id,
                incident_code="BROKER_SL_UNCONFIRMED",
                reason=f"Resting SL placement error for {pos.trading_symbol}: {exc}",
                details={"position_id": str(pos.id)},
            )
        return None

    sl_order.raw_response = res.raw_response
    if res.accepted:
        sl_order.broker_order_id = res.broker_order_id
        sl_order.status = res.status or "TRIGGER_PENDING"
        pos.sl_broker_order_id = res.broker_order_id
        db.add(
            BrokerOrderEvent(
                broker_order_id_fk=sl_order.id,
                event_type="STOPLOSS_RESTING",
                status=sl_order.status,
                payload={"trigger_price": str(trigger_px), "limit_price": str(limit_px)},
            )
        )
        if pending_order_events is not None:
            pending_order_events.append(
                {"order_id": sl_order.id, "status": sl_order.status, "trading_symbol": sl_order.trading_symbol}
            )
        return res.broker_order_id

    if res.uncertain:
        # Uncertain SL placement may actually rest at the broker: keep it
        # reconcilable by tag instead of declaring it rejected (H-22).
        sl_order.status = "UNCERTAIN_RECONCILE"
        sl_order.rejection_reason = res.message
        if pending_order_events is not None:
            pending_order_events.append(
                {"order_id": sl_order.id, "status": sl_order.status, "trading_symbol": sl_order.trading_symbol}
            )
        await _notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.ORDER_REJECTED,
            severity="CRITICAL",
            title=f"Broker SL Order Unconfirmed: {pos.trading_symbol}",
            message=f"Resting broker SL placement outcome uncertain: {res.message}. Tag recovery will confirm.",
            dedup_key=f"sl-unc-{pos.id}",
        )
        if get_settings().live_execution_enabled:
            await trigger_safety_incident_live_lock(
                db,
                user_id=user_id,
                incident_code="BROKER_SL_UNCONFIRMED",
                reason=f"Resting SL placement uncertain for {pos.trading_symbol}: {res.message}",
                details={"position_id": str(pos.id)},
            )
        return None

    sl_order.status = "REJECTED"
    sl_order.rejection_reason = res.message
    if pending_order_events is not None:
        pending_order_events.append(
            {"order_id": sl_order.id, "status": sl_order.status, "trading_symbol": sl_order.trading_symbol}
        )
    await _notifier.emit(
        db,
        user_id=user_id,
        event_type=NotificationType.ORDER_REJECTED,
        severity="CRITICAL",
        title=f"Broker SL Order Rejected: {pos.trading_symbol}",
        message=f"Resting broker SL order rejected: {res.message}. In-app SL monitor remains active.",
        dedup_key=f"sl-rej-{pos.id}",
    )
    if get_settings().live_execution_enabled:
        await trigger_safety_incident_live_lock(
            db,
            user_id=user_id,
            incident_code="BROKER_SL_REJECTED",
            reason=f"Resting SL placement rejected for {pos.trading_symbol}: {res.message}",
            details={"position_id": str(pos.id)},
        )
    return None



async def _flatten_orphan_excess(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user_id: uuid.UUID,
    order: BrokerOrder,
    trading_symbol: str,
    excess_side: str,
    excess_qty: int,
) -> None:
    """Immediately flatten an overfilled excess quantity (H-03).

    The excess means the broker account now holds the opposite of
    ``excess_side``. A PENDING_SUBMIT flatten order is committed before
    the broker call (commit-before-broker-call invariant); if the
    flatten cannot be priced/submitted, the row stays
    UNCERTAIN_RECONCILE under the already-triggered safety lock for
    manual intervention.
    """
    if excess_qty <= 0:
        return
    flatten_side = "BUY" if excess_side.upper() == "SELL" else "SELL"
    idemp_key = f"orphan-flat-{uuid.uuid4().hex[:16]}"
    order_tag = f"FLAT_{uuid.uuid4().hex[:8]}"[:20]
    flat_order = BrokerOrder(
        user_id=user_id,
        proposal_id=order.proposal_id,
        basket_id=order.basket_id,
        idempotency_key=idemp_key,
        broker_name=order.broker_name,
        broker_order_id=None,
        order_tag=order_tag,
        order_purpose="FLATTEN",
        exchange=order.exchange,
        trading_symbol=trading_symbol,
        symbol_token=order.symbol_token,
        side=flatten_side,
        order_type="LIMIT",
        product_type=order.product_type,
        limit_price=None,
        trigger_price=None,
        quantity=excess_qty,
        filled_quantity=0,
        average_fill_price=None,
        status="PENDING_SUBMIT",
    )
    db.add(flat_order)
    await db.commit()
    try:
        from app.execution.smart_executor import execute_marketable_limit_exit

        quote = await broker.get_quote(order.exchange, order.symbol_token, trading_symbol)
        req = BrokerOrderRequest(
            exchange=order.exchange,
            trading_symbol=trading_symbol,
            symbol_token=order.symbol_token,
            side=flatten_side,
            order_type="LIMIT",
            product_type=order.product_type,
            variety="NORMAL",
            duration="DAY",
            quantity=excess_qty,
            price=quote.ltp,
            trigger_price=Decimal("0.00"),
            order_tag=order_tag,
            idempotency_key=idemp_key,
        )
        res, _audit = await execute_marketable_limit_exit(broker, req, quote=quote)
        flat_order.broker_order_id = res.broker_order_id
        flat_order.status = "UNCERTAIN_RECONCILE" if res.uncertain else normalize_broker_order_status(res.status)
        flat_order.rejection_reason = res.message or None
        flat_order.raw_response = res.raw_response
    except Exception as exc:  # noqa: BLE001
        flat_order.status = "UNCERTAIN_RECONCILE"
        flat_order.rejection_reason = f"Orphan flatten failed: {exc}"
        logger.warning("orphan_flatten_failed", symbol=trading_symbol, error=str(exc))
    await db.commit()


_ORPHAN_AGE_SECONDS = 180


async def _sweep_orphaned_orders(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user_id: uuid.UUID,
    orphan_candidates: list[BrokerOrder],
) -> int:
    """Age out never-submitted PENDING_SUBMIT rows (H-07).

    An order with no order-book match older than the threshold is
    verified against the broker positions book: if a matching broker
    position exists the order is UNCERTAIN_RECONCILE under a safety
    lock; if verifiably absent it becomes NOT_SUBMITTED and the owning
    proposal/position is released for retry.
    """
    if not orphan_candidates:
        return 0
    now = utc_now()
    aged = [
        o
        for o in orphan_candidates
        if o.status == "PENDING_SUBMIT" and (now - o.created_at).total_seconds() >= _ORPHAN_AGE_SECONDS
    ]
    if not aged:
        return 0
    try:
        broker_positions = await broker.get_positions()
    except Exception:  # noqa: BLE001 - cannot verify absence; leave for next cycle
        return 0
    swept = 0
    for order in aged:
        matching_pos = next(
            (
                bp
                for bp in broker_positions
                if bp.trading_symbol == order.trading_symbol and bp.net_quantity != 0
            ),
            None,
        )
        if matching_pos is not None:
            order.status = "UNCERTAIN_RECONCILE"
            order.rejection_reason = "No order-book match but broker position exists; manual reconciliation required"
            db.add(
                RiskEvent(
                    user_id=user_id,
                    event_type="ORPHAN_ORDER_UNCERTAIN",
                    severity="CRITICAL",
                    message=f"Orphaned {order.order_purpose} order for {order.trading_symbol} may have executed",
                    metadata_payload={"order_id": str(order.id), "broker_net_qty": matching_pos.net_quantity},
                )
            )
            if get_settings().live_execution_enabled:
                await trigger_safety_incident_live_lock(
                    db,
                    user_id=user_id,
                    incident_code="ORPHAN_ORDER_UNCERTAIN",
                    reason=f"Orphaned order for {order.trading_symbol} with live broker position",
                    details={"order_id": str(order.id)},
                )
        else:
            order.status = "NOT_SUBMITTED"
            order.rejection_reason = "Verified absent from broker order/positions books; never submitted"
            db.add(
                RiskEvent(
                    user_id=user_id,
                    event_type="ORPHAN_ORDER_NOT_SUBMITTED",
                    severity="CRITICAL",
                    message=f"Orphaned {order.order_purpose} order for {order.trading_symbol} verified not submitted",
                    metadata_payload={"order_id": str(order.id)},
                )
            )
            purpose = (order.order_purpose or "ENTRY").upper()
            if purpose in {"EXIT", "STOPLOSS", "FLATTEN"}:
                stuck_pos = await db.scalar(
                    select(Position).where(
                        Position.user_id == user_id,
                        Position.trading_symbol == order.trading_symbol,
                        Position.status == "EXIT_PENDING",
                    )
                )
                if stuck_pos is not None:
                    stuck_pos.status = "EXIT_REJECTED"
                    db.add(
                        PositionEvent(
                            position_id=stuck_pos.id,
                            event_type="EXIT_ORDER_NOT_SUBMITTED",
                            price=stuck_pos.current_price,
                            pnl_inr=stuck_pos.unrealized_pnl_inr,
                            notes="Exit order verified never submitted; position re-armed for retry.",
                        )
                    )
            elif order.proposal_id is not None:
                prop = await db.get(TradeProposal, order.proposal_id)
                if prop is not None and prop.status == "EXECUTING":
                    prop.status = "APPROVED"
                    claim = await db.scalar(
                        select(ExecutionIdempotencyClaim).where(
                            ExecutionIdempotencyClaim.proposal_id == prop.id
                        )
                    )
                    if claim is not None:
                        await db.delete(claim)
        swept += 1
    if swept:
        await db.commit()
    return swept


async def _reconcile_delivery_fill(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    order: BrokerOrder,
    trd: Any,
    exec_charges: Decimal,
    broker_order_id: str,
) -> int:
    """Reconcile a CNC/DELIVERY execution strictly against DeliveryPosition (never F&O Position)."""
    del_pos = await db.scalar(
        select(DeliveryPosition)
        .where(
            DeliveryPosition.user_id == user_id,
            DeliveryPosition.mode == "LIVE",
            DeliveryPosition.status.in_(["PENDING_FILL", "OPEN", "EXIT_PENDING"]),
            (
                (DeliveryPosition.broker_order_id == broker_order_id)
                | (DeliveryPosition.exit_order_id == broker_order_id)
                | (DeliveryPosition.broker_order_id == order.idempotency_key)
            ),
        )
        .order_by(DeliveryPosition.created_at.desc())
    )
    if del_pos is None:
        return 0

    if trd.side.upper() == "BUY":
        if del_pos.status == "PENDING_FILL" and del_pos.qty == 0:
            del_pos.qty = trd.quantity
            del_pos.avg_price = trd.fill_price
        else:
            new_qty = del_pos.qty + trd.quantity
            weighted = (
                (del_pos.avg_price * Decimal(del_pos.qty)) + (trd.fill_price * Decimal(trd.quantity))
            ) / Decimal(max(1, new_qty))
            del_pos.qty = new_qty
            del_pos.avg_price = _round_to_tick(weighted)
        del_pos.current_price = trd.fill_price
        del_pos.highest_price = max(del_pos.highest_price, trd.fill_price)
        del_pos.broker_order_id = broker_order_id
        del_pos.status = "OPEN"
        return 0

    # Closing SELL fill on CNC delivery position
    close_qty = min(del_pos.qty, trd.quantity)
    if close_qty <= 0:
        return 0
    entry_ch = Decimal(
        str(calculate_cnc_charges(qty=close_qty, price=float(del_pos.avg_price), side="BUY")["total_charges"])
    )
    exit_ch = (
        exec_charges
        if trd.quantity == close_qty
        else Decimal(
            str(calculate_cnc_charges(qty=close_qty, price=float(trd.fill_price), side="SELL")["total_charges"])
        )
    )
    total_ch = (entry_ch + exit_ch).quantize(Decimal("0.01"))
    gross_pnl = (trd.fill_price - del_pos.avg_price) * Decimal(close_qty)
    net_pnl = (gross_pnl - total_ch).quantize(Decimal("0.01"))

    del_pos.realized_pnl = (del_pos.realized_pnl + net_pnl).quantize(Decimal("0.01"))
    del_pos.current_price = trd.fill_price
    del_pos.exit_order_id = broker_order_id

    profile = await get_or_create_risk_profile(db, user_id)
    await record_daily_realized_pnl(
        db,
        user_id=user_id,
        profile=profile,
        execution_mode="LIVE",
        realized_delta=net_pnl,
        basket_id=del_pos.id,
    )

    if close_qty >= del_pos.qty:
        del_pos.qty = 0
        del_pos.unrealized_pnl = Decimal("0.00")
        del_pos.status = "CLOSED"
        del_pos.exit_reason = del_pos.exit_reason or "RECONCILED_EXIT"
        del_pos.closed_at = trd.executed_at_utc
        outcome = "WIN" if net_pnl > Decimal("0") else ("LOSS" if net_pnl < Decimal("0") else "BREAKEVEN")
        await record_journal_entry(
            db,
            user_id=user_id,
            execution_mode="LIVE",
            underlying_name=del_pos.symbol,
            trading_symbol=del_pos.trading_symbol,
            strategy_code=f"EQUITY_DELIVERY_{del_pos.horizon}",
            market_regime="EQUITY_CNC",
            outcome_status=outcome,
            net_pnl_inr=net_pnl,
            charges_inr=total_ch,
            entry_ts=del_pos.created_at,
            exit_ts=del_pos.closed_at,
            proposal_id=None,
            decision_snapshot={"symbol": del_pos.symbol, "horizon": del_pos.horizon, "product_type": "DELIVERY"},
            notes=f"Reconciled CNC close via broker trade {trd.broker_trade_id}",
        )
        return 1

    del_pos.qty -= close_qty
    del_pos.status = "OPEN"
    return 0


async def reconcile_orders_and_trades(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user_id: uuid.UUID,
) -> dict[str, Any]:
    """Reconcile BrokerOrder, Execution, Position, DeliveryPosition, DailyRiskSnapshot, and TradeJournal with broker."""
    # Serialize reconciliation per user (M-18): monitor, manual API and
    # startup paths can otherwise race on Execution uniqueness and
    # mid-loop commits.
    lease_key = f"reconcile:{user_id}"
    lease_owner = uuid.uuid4().hex
    if not await try_acquire_lease(lease_key, lease_owner, ttl_seconds=120):
        return {"checked": 0, "updated": 0, "fills_recorded": 0, "closed_positions": 0, "skipped": "lease_held"}
    try:
        return await _reconcile_orders_and_trades_locked(db, broker=broker, user_id=user_id)
    finally:
        await release_lease(lease_key, lease_owner)


async def _reconcile_orders_and_trades_locked(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user_id: uuid.UUID,
) -> dict[str, Any]:
    pending_orders = (
        await db.scalars(
            select(BrokerOrder).where(
                BrokerOrder.user_id == user_id,
                BrokerOrder.status.in_(sorted(CANONICAL_PENDING_ORDER_STATUSES)),
            )
        )
    ).all()
    if not pending_orders:
        return {"checked": 0, "updated": 0, "fills_recorded": 0, "closed_positions": 0}
    # Deterministic processing order (M-03): oldest first, ENTRY before
    # closing purposes within the same instant so an exit fill is never
    # processed before its entry fill in the same cycle.
    _purpose_rank = {"ENTRY": 0, "ADJUSTMENT": 1, "STOPLOSS": 2, "EXIT": 3, "FLATTEN": 4}
    pending_orders = sorted(
        pending_orders,
        key=lambda o: (
            o.created_at,
            _purpose_rank.get((o.order_purpose or "ENTRY").upper(), 5),
            str(o.id),
        ),
    )

    order_book = await broker.get_order_book()
    trade_book = await broker.get_trade_book()

    by_broker_id = {o.broker_order_id: o for o in order_book}
    by_tag = {o.order_tag: o for o in order_book if o.order_tag}

    updated = 0
    fills_recorded = 0
    closed_positions = 0
    demote_check_codes: set[str] = set()
    pending_order_events: list[dict[str, Any]] = []
    proposal_cache: dict[uuid.UUID, TradeProposal | None] = {}

    async def _get_proposal(pid: uuid.UUID | None) -> TradeProposal | None:
        if pid is None:
            return None
        if pid not in proposal_cache:
            proposal_cache[pid] = await db.get(TradeProposal, pid)
        return proposal_cache[pid]

    orphan_candidates: list[BrokerOrder] = []
    for order in pending_orders:
        matched = by_broker_id.get(order.broker_order_id) if order.broker_order_id else None
        if matched is None and order.order_tag:
            matched = by_tag.get(order.order_tag)
        if matched is None:
            orphan_candidates.append(order)
            continue
        # Normalize defensively: adapters normalize, but a raw status
        # must never be persisted back into the DB (CRIT-01).
        matched = matched.model_copy(
            update={
                "status": normalize_broker_order_status(
                    matched.status, filled_quantity=matched.filled_quantity, quantity=matched.quantity
                )
            }
        )

        order.broker_order_id = matched.broker_order_id
        order.filled_quantity = matched.filled_quantity
        order.average_fill_price = matched.average_price
        is_delivery = order.product_type.upper() in {"DELIVERY", "CNC"}

        if order.proposal_id is not None:
            prop = await _get_proposal(order.proposal_id)
            if (
                prop is not None
                and prop.status == "EXECUTED"
                and matched.status in {"REJECTED", "CANCELLED"}
                and matched.filled_quantity == 0
            ):
                # A proposal marked EXECUTED on mere acceptance whose
                # entry later terminally rejects must be corrected
                # (M-01), unless a sibling leg actually filled.
                sibling_filled = await db.scalar(
                    select(BrokerOrder.id).where(
                        BrokerOrder.proposal_id == order.proposal_id,
                        BrokerOrder.order_purpose == "ENTRY",
                        BrokerOrder.filled_quantity > 0,
                    )
                )
                sibling_live = await db.scalar(
                    select(BrokerOrder.id).where(
                        BrokerOrder.proposal_id == order.proposal_id,
                        BrokerOrder.id != order.id,
                        BrokerOrder.order_purpose == "ENTRY",
                        BrokerOrder.status.in_(sorted(CANONICAL_PENDING_ORDER_STATUSES)),
                    )
                )
                if sibling_filled is None and sibling_live is None:
                    prop.status = "REJECTED"
            if prop is not None and prop.status == "EXECUTING":
                if matched.status in {"REJECTED", "CANCELLED"}:
                    prop.status = "PARTIAL_ABORTED"
                elif matched.status in {"COMPLETE", "FILLED", "EXECUTED"}:
                    sibling_open = await db.scalar(
                        select(BrokerOrder.id).where(
                            BrokerOrder.proposal_id == order.proposal_id,
                            BrokerOrder.id != order.id,
                            BrokerOrder.order_purpose == "ENTRY",
                            BrokerOrder.status.in_(
                                [
                                    "PENDING_SUBMIT",
                                    "PENDING_FILL",
                                    "SUBMITTED",
                                    "OPEN",
                                    "PARTIAL",
                                    "UNCERTAIN_RECONCILE",
                                ]
                            ),
                        )
                    )
                    if sibling_open is None:
                        prop.status = "EXECUTED"

        if (order.order_purpose or "").upper() == "STOPLOSS" and matched.status in {
            "TRIGGER_PENDING",
            "OPEN",
            "PARTIAL",
            "CANCEL_REQUESTED",
        }:
            # Tag-recovered resting SL: backfill the position link so the
            # next fill does not try to place a duplicate SL (H-22).
            sl_pos = await db.scalar(
                select(Position).where(
                    Position.user_id == user_id,
                    Position.trading_symbol == order.trading_symbol,
                    Position.status.in_(["OPEN", "EXIT_PENDING", "EXIT_REJECTED", "UNCERTAIN_RECONCILE"]),
                    Position.sl_broker_order_id.is_(None),
                )
            )
            if sl_pos is not None:
                sl_pos.sl_broker_order_id = matched.broker_order_id

        if matched.status != order.status:
            order.status = matched.status
            updated += 1
            pending_order_events.append(
                {"order_id": order.id, "status": order.status, "trading_symbol": order.trading_symbol}
            )
            db.add(
                BrokerOrderEvent(
                    broker_order_id_fk=order.id,
                    event_type="RECONCILED_STATUS",
                    status=matched.status,
                    payload={"filled_qty": matched.filled_quantity},
                )
            )
            if matched.status in {"REJECTED", "CANCELLED"} and matched.filled_quantity == 0:
                if is_delivery:
                    pending_del = await db.scalar(
                        select(DeliveryPosition).where(
                            DeliveryPosition.user_id == user_id,
                            DeliveryPosition.status.in_(["PENDING_FILL", "EXIT_PENDING"]),
                            (
                                (DeliveryPosition.broker_order_id == matched.broker_order_id)
                                | (DeliveryPosition.exit_order_id == matched.broker_order_id)
                                | (DeliveryPosition.trading_symbol == order.trading_symbol)
                            ),
                        )
                    )
                    if pending_del is not None:
                        if order.side.upper() == "BUY" and pending_del.status == "PENDING_FILL":
                            pending_del.status = matched.status
                        elif order.side.upper() == "SELL" and pending_del.status == "EXIT_PENDING":
                            pending_del.status = "OPEN"
                            pending_del.exit_reason = None
                    elif order.side.upper() == "SELL":
                        # H-21: a rejected T1 partial sell leaves the position
                        # OPEN with t1_hit claimed; re-arm T1 so the booking
                        # is retried instead of silently lost.
                        t1_del = await db.scalar(
                            select(DeliveryPosition).where(
                                DeliveryPosition.user_id == user_id,
                                DeliveryPosition.status == "OPEN",
                                DeliveryPosition.exit_order_id == matched.broker_order_id,
                                DeliveryPosition.t1_hit.is_(True),
                            )
                        )
                        if t1_del is not None:
                            t1_del.t1_hit = False
                            t1_del.exit_order_id = None
                            db.add(
                                RiskEvent(
                                    user_id=user_id,
                                    event_type="CNC_T1_SELL_REJECTED",
                                    severity="WARNING",
                                    message=(
                                        f"T1 partial sell for {t1_del.symbol} was {matched.status} "
                                        "at broker; T1 booking re-armed"
                                    ),
                                    metadata_payload={
                                        "delivery_position_id": str(t1_del.id),
                                        "broker_order_id": matched.broker_order_id,
                                    },
                                )
                            )
                else:
                    pending_pos = await db.scalar(
                        select(Position).where(
                            Position.user_id == user_id,
                            Position.trading_symbol == order.trading_symbol,
                            Position.status.in_(["EXIT_PENDING", "UNCERTAIN_RECONCILE"]),
                            Position.side != order.side,
                        )
                    )
                    if pending_pos is not None:
                        pending_pos.status = "EXIT_REJECTED" if matched.status == "REJECTED" else "OPEN"
                        db.add(
                            PositionEvent(
                                position_id=pending_pos.id,
                                event_type=f"EXIT_ORDER_{matched.status}",
                                price=pending_pos.current_price,
                                pnl_inr=pending_pos.unrealized_pnl_inr,
                                notes=f"Closing order {matched.broker_order_id} {matched.status} at broker.",
                            )
                        )

        for trd in trade_book:
            if trd.broker_order_id != matched.broker_order_id:
                continue
            exists = await db.scalar(select(Execution).where(Execution.broker_trade_id == trd.broker_trade_id))
            if exists is not None:
                continue

            if is_delivery:
                exec_charges = Decimal(
                    str(
                        calculate_cnc_charges(qty=trd.quantity, price=float(trd.fill_price), side=trd.side)[
                            "total_charges"
                        ]
                    )
                )
            else:
                exec_charges = calculate_option_trade_charges(
                    side=trd.side,
                    price=trd.fill_price,
                    quantity=trd.quantity,
                ).total_charges_inr
            arrival_mid = order.arrival_mid_price
            slip_inr, slip_bps = compute_fill_slippage(
                side=trd.side,
                fill_price=trd.fill_price,
                quantity=trd.quantity,
                arrival_mid=arrival_mid,
            )
            try:
                async with db.begin_nested():
                    db.add(
                        Execution(
                            broker_order_id_fk=order.id,
                            broker_trade_id=trd.broker_trade_id,
                            trading_symbol=trd.trading_symbol,
                            side=trd.side,
                            quantity=trd.quantity,
                            fill_price=trd.fill_price,
                            arrival_mid_price=arrival_mid,
                            slippage_vs_mid_inr=slip_inr,
                            slippage_bps=slip_bps,
                            charges_inr=exec_charges,
                            executed_at=trd.executed_at_utc,
                        )
                    )
                    await db.flush()
            except IntegrityError:
                # Concurrent reconcile recorded this trade first (M-18).
                continue
            if slip_bps is not None:
                execution_slippage_bps.labels(
                    side=trd.side.upper(),
                    purpose=(getattr(order, "order_purpose", None) or "ENTRY").upper(),
                ).observe(float(slip_bps))
            fills_recorded += 1

            if is_delivery:
                closed_positions += await _reconcile_delivery_fill(
                    db,
                    user_id=user_id,
                    order=order,
                    trd=trd,
                    exec_charges=exec_charges,
                    broker_order_id=matched.broker_order_id,
                )
                continue

            pos = None
            _active_statuses = ["OPEN", "EXIT_PENDING", "EXIT_REJECTED", "UNCERTAIN_RECONCILE"]
            if order.basket_id is not None:
                pos = await db.scalar(
                    select(Position)
                    .where(
                        Position.user_id == user_id,
                        Position.basket_id == order.basket_id,
                        Position.trading_symbol == trd.trading_symbol,
                        Position.status.in_(_active_statuses),
                    )
                    .order_by(Position.opened_at.asc())
                )
            if pos is None and order.proposal_id is not None:
                pos = await db.scalar(
                    select(Position)
                    .where(
                        Position.user_id == user_id,
                        Position.proposal_id == order.proposal_id,
                        Position.trading_symbol == trd.trading_symbol,
                        Position.status.in_(_active_statuses),
                    )
                    .order_by(Position.opened_at.asc())
                )
            if pos is None:
                pos = await db.scalar(
                    select(Position)
                    .where(
                        Position.user_id == user_id,
                        Position.trading_symbol == trd.trading_symbol,
                        Position.status.in_(_active_statuses),
                    )
                    .order_by(Position.opened_at.asc())
                )
            proposal = await _get_proposal(order.proposal_id)

            if pos is None and (order.order_purpose or "ENTRY").upper() in {"EXIT", "STOPLOSS", "FLATTEN"}:
                # Closing fill with no open position (H-03): the broker
                # position is now reversed/oversold. Never silently open
                # a reverse DB position — escalate, lock live trading,
                # and flatten the excess immediately.
                db.add(
                    RiskEvent(
                        user_id=user_id,
                        event_type="OVERFILL_ORPHAN_FILL",
                        severity="CRITICAL",
                        message=(
                            f"{order.order_purpose} fill {trd.side} {trd.quantity} {trd.trading_symbol} "
                            "has no open position (overfill/double-close)"
                        ),
                        metadata_payload={
                            "rule_code": "OVERFILL_ORPHAN_FILL",
                            "broker_trade_id": trd.broker_trade_id,
                            "broker_order_id": matched.broker_order_id,
                            "quantity": trd.quantity,
                            "side": trd.side,
                        },
                    )
                )
                await _notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.ORDER_REJECTED,
                    severity="CRITICAL",
                    title=f"Orphan Closing Fill: {trd.trading_symbol}",
                    message=(
                        f"{order.order_purpose} fill {trd.side} {trd.quantity} @ ₹{trd.fill_price} matched no open "
                        "position. Live trading locked; excess flatten attempted."
                    ),
                    dedup_key=f"orphan-fill-{trd.broker_trade_id}",
                )
                if get_settings().live_execution_enabled:
                    await trigger_safety_incident_live_lock(
                        db,
                        user_id=user_id,
                        incident_code="OVERFILL_ORPHAN_FILL",
                        reason=f"Orphan {order.order_purpose} fill for {trd.trading_symbol}",
                        details={"broker_trade_id": trd.broker_trade_id, "quantity": trd.quantity},
                    )
                await _flatten_orphan_excess(
                    db,
                    broker=broker,
                    user_id=user_id,
                    order=order,
                    trading_symbol=trd.trading_symbol,
                    excess_side=trd.side.upper(),
                    excess_qty=trd.quantity,
                )
                continue

            if pos is None:
                sl_px, tgt_px = _compute_initial_sl_target(
                    fill_price=trd.fill_price,
                    side=trd.side,
                    proposal=proposal,
                    trading_symbol=trd.trading_symbol,
                    fallback_limit=order.limit_price,
                )
                snap_meta = (proposal.analysis_snapshot or {}) if proposal else {}
                new_pos = Position(
                    user_id=user_id,
                    proposal_id=order.proposal_id,
                    basket_id=order.basket_id,
                    underlying_name=proposal.underlying_name if proposal else None,
                    strategy_code=str(snap_meta.get("strategy_code")) if snap_meta.get("strategy_code") else None,
                    exchange=order.exchange,
                    product_type=order.product_type,
                    holding_mode=(
                        proposal.holding_mode
                        if proposal
                        else ("SWING" if order.product_type in {"CARRYFORWARD", "DELIVERY"} else "INTRADAY")
                    ),
                    trading_symbol=trd.trading_symbol,
                    symbol_token=order.symbol_token,
                    side=trd.side.upper(),
                    quantity=trd.quantity,
                    average_entry_price=trd.fill_price,
                    current_price=trd.fill_price,
                    initial_stop_loss_price=sl_px,
                    stop_loss_price=sl_px,
                    target_price=tgt_px,
                    highest_favorable_price=trd.fill_price,
                    trailing_sl_pct=proposal.trailing_sl_pct if proposal else None,
                    status="OPEN",
                    opened_at=trd.executed_at_utc,
                )
                db.add(new_pos)
                await db.flush()
                db.add(
                    PositionEvent(
                        position_id=new_pos.id,
                        event_type="POSITION_OPENED",
                        price=trd.fill_price,
                        pnl_inr=Decimal("0.00"),
                        notes=f"Opened {trd.side} {trd.quantity} via broker trade {trd.broker_trade_id}",
                    )
                )
                await _notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.ORDER_ACCEPTED,
                    severity="INFO",
                    title=f"Live Fill: {trd.trading_symbol}",
                    message=(
                        f"{trd.side} {trd.quantity} {trd.trading_symbol} filled "
                        f"@ ₹{trd.fill_price} · SL ₹{sl_px} · Target ₹{tgt_px}"
                    ),
                    dedup_key=f"live-fill-{trd.broker_trade_id}",
                    payload={
                        "position_id": str(new_pos.id),
                        "trading_symbol": trd.trading_symbol,
                        "instrument": new_pos.underlying_name,
                        "strategy_code": new_pos.strategy_code,
                        "mode": "LIVE",
                    },
                )
                await _place_broker_stop_loss(
                    db,
                    broker=broker,
                    user_id=user_id,
                    order=order,
                    pos=new_pos,
                    pending_order_events=pending_order_events,
                )
            elif trd.side.upper() == pos.side.upper():
                # Scale / additional fill on same side
                new_qty = pos.quantity + trd.quantity
                weighted_px = (
                    (pos.average_entry_price * Decimal(pos.quantity)) + (trd.fill_price * Decimal(trd.quantity))
                ) / Decimal(max(1, new_qty))
                pos.quantity = new_qty
                pos.average_entry_price = _round_to_tick(weighted_px)
                pos.current_price = trd.fill_price
                pos.status = "OPEN"
                db.add(
                    PositionEvent(
                        position_id=pos.id,
                        event_type="POSITION_SCALED",
                        price=trd.fill_price,
                        pnl_inr=pos.unrealized_pnl_inr,
                        notes=f"Added {trd.quantity} @ {trd.fill_price}, new qty={new_qty}",
                    )
                )
                await _notifier.emit(
                    db,
                    user_id=user_id,
                    event_type=NotificationType.ORDER_PARTIALLY_FILLED,
                    severity="INFO",
                    title=f"Live Scale-In Fill: {trd.trading_symbol}",
                    message=(
                        f"Added {trd.quantity} @ ₹{trd.fill_price} · "
                        f"Position now {new_qty} @ avg ₹{pos.average_entry_price}"
                    ),
                    dedup_key=f"live-fill-{trd.broker_trade_id}",
                    payload={
                        "position_id": str(pos.id),
                        "trading_symbol": trd.trading_symbol,
                        "instrument": pos.underlying_name,
                        "strategy_code": pos.strategy_code,
                        "mode": "LIVE",
                    },
                )
                await _place_broker_stop_loss(
                    db,
                    broker=broker,
                    user_id=user_id,
                    order=order,
                    pos=pos,
                    pending_order_events=pending_order_events,
                )
            else:
                # Opposite side closing fill (partial or full close)
                close_qty = min(pos.quantity, trd.quantity)
                entry_charges = calculate_option_trade_charges(
                    side=pos.side,
                    price=pos.average_entry_price,
                    quantity=close_qty,
                ).total_charges_inr
                exit_charges_slice = (
                    exec_charges
                    if trd.quantity == close_qty
                    else calculate_option_trade_charges(
                        side=trd.side,
                        price=trd.fill_price,
                        quantity=close_qty,
                    ).total_charges_inr
                )
                total_charges = (entry_charges + exit_charges_slice).quantize(Decimal("0.01"))
                gross_pnl = (
                    (trd.fill_price - pos.average_entry_price) * Decimal(close_qty)
                    if pos.side.upper() == "BUY"
                    else (pos.average_entry_price - trd.fill_price) * Decimal(close_qty)
                )
                net_pnl = (gross_pnl - total_charges).quantize(Decimal("0.01"))

                pos.realized_pnl_inr = (pos.realized_pnl_inr + net_pnl).quantize(Decimal("0.01"))
                pos.current_price = trd.fill_price

                pos_prop = await _get_proposal(pos.proposal_id) or proposal
                snap_meta = (pos_prop.analysis_snapshot or {}) if pos_prop else {}
                profile = await get_or_create_risk_profile(db, user_id)
                await record_daily_realized_pnl(
                    db,
                    user_id=user_id,
                    profile=profile,
                    execution_mode="LIVE",
                    realized_delta=net_pnl,
                    basket_id=pos.basket_id,
                )

                excess_qty = trd.quantity - close_qty
                if close_qty >= pos.quantity:
                    if excess_qty > 0:
                        db.add(
                            RiskEvent(
                                user_id=user_id,
                                event_type="OVERFILL_ORPHAN_FILL",
                                severity="CRITICAL",
                                message=(
                                    f"Closing fill exceeded position quantity by {excess_qty} "
                                    f"for {pos.trading_symbol} (overfill)"
                                ),
                                metadata_payload={
                                    "rule_code": "OVERFILL_ORPHAN_FILL",
                                    "position_id": str(pos.id),
                                    "broker_trade_id": trd.broker_trade_id,
                                    "excess_quantity": excess_qty,
                                },
                            )
                        )
                        if get_settings().live_execution_enabled:
                            await trigger_safety_incident_live_lock(
                                db,
                                user_id=user_id,
                                incident_code="OVERFILL_ORPHAN_FILL",
                                reason=f"Overfill excess {excess_qty} on {pos.trading_symbol}",
                                details={"position_id": str(pos.id)},
                            )
                        await _flatten_orphan_excess(
                            db,
                            broker=broker,
                            user_id=user_id,
                            order=order,
                            trading_symbol=pos.trading_symbol,
                            excess_side=trd.side.upper(),
                            excess_qty=excess_qty,
                        )
                    if pos.sl_broker_order_id and getattr(order, "order_purpose", "ENTRY") != "STOPLOSS":
                        with contextlib.suppress(Exception):
                            await broker.cancel_order(pos.sl_broker_order_id, variety="STOPLOSS")
                    pos.status = "CLOSED"
                    default_reason = (
                        "BROKER_STOP_LOSS_FILLED"
                        if getattr(order, "order_purpose", "ENTRY") == "STOPLOSS"
                        else "RECONCILED_EXIT"
                    )
                    pos.exit_reason = pos.exit_reason or default_reason
                    pos.closed_at = trd.executed_at_utc
                    pos.unrealized_pnl_inr = Decimal("0.00")
                    closed_positions += 1
                    db.add(
                        PositionEvent(
                            position_id=pos.id,
                            event_type="POSITION_CLOSED",
                            price=trd.fill_price,
                            pnl_inr=net_pnl,
                            notes=(
                                f"Closed {close_qty} via broker trade {trd.broker_trade_id} (charges ₹{total_charges})"
                            ),
                        )
                    )
                    outcome = "WIN" if net_pnl > Decimal("0") else ("LOSS" if net_pnl < Decimal("0") else "BREAKEVEN")
                    closed_strat_code = pos.strategy_code or str(snap_meta.get("strategy_code") or "LIVE_APPROVED")
                    demote_check_codes.add(closed_strat_code)
                    await record_journal_entry(
                        db,
                        user_id=user_id,
                        execution_mode="LIVE",
                        underlying_name=(
                            pos.underlying_name or (pos_prop.underlying_name if pos_prop else pos.trading_symbol[:6])
                        ),
                        trading_symbol=pos.trading_symbol,
                        strategy_code=closed_strat_code,
                        market_regime=str(snap_meta.get("market_regime") or snap_meta.get("regime") or "LIVE_SESSION"),
                        outcome_status=outcome,
                        net_pnl_inr=net_pnl,
                        charges_inr=total_charges,
                        entry_ts=pos.opened_at,
                        exit_ts=pos.closed_at,
                        proposal_id=pos.proposal_id,
                        # Copy (never mutate the proposal snapshot); stamp the
                        # exact position link for the Trade Review Coach.
                        decision_snapshot={**snap_meta, "position_id": str(pos.id)},
                        notes=f"Reconciled close via broker trade {trd.broker_trade_id}",
                    )
                    await _notifier.emit(
                        db,
                        user_id=user_id,
                        event_type=NotificationType.POSITION_EXITED,
                        severity="INFO",
                        title=f"Live Position Exited: {pos.trading_symbol}",
                        message=(
                            f"{pos.trading_symbol} closed @ ₹{trd.fill_price} ({pos.exit_reason}) · Net P&L ₹{net_pnl}"
                        ),
                        dedup_key=f"live-exit-{pos.id}",
                        payload={
                            "position_id": str(pos.id),
                            "trading_symbol": pos.trading_symbol,
                            "instrument": pos.underlying_name,
                            "strategy_code": closed_strat_code,
                            "exit_reason": pos.exit_reason,
                            "exit_price": str(trd.fill_price),
                            "net_pnl_inr": str(net_pnl),
                            "mode": "LIVE",
                        },
                    )
                else:
                    pos.quantity -= close_qty
                    # If the exit order is still working, the position
                    # must stay EXIT_PENDING so the monitor cannot submit
                    # a second exit for the remainder (H-07/H-03).
                    pos.status = (
                        "EXIT_PENDING"
                        if normalize_broker_order_status(matched.status)
                        in {"OPEN", "PARTIAL", "SUBMITTED", "TRIGGER_PENDING", "CANCEL_REQUESTED"}
                        else "OPEN"
                    )
                    # Resize the resting broker SL to the remaining
                    # quantity; an over-sized SL would over-exit (H-22).
                    if pos.status == "OPEN":
                        await _place_broker_stop_loss(
                            db,
                            broker=broker,
                            user_id=user_id,
                            order=order,
                            pos=pos,
                            pending_order_events=pending_order_events,
                        )
                    db.add(
                        PositionEvent(
                            position_id=pos.id,
                            event_type="PARTIAL_EXIT",
                            price=trd.fill_price,
                            pnl_inr=net_pnl,
                            notes=f"Partially closed {close_qty}, remaining={pos.quantity}",
                        )
                    )
                    await _notifier.emit(
                        db,
                        user_id=user_id,
                        event_type=NotificationType.POSITION_EXITED,
                        severity="INFO",
                        title=f"Live Partial Exit: {pos.trading_symbol}",
                        message=(
                            f"Closed {close_qty} @ ₹{trd.fill_price} · Remaining {pos.quantity} · Net P&L ₹{net_pnl}"
                        ),
                        dedup_key=f"live-partial-exit-{trd.broker_trade_id}",
                        payload={
                            "position_id": str(pos.id),
                            "trading_symbol": pos.trading_symbol,
                            "instrument": pos.underlying_name,
                            "strategy_code": pos.strategy_code,
                            "exit_reason": "PARTIAL_EXIT",
                            "exit_price": str(trd.fill_price),
                            "net_pnl_inr": str(net_pnl),
                            "mode": "LIVE",
                        },
                    )

    swept = await _sweep_orphaned_orders(
        db, broker=broker, user_id=user_id, orphan_candidates=orphan_candidates
    )
    if swept:
        updated += swept

    for d_code in demote_check_codes:
        await evaluate_and_apply_auto_demotion(db, strategy_code=d_code, user_id=user_id, commit=False)

    await db.commit()
    for _ev in pending_order_events:
        await publish_order_update(
            user_id,
            order_id=_ev["order_id"],
            status=str(_ev["status"]),
            trading_symbol=str(_ev["trading_symbol"]),
        )
    if updated > 0 or fills_recorded > 0 or closed_positions > 0:
        await publish_ws_event(
            f"user:{user_id}:positions",
            "ORDER_RECONCILED",
            {
                "checked": len(pending_orders),
                "updated": updated,
                "fills_recorded": fills_recorded,
                "closed_positions": closed_positions,
            },
        )
    return {
        "checked": len(pending_orders),
        "updated": updated,
        "fills_recorded": fills_recorded,
        "closed_positions": closed_positions,
    }


async def reconcile_broker_positions(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user_id: uuid.UUID,
) -> dict[str, Any]:
    """Reconcile active DB positions against broker net positions (detect drift, adopt orphans)."""
    db_positions = (
        await db.scalars(
            select(Position).where(
                Position.user_id == user_id,
                Position.status.in_(["OPEN", "EXIT_PENDING", "EXIT_REJECTED", "UNCERTAIN_RECONCILE"]),
            )
        )
    ).all()
    broker_positions = await broker.get_positions()

    live_broker_fno = [
        p for p in broker_positions if p.net_quantity != 0 and p.product_type.upper() not in {"DELIVERY", "CNC"}
    ]
    by_sym_token = {(p.trading_symbol, p.symbol_token): p for p in live_broker_fno}
    by_sym = {p.trading_symbol: p for p in live_broker_fno}

    matched_keys: set[tuple[str, str]] = set()
    qty_mismatches = 0
    missing_at_broker = 0
    adopted = 0

    for pos in db_positions:
        bpos = by_sym_token.get((pos.trading_symbol, pos.symbol_token)) or by_sym.get(pos.trading_symbol)
        if bpos is None:
            missing_at_broker += 1
            db.add(
                PositionEvent(
                    position_id=pos.id,
                    event_type="POSITION_DRIFT_MISSING_AT_BROKER",
                    price=pos.current_price,
                    pnl_inr=pos.unrealized_pnl_inr,
                    notes=f"Active DB position {pos.trading_symbol} (qty={pos.quantity}) not found in broker netbook.",
                )
            )
            db.add(
                RiskEvent(
                    user_id=user_id,
                    event_type="POSITION_DRIFT_MISSING",
                    severity="CRITICAL",
                    message=f"DB open position {pos.trading_symbol} missing at broker",
                    metadata_payload={
                        "rule_code": "H11_POSITION_RECONCILE",
                        "position_id": str(pos.id),
                        "db_qty": pos.quantity,
                    },
                )
            )
            continue

        matched_keys.add((bpos.trading_symbol, bpos.symbol_token))
        abs_broker_qty = abs(int(bpos.net_quantity))
        broker_side = "BUY" if bpos.net_quantity > 0 else "SELL"
        if abs_broker_qty != pos.quantity or broker_side != pos.side.upper():
            qty_mismatches += 1
            prev_qty = pos.quantity
            pos.quantity = abs_broker_qty
            pos.side = broker_side
            pos.current_price = bpos.ltp if bpos.ltp > Decimal("0") else pos.current_price
            pos.unrealized_pnl_inr = bpos.unrealized_pnl_inr
            db.add(
                PositionEvent(
                    position_id=pos.id,
                    event_type="POSITION_DRIFT_QTY_MISMATCH",
                    price=pos.current_price,
                    pnl_inr=pos.unrealized_pnl_inr,
                    notes=f"Broker qty drift corrected: DB {prev_qty} -> broker {broker_side} {abs_broker_qty}.",
                )
            )
            db.add(
                RiskEvent(
                    user_id=user_id,
                    event_type="POSITION_DRIFT_QTY",
                    severity="CRITICAL",
                    message=f"Quantity mismatch corrected for {pos.trading_symbol}: {prev_qty} -> {abs_broker_qty}",
                    metadata_payload={
                        "rule_code": "H11_POSITION_RECONCILE",
                        "position_id": str(pos.id),
                        "prev_qty": prev_qty,
                        "broker_qty": abs_broker_qty,
                    },
                )
            )
        else:
            if bpos.ltp > Decimal("0"):
                pos.current_price = bpos.ltp
                pos.unrealized_pnl_inr = bpos.unrealized_pnl_inr

    for bpos in live_broker_fno:
        if (bpos.trading_symbol, bpos.symbol_token) in matched_keys:
            continue
        side = "BUY" if bpos.net_quantity > 0 else "SELL"
        qty = abs(int(bpos.net_quantity))
        entry_px = (
            bpos.buy_avg_price
            if side == "BUY" and bpos.buy_avg_price > Decimal("0")
            else (
                bpos.sell_avg_price
                if side == "SELL" and bpos.sell_avg_price > Decimal("0")
                else max(Decimal("0.05"), bpos.ltp)
            )
        )
        cur_px = bpos.ltp if bpos.ltp > Decimal("0") else entry_px
        sl_px = (
            max(Decimal("0.05"), _round_to_tick(entry_px * Decimal("0.70")))
            if side == "BUY"
            else _round_to_tick(entry_px * Decimal("1.35"))
        )
        tgt_px = (
            _round_to_tick(entry_px * Decimal("1.50"))
            if side == "BUY"
            else max(Decimal("0.05"), _round_to_tick(entry_px * Decimal("0.50")))
        )
        adopted_pos = Position(
            user_id=user_id,
            strategy_code="BROKER_ADOPTED_DRIFT",
            exchange=bpos.exchange,
            product_type=bpos.product_type,
            holding_mode="INTRADAY",
            trading_symbol=bpos.trading_symbol,
            symbol_token=bpos.symbol_token,
            side=side,
            quantity=qty,
            average_entry_price=entry_px,
            current_price=cur_px,
            initial_stop_loss_price=sl_px,
            stop_loss_price=sl_px,
            target_price=tgt_px,
            highest_favorable_price=cur_px,
            unrealized_pnl_inr=bpos.unrealized_pnl_inr,
            status="OPEN",
            opened_at=utc_now(),
        )
        db.add(adopted_pos)
        await db.flush()
        db.add(
            PositionEvent(
                position_id=adopted_pos.id,
                event_type="POSITION_ADOPTED_FROM_BROKER",
                price=cur_px,
                pnl_inr=bpos.unrealized_pnl_inr,
                notes=f"Untracked broker position adopted ({side} {qty} {bpos.trading_symbol}).",
            )
        )
        db.add(
            RiskEvent(
                user_id=user_id,
                event_type="POSITION_DRIFT_UNTRACKED",
                severity="CRITICAL",
                message=f"Untracked broker position adopted: {side} {qty} {bpos.trading_symbol}",
                metadata_payload={
                    "rule_code": "H11_POSITION_RECONCILE",
                    "position_id": str(adopted_pos.id),
                    "qty": qty,
                },
            )
        )
        await _notifier.emit(
            db,
            user_id=user_id,
            event_type=NotificationType.ORDER_REJECTED,
            severity="CRITICAL",
            title=f"Untracked Broker Position Adopted: {bpos.trading_symbol}",
            message=f"Adopted {side} {qty} {bpos.trading_symbol} from broker netbook with protective SL ₹{sl_px}.",
            dedup_key=f"drift-adopt-{bpos.trading_symbol}-{qty}",
        )
        adopted += 1

    if qty_mismatches > 0 or missing_at_broker > 0 or adopted > 0:
        await record_audit_log(
            db,
            actor_user_id=user_id,
            action="POSITION_RECONCILIATION_DRIFT",
            resource_type="Position",
            resource_id=str(user_id),
            details={
                "qty_mismatches": qty_mismatches,
                "missing_at_broker": missing_at_broker,
                "adopted": adopted,
            },
        )
        await publish_ws_event(
            f"user:{user_id}:positions",
            "POSITION_DRIFT_DETECTED",
            {
                "qty_mismatches": qty_mismatches,
                "missing_at_broker": missing_at_broker,
                "adopted": adopted,
            },
        )
        await trigger_safety_incident_live_lock(
            db,
            user_id=user_id,
            incident_code="POSITION_DRIFT",
            reason=(
                f"Broker position drift detected (mismatches={qty_mismatches}, "
                f"missing={missing_at_broker}, adopted={adopted})"
            ),
            details={
                "qty_mismatches": qty_mismatches,
                "missing_at_broker": missing_at_broker,
                "adopted": adopted,
            },
        )

    await db.commit()
    return {
        "checked": len(db_positions),
        "broker_open": len(live_broker_fno),
        "qty_mismatches": qty_mismatches,
        "missing_at_broker": missing_at_broker,
        "adopted": adopted,
    }


async def reconcile_startup_state(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
) -> dict[str, Any]:
    """Run startup reconciliation for pending submissions (PENDING_SUBMIT by tag) and broker net positions."""
    order_users = (
        await db.scalars(
            select(BrokerOrder.user_id)
            .where(
                BrokerOrder.status.in_(
                    [
                        "PENDING_SUBMIT",
                        "PENDING_FILL",
                        "SUBMITTED",
                        "OPEN",
                        "PARTIAL",
                        "TRIGGER_PENDING",
                        "UNCERTAIN_RECONCILE",
                        "CANCEL_REQUESTED",
                    ]
                )
            )
            .distinct()
        )
    ).all()
    pos_users = (
        await db.scalars(
            select(Position.user_id)
            .where(Position.status.in_(["OPEN", "EXIT_PENDING", "EXIT_REJECTED", "UNCERTAIN_RECONCILE"]))
            .distinct()
        )
    ).all()
    del_users = (
        await db.scalars(
            select(DeliveryPosition.user_id)
            .where(DeliveryPosition.status.in_(["PENDING_FILL", "EXIT_PENDING"]))
            .distinct()
        )
    ).all()

    user_ids = list({*order_users, *pos_users, *del_users})
    orders_reconciled = 0
    drifts_found = 0
    for uid in user_ids:
        res_o = await reconcile_orders_and_trades(db, broker=broker, user_id=uid)
        orders_reconciled += int(res_o.get("updated", 0)) + int(res_o.get("fills_recorded", 0))
        res_p = await reconcile_broker_positions(db, broker=broker, user_id=uid)
        drifts_found += (
            int(res_p.get("qty_mismatches", 0)) + int(res_p.get("missing_at_broker", 0)) + int(res_p.get("adopted", 0))
        )

    return {"users": len(user_ids), "orders_reconciled": orders_reconciled, "drifts_found": drifts_found}
