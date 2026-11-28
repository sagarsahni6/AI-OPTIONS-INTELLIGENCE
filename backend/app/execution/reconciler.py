from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerAdapter
from app.core.time_utils import utc_now
from app.models.trading import BrokerOrder, BrokerOrderEvent, Execution, Position


async def reconcile_orders_and_trades(
    db: AsyncSession,
    *,
    broker: BrokerAdapter,
    user_id: uuid.UUID,
) -> dict[str, Any]:
    """Reconcile internal BrokerOrder, Execution, and Position records with broker state."""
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
        return {"checked": 0, "updated": 0, "fills_recorded": 0}

    order_book = await broker.get_order_book()
    trade_book = await broker.get_trade_book()

    by_broker_id = {o.broker_order_id: o for o in order_book}
    by_tag = {o.order_tag: o for o in order_book if o.order_tag}

    updated = 0
    fills_recorded = 0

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

        for trd in trade_book:
            if trd.broker_order_id != matched.broker_order_id:
                continue
            exists = await db.scalar(select(Execution).where(Execution.broker_trade_id == trd.broker_trade_id))
            if exists is None:
                db.add(
                    Execution(
                        broker_order_id_fk=order.id,
                        broker_trade_id=trd.broker_trade_id,
                        trading_symbol=trd.trading_symbol,
                        side=trd.side,
                        quantity=trd.quantity,
                        fill_price=trd.fill_price,
                        charges_inr=Decimal("0.00"),
                        executed_at=trd.executed_at_utc,
                    )
                )
                fills_recorded += 1

                pos = await db.scalar(
                    select(Position).where(
                        Position.user_id == user_id,
                        Position.trading_symbol == trd.trading_symbol,
                        Position.status == "OPEN",
                    )
                )
                if pos is None:
                    db.add(
                        Position(
                            user_id=user_id,
                            proposal_id=order.proposal_id,
                            trading_symbol=trd.trading_symbol,
                            symbol_token=order.symbol_token,
                            side=trd.side,
                            quantity=trd.quantity,
                            average_entry_price=trd.fill_price,
                            current_price=trd.fill_price,
                            stop_loss_price=order.limit_price or trd.fill_price,
                            target_price=trd.fill_price,
                            status="OPEN",
                            opened_at=utc_now(),
                        )
                    )

    await db.commit()
    return {"checked": len(pending_orders), "updated": updated, "fills_recorded": fills_recorded}
