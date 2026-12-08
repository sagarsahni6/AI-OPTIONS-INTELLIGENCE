from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter, BrokerOrderRequest
from app.core.config import get_settings
from app.core.exceptions import ConflictError
from app.models.market import Instrument
from app.models.trading import BrokerOrder, BrokerOrderEvent, Position, PositionEvent, TradeApproval
from app.websocket.hub import ws_hub


async def submit_live_position_exit(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    pos: Position,
    user_id: uuid.UUID,
    actor_user_id: uuid.UUID | None = None,
    reason: str = "MANUAL_EXIT",
) -> dict[str, Any]:
    """Persist an exit BrokerOrder, place a closing order with the broker, and log events."""
    if pos.status not in {"OPEN", "EXIT_REJECTED"}:
        raise ConflictError(f"Position is already '{pos.status}'", code="POSITION_NOT_OPEN")

    settings = get_settings()
    exchange = pos.exchange or "NFO"
    if exchange == "NFO":
        inst = await db.scalar(select(Instrument).where(Instrument.token == pos.symbol_token))
        if inst is not None and inst.exchange:
            exchange = inst.exchange

    exit_side = "SELL" if pos.side.upper() == "BUY" else "BUY"
    quote = await broker.get_quote(exchange, pos.symbol_token, pos.trading_symbol)
    exit_px = (quote.bid_price if exit_side == "SELL" else quote.ask_price) or quote.ltp

    prior_exits = int(
        (
            await db.scalar(
                select(func.count(BrokerOrder.id)).where(
                    BrokerOrder.user_id == user_id,
                    BrokerOrder.idempotency_key.like(f"exit-{pos.id}%"),
                )
            )
        )
        or 0
    )
    idem_key = f"exit-{pos.id}" if prior_exits == 0 else f"exit-{pos.id}-{prior_exits}"
    order_tag = f"{settings.angel_order_tag_prefix}_EXIT_{str(pos.id)[:8]}"[:20]

    approval_id: uuid.UUID | None = None
    if pos.proposal_id is not None:
        approval_id = await db.scalar(select(TradeApproval.id).where(TradeApproval.proposal_id == pos.proposal_id))

    product_type = pos.product_type or (
        "CARRYFORWARD" if pos.holding_mode == "SWING" and exchange in {"NFO", "BFO"} else "INTRADAY"
    )
    exit_order = BrokerOrder(
        user_id=user_id,
        proposal_id=pos.proposal_id,
        approval_id=approval_id,
        basket_id=pos.basket_id,
        idempotency_key=idem_key,
        broker_name=broker.adapter_name,
        order_tag=order_tag,
        exchange=exchange,
        trading_symbol=pos.trading_symbol,
        symbol_token=pos.symbol_token,
        side=exit_side,
        order_type="MARKET",
        product_type=product_type,
        quantity=pos.quantity,
        limit_price=exit_px,
        status="PENDING_SUBMIT",
    )
    db.add(exit_order)
    await db.flush()

    res = await broker.place_order(
        BrokerOrderRequest(
            exchange=exchange,
            trading_symbol=pos.trading_symbol,
            symbol_token=pos.symbol_token,
            side=exit_side,
            order_type="MARKET",
            product_type=product_type,
            quantity=pos.quantity,
            price=exit_px,
            order_tag=order_tag,
            idempotency_key=idem_key,
        )
    )

    exit_order.broker_order_id = res.broker_order_id
    exit_order.raw_response = res.raw_response
    pos.exit_reason = reason
    if res.uncertain:
        exit_order.status = "UNCERTAIN_RECONCILE"
        pos.status = "UNCERTAIN_RECONCILE"
    elif res.accepted:
        exit_order.status = res.status or "SUBMITTED"
        pos.status = "EXIT_PENDING"
    else:
        exit_order.status = "REJECTED"
        exit_order.rejection_reason = res.message
        pos.status = "EXIT_REJECTED"

    db.add(
        BrokerOrderEvent(
            broker_order_id_fk=exit_order.id,
            event_type="EXIT_SUBMIT_RESULT",
            status=exit_order.status,
            payload={"broker_order_id": res.broker_order_id, "reason": reason, "message": res.message},
        )
    )
    db.add(
        PositionEvent(
            position_id=pos.id,
            event_type="EXIT_ORDER_SUBMITTED",
            price=exit_px,
            pnl_inr=pos.unrealized_pnl_inr,
            notes=f"reason={reason}, broker_order_id={res.broker_order_id}, status={pos.status}, msg={res.message}",
        )
    )
    await record_audit_log(
        db,
        action="LIVE_POSITION_EXIT_SUBMITTED",
        resource_type="position",
        actor_user_id=actor_user_id or user_id,
        resource_id=str(pos.id),
        details={
            "order_id": str(exit_order.id),
            "trading_symbol": pos.trading_symbol,
            "exit_side": exit_side,
            "quantity": pos.quantity,
            "broker_order_id": res.broker_order_id,
            "status": pos.status,
            "uncertain": res.uncertain,
            "reason": reason,
        },
    )
    await db.commit()
    await ws_hub.broadcast(
        f"user:{user_id}:positions",
        "POSITION_EXIT_SUBMITTED",
        {
            "position_id": str(pos.id),
            "order_id": str(exit_order.id),
            "trading_symbol": pos.trading_symbol,
            "status": pos.status,
            "reason": reason,
        },
    )
    return {
        "position_id": str(pos.id),
        "order_id": str(exit_order.id),
        "status": pos.status,
        "broker_order_id": res.broker_order_id,
        "broker_accepted": res.accepted,
        "uncertain": res.uncertain,
        "message": res.message,
        "reason": reason,
    }
