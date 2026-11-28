from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.database.session import get_db_session
from app.models.paper import PaperOrder, PaperPosition
from app.models.user import User
from app.paper_trading.engine import PaperTradingEngine

router = APIRouter(prefix="/paper", tags=["Paper Trading"])


class SubmitPaperOrderRequest(BaseModel):
    trading_symbol: str = Field(min_length=2, max_length=128)
    side: str = Field(default="BUY", pattern=r"^(BUY|SELL)$")
    order_type: str = Field(default="MARKET", pattern=r"^(MARKET|LIMIT)$")
    lots: int = Field(default=1, ge=1, le=20)
    limit_price: Decimal | None = None
    stop_loss_price: Decimal | None = None
    target_price: Decimal | None = None
    strategy_code: str = "MANUAL_PAPER"


def _engine() -> PaperTradingEngine:
    return PaperTradingEngine(get_broker_adapter())


@router.get("/account")
async def get_paper_account(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    acc = await _engine().get_or_create_account(db, current_user.id)
    await db.commit()
    return {
        "id": str(acc.id),
        "provenance": "PAPER",
        "initial_capital_inr": str(acc.initial_capital_inr.quantize(Decimal("0.01"))),
        "cash_balance_inr": str(acc.cash_balance_inr.quantize(Decimal("0.01"))),
        "reserved_margin_inr": str(acc.reserved_margin_inr.quantize(Decimal("0.01"))),
        "available_funds_inr": str((acc.cash_balance_inr - acc.reserved_margin_inr).quantize(Decimal("0.01"))),
        "realized_pnl_inr": str(acc.realized_pnl_inr.quantize(Decimal("0.01"))),
        "total_charges_inr": str(acc.total_charges_inr.quantize(Decimal("0.01"))),
    }


@router.get("/orders")
async def list_paper_orders(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    acc = await _engine().get_or_create_account(db, current_user.id)
    rows = (
        await db.scalars(
            select(PaperOrder)
            .where(PaperOrder.paper_account_id == acc.id)
            .order_by(desc(PaperOrder.created_at))
            .limit(50)
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "trading_symbol": r.trading_symbol,
            "side": r.side,
            "order_type": r.order_type,
            "quantity": r.quantity,
            "filled_quantity": r.filled_quantity,
            "limit_price": str(r.limit_price) if r.limit_price else None,
            "average_fill_price": str(r.average_fill_price) if r.average_fill_price else None,
            "status": r.status,
            "provenance": "PAPER",
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]


@router.post("/orders")
async def submit_paper_order(
    payload: SubmitPaperOrderRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await _engine().submit_order(
        db,
        user_id=current_user.id,
        trading_symbol=payload.trading_symbol,
        side=payload.side,
        order_type=payload.order_type,
        lots=payload.lots,
        limit_price=payload.limit_price,
        stop_loss_price=payload.stop_loss_price,
        target_price=payload.target_price,
        strategy_code=payload.strategy_code,
    )


@router.get("/positions")
async def list_paper_positions(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    acc = await _engine().get_or_create_account(db, current_user.id)
    rows = (
        await db.scalars(
            select(PaperPosition)
            .where(PaperPosition.paper_account_id == acc.id)
            .order_by(desc(PaperPosition.opened_at))
            .limit(50)
        )
    ).all()
    return [
        {
            "id": str(r.id),
            "trading_symbol": r.trading_symbol,
            "side": r.side,
            "quantity": r.quantity,
            "average_entry_price": str(r.average_entry_price),
            "current_price": str(r.current_price),
            "stop_loss_price": str(r.stop_loss_price) if r.stop_loss_price else None,
            "target_price": str(r.target_price) if r.target_price else None,
            "realized_pnl_inr": str(r.realized_pnl_inr.quantize(Decimal("0.01"))),
            "unrealized_pnl_inr": str(r.unrealized_pnl_inr.quantize(Decimal("0.01"))),
            "status": r.status,
            "provenance": "PAPER",
            "opened_at": r.opened_at.isoformat(),
        }
        for r in rows
    ]


@router.post("/positions/{position_id}/exit")
async def exit_paper_position(
    position_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await _engine().exit_position(db, user_id=current_user.id, position_id=position_id)


@router.post("/monitor")
async def run_paper_monitor(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    actions = await _engine().monitor_open_positions(db, user_id=current_user.id)
    return {"closed_count": len(actions), "actions": actions}


@router.post("/reset")
async def reset_paper_account(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await _engine().reset_account(db, user_id=current_user.id)
