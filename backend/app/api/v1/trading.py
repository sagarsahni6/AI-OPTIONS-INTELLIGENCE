from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.slippage import build_weekly_slippage_report
from app.auth.dependencies import get_current_user, require_fresh_mfa, require_roles
from app.brokers.base import MarginLegRequest
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.core.exceptions import NotFoundError
from app.database.session import get_db_session
from app.execution.adjustment_engine import (
    backtest_adjustment_rule,
    scan_adjustment_candidates,
    stage_adjustment_proposal,
)
from app.execution.live_executor import LiveOrderExecutor
from app.execution.live_exit import submit_live_position_exit
from app.execution.reconciler import reconcile_orders_and_trades
from app.models.trading import BrokerOrder, Execution, Position
from app.models.user import User

router = APIRouter(prefix="/trading", tags=["Trading"])


class ApprovedOrderSubmitRequest(BaseModel):
    proposal_id: uuid.UUID
    approval_id: uuid.UUID
    idempotency_key: str | None = Field(default=None, max_length=128)


@router.get("/orders")
async def list_live_orders(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(BrokerOrder)
            .where(BrokerOrder.user_id == current_user.id)
            .order_by(desc(BrokerOrder.created_at))
            .limit(50)
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "proposal_id": str(r.proposal_id) if r.proposal_id else None,
            "broker_order_id": r.broker_order_id,
            "order_tag": r.order_tag,
            "exchange": r.exchange,
            "product_type": r.product_type,
            "trading_symbol": r.trading_symbol,
            "side": r.side,
            "quantity": r.quantity,
            "filled_quantity": r.filled_quantity,
            "average_fill_price": str(r.average_fill_price) if r.average_fill_price is not None else None,
            "status": r.status,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]


@router.get("/orders/{order_id}")
async def get_live_order(
    order_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    r = await db.scalar(select(BrokerOrder).where(BrokerOrder.id == order_id, BrokerOrder.user_id == current_user.id))
    if r is None:
        raise NotFoundError("BrokerOrder", str(order_id))
    return {
        "id": str(r.id),
        "broker_order_id": r.broker_order_id,
        "idempotency_key": r.idempotency_key,
        "trading_symbol": r.trading_symbol,
        "side": r.side,
        "quantity": r.quantity,
        "filled_quantity": r.filled_quantity,
        "status": r.status,
        "rejection_reason": r.rejection_reason,
    }


@router.get("/positions")
async def list_live_positions(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(Position).where(Position.user_id == current_user.id).order_by(desc(Position.opened_at)).limit(50)
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "basket_id": str(r.basket_id) if r.basket_id else None,
            "underlying_name": r.underlying_name,
            "strategy_code": r.strategy_code,
            "exchange": r.exchange,
            "product_type": r.product_type,
            "holding_mode": r.holding_mode,
            "trading_symbol": r.trading_symbol,
            "side": r.side,
            "quantity": r.quantity,
            "average_entry_price": str(r.average_entry_price),
            "current_price": str(r.current_price),
            "initial_stop_loss_price": str(r.initial_stop_loss_price)
            if r.initial_stop_loss_price is not None
            else None,
            "stop_loss_price": str(r.stop_loss_price),
            "target_price": str(r.target_price),
            "trailing_sl_pct": str(r.trailing_sl_pct) if r.trailing_sl_pct is not None else None,
            "realized_pnl_inr": str(r.realized_pnl_inr),
            "unrealized_pnl_inr": str(r.unrealized_pnl_inr),
            "status": r.status,
            "exit_reason": r.exit_reason,
            "opened_at": r.opened_at.isoformat(),
            "closed_at": r.closed_at.isoformat() if r.closed_at else None,
        }
        for r in rows
    ]


@router.get("/executions")
async def list_live_executions(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(Execution)
            .join(BrokerOrder, Execution.broker_order_id_fk == BrokerOrder.id)
            .where(BrokerOrder.user_id == current_user.id)
            .order_by(desc(Execution.executed_at))
            .limit(50)
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "broker_trade_id": r.broker_trade_id,
            "trading_symbol": r.trading_symbol,
            "side": r.side,
            "quantity": r.quantity,
            "fill_price": str(r.fill_price),
            "executed_at": r.executed_at.isoformat(),
        }
        for r in rows
    ]


