from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.backtesting.charges import calculate_option_trade_charges
from app.brokers.base import BrokerAdapter
from app.journal.service import record_journal_entry
from app.models.trading import BrokerOrder, BrokerOrderEvent, Execution, Position, PositionEvent, TradeProposal
from app.risk.kill_switch import get_or_create_risk_profile, record_daily_realized_pnl
from app.websocket.hub import ws_hub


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


async def reconcile_orders_and_trades(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user_id: uuid.UUID,
) -> dict[str, Any]:
    """Reconcile BrokerOrder, Execution, Position, DailyRiskSnapshot, and TradeJournal with broker state."""
    pending_orders = (
        await db.scalars(
            select(BrokerOrder).where(
                BrokerOrder.user_id == user_id,
                BrokerOrder.status.in_(
                    ["PENDING_SUBMIT", "SUBMITTED", "OPEN", "PARTIAL", "UNCERTAIN_RECONCILE", "CANCEL_REQUESTED"]
                ),
            )
        )
    ).all()
    if not pending_orders:
        return {"checked": 0, "updated": 0, "fills_recorded": 0, "closed_positions": 0}

    order_book = await broker.get_order_book()
    trade_book = await broker.get_trade_book()

    by_broker_id = {o.broker_order_id: o for o in order_book}
    by_tag = {o.order_tag: o for o in order_book if o.order_tag}

    updated = 0
    fills_recorded = 0
    closed_positions = 0
    proposal_cache: dict[uuid.UUID, TradeProposal | None] = {}

    async def _get_proposal(pid: uuid.UUID | None) -> TradeProposal | None:
        if pid is None:
            return None
        if pid not in proposal_cache:
            proposal_cache[pid] = await db.get(TradeProposal, pid)
        return proposal_cache[pid]

    for order in pending_orders:
        matched = by_broker_id.get(order.broker_order_id) if order.broker_order_id else by_tag.get(order.order_tag)
        if matched is None:
            continue

        order.broker_order_id = matched.broker_order_id
        order.filled_quantity = matched.filled_quantity
        order.average_fill_price = matched.average_price
        if matched.status != order.status:
            order.status = matched.status
            updated += 1
            db.add(
                BrokerOrderEvent(
                    broker_order_id_fk=order.id,
                    event_type="RECONCILED_STATUS",
                    status=matched.status,
                    payload={"filled_qty": matched.filled_quantity},
                )
            )
            if matched.status in {"REJECTED", "CANCELLED"} and matched.filled_quantity == 0:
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

            exec_charges = calculate_option_trade_charges(
                side=trd.side,
                price=trd.fill_price,
                quantity=trd.quantity,
            ).total_charges_inr
            db.add(
                Execution(
                    broker_order_id_fk=order.id,
                    broker_trade_id=trd.broker_trade_id,
                    trading_symbol=trd.trading_symbol,
                    side=trd.side,
                    quantity=trd.quantity,
                    fill_price=trd.fill_price,
                    charges_inr=exec_charges,
                    executed_at=trd.executed_at_utc,
                )
            )
            fills_recorded += 1

            pos = await db.scalar(
                select(Position)
                .where(
                    Position.user_id == user_id,
                    Position.trading_symbol == trd.trading_symbol,
                    Position.status.in_(["OPEN", "EXIT_PENDING", "EXIT_REJECTED", "UNCERTAIN_RECONCILE"]),
                )
                .order_by(Position.opened_at.asc())
            )
            proposal = await _get_proposal(order.proposal_id)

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
                )

                if close_qty >= pos.quantity:
                    pos.status = "CLOSED"
                    pos.exit_reason = pos.exit_reason or "RECONCILED_EXIT"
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
                                f"Closed {close_qty} via broker trade {trd.broker_trade_id} "
                                f"(charges ₹{total_charges})"
                            ),
                        )
                    )
                    outcome = "WIN" if net_pnl > Decimal("0") else ("LOSS" if net_pnl < Decimal("0") else "BREAKEVEN")
                    await record_journal_entry(
                        db,
                        user_id=user_id,
                        execution_mode="LIVE",
                        underlying_name=(
                            pos.underlying_name
                            or (pos_prop.underlying_name if pos_prop else pos.trading_symbol[:6])
                        ),
                        trading_symbol=pos.trading_symbol,
                        strategy_code=pos.strategy_code or str(snap_meta.get("strategy_code") or "LIVE_APPROVED"),
                        market_regime=str(snap_meta.get("market_regime") or snap_meta.get("regime") or "LIVE_SESSION"),
                        outcome_status=outcome,
                        net_pnl_inr=net_pnl,
                        charges_inr=total_charges,
                        entry_ts=pos.opened_at,
                        exit_ts=pos.closed_at,
                        proposal_id=pos.proposal_id,
                        decision_snapshot=snap_meta,
                        notes=f"Reconciled close via broker trade {trd.broker_trade_id}",
                    )
                else:
                    pos.quantity -= close_qty
                    pos.status = "OPEN"
                    db.add(
                        PositionEvent(
                            position_id=pos.id,
                            event_type="PARTIAL_EXIT",
                            price=trd.fill_price,
                            pnl_inr=net_pnl,
                            notes=f"Partially closed {close_qty}, remaining={pos.quantity}",
                        )
                    )

    await db.commit()
    if updated > 0 or fills_recorded > 0 or closed_positions > 0:
        await ws_hub.broadcast(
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