@router.get("/funds")
async def get_trading_funds(
    _user: Annotated[User, Depends(get_current_user)],
) -> dict[str, Any]:
    funds = await get_broker_adapter().get_funds()
    return funds.model_dump(mode="json")


@router.get("/margin")
async def estimate_trading_margin(
    _user: Annotated[User, Depends(get_current_user)],
    token: str = "50001",  # noqa: S107
    trading_symbol: str = "NIFTY",
    quantity: int = 75,
    price: Decimal = Decimal("100.00"),
) -> dict[str, Any]:
    margin = await get_broker_adapter().get_margin(
        [
            MarginLegRequest(
                token=token,
                trading_symbol=trading_symbol,
                side="BUY",
                quantity=quantity,
                price=price,
            )
        ]
    )
    return margin.model_dump(mode="json")


@router.post("/orders")
async def submit_approved_live_order(
    payload: ApprovedOrderSubmitRequest,
    current_user: Annotated[User, Depends(require_fresh_mfa(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Never allows generic unapproved order placement; derives idempotency server-side from approval_id."""
    executor = LiveOrderExecutor(get_broker_adapter())
    return await executor.execute_approved_proposal(
        db,
        user_id=current_user.id,
        proposal_id=payload.proposal_id,
        approval_id=payload.approval_id,
    )


@router.post("/orders/{order_id}/cancel")
async def cancel_live_order(
    order_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    order = await db.scalar(
        select(BrokerOrder).where(BrokerOrder.id == order_id, BrokerOrder.user_id == current_user.id)
    )
    if order is None:
        raise NotFoundError("BrokerOrder", str(order_id))
    if not order.broker_order_id:
        return {"status": order.status, "message": "No broker_order_id assigned"}
    res = await get_broker_adapter().cancel_order(order.broker_order_id)
    if res.accepted:
        order.status = "CANCEL_REQUESTED"
        await db.commit()
    return {"order_id": str(order.id), "status": order.status, "broker_accepted": res.accepted}


@router.post("/positions/{position_id}/exit")
async def exit_live_position(
    position_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Submit an emergency/manual closing broker order for an open live position and audit-log it."""
    pos = await db.scalar(select(Position).where(Position.id == position_id, Position.user_id == current_user.id))
    if pos is None:
        raise NotFoundError("Position", str(position_id))
    return await submit_live_position_exit(
        db,
        broker=get_broker_adapter(),
        pos=pos,
        user_id=current_user.id,
        actor_user_id=current_user.id,
        reason="MANUAL_EXIT",
    )


@router.post("/reconcile")
async def trigger_reconciliation(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await reconcile_orders_and_trades(db, broker=get_broker_adapter(), user_id=current_user.id)


@router.get("/slippage-report")
async def get_trading_slippage_report(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    days: int = Query(default=7, ge=1, le=90),
) -> dict[str, Any]:
    return await build_weekly_slippage_report(db, user_id=current_user.id, days=days)


class AdjustmentBacktestRequest(BaseModel):
    rule_code: str = Field(min_length=3, max_length=64)
    underlying_name: str = Field(default="NIFTY", min_length=2, max_length=64)


class StageAdjustmentRequest(BaseModel):
    adjustment_rule: str = Field(min_length=3, max_length=64)


@router.get("/adjustments/candidates")
async def get_adjustment_candidates(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    return await scan_adjustment_candidates(db, get_broker_adapter(), user_id=current_user.id)


@router.post("/adjustments/backtest")
async def run_adjustment_rule_backtest(
    payload: AdjustmentBacktestRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await backtest_adjustment_rule(
        db,
        rule_code=payload.rule_code,
        underlying_name=payload.underlying_name,
        actor_user_id=current_user.id,
    )


@router.post("/adjustments/{basket_id}/stage-proposal")
async def stage_adjustment_proposal_route(
    basket_id: str,
    payload: StageAdjustmentRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await stage_adjustment_proposal(
        db,
        get_broker_adapter(),
        user_id=current_user.id,
        basket_id=basket_id,
        adjustment_rule=payload.adjustment_rule,
    )
