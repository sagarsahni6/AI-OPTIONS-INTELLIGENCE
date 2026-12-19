from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.slippage import build_weekly_slippage_report
from app.auth.dependencies import get_current_user, require_fresh_mfa, require_roles, verify_fresh_mfa_step_up
from app.brokers.base import MarginLegRequest
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole, get_settings
from app.core.exceptions import NotFoundError, SafetyViolationError
from app.database.session import get_db_session
from app.execution.adjustment_engine import (
    backtest_adjustment_rule,
    scan_adjustment_candidates,
    stage_adjustment_proposal,
)
from app.execution.live_executor import LiveOrderExecutor
from app.execution.live_exit import submit_live_position_exit
from app.execution.reconciler import reconcile_orders_and_trades
from app.execution.square_off import build_square_off_preview, execute_square_off_all
from app.greeks.bsm import compute_option_greeks
from app.models.market import Instrument, OptionChainSnapshot
from app.models.trading import BrokerOrder, Execution, Position
from app.models.user import User
from app.websocket.hub import publish_order_update

router = APIRouter(prefix="/trading", tags=["Trading"])


def _position_enrichment(
    pos: Position,
    *,
    instrument: Instrument | None,
    spot_price: Decimal | None,
) -> dict[str, Any]:
    """Expiry/Greeks/margin/IV for one live position; nulls when inputs are missing.

    Greeks are position-level: per-unit BSM Greek x side sign (BUY +1, SELL -1)
    x quantity, matching the portfolio heatmap convention. Greeks are only
    emitted when implied volatility actually solved from the position's
    current price — the BSM fallback IV is never presented as market truth.
    Margin: long-option margin equals premium paid (entry x qty); short-leg
    SPAN margin is not derivable locally and stays null (Unavailable).
    """
    expiry_date = instrument.expiry_date if instrument is not None else None
    delta: float | None = None
    theta: float | None = None
    gamma: float | None = None
    vega: float | None = None
    iv_pct: float | None = None
    if (
        instrument is not None
        and instrument.option_type in {"CE", "PE"}
        and instrument.strike_price is not None
        and expiry_date is not None
        and spot_price is not None
        and spot_price > Decimal("0")
        and pos.current_price is not None
        and pos.current_price > Decimal("0")
    ):
        try:
            greeks = compute_option_greeks(
                spot_price=spot_price,
                strike_price=instrument.strike_price,
                expiry_date=expiry_date,
                option_type=instrument.option_type,
                market_price=pos.current_price,
            )
            if greeks.implied_volatility is not None:
                sign = Decimal("1") if pos.side.upper() == "BUY" else Decimal("-1")
                qty = Decimal(pos.quantity)
                delta = float((greeks.delta * sign * qty).quantize(Decimal("0.0001")))
                gamma = float((greeks.gamma * sign * qty).quantize(Decimal("0.000001")))
                theta = float((greeks.theta_per_day * sign * qty).quantize(Decimal("0.01")))
                vega = float((greeks.vega_per_1pct * sign * qty).quantize(Decimal("0.01")))
                iv_pct = float(greeks.implied_volatility)
        except Exception:
            delta = theta = gamma = vega = iv_pct = None
    margin_inr: str | None = None
    if pos.side.upper() == "BUY":
        margin_inr = str((pos.average_entry_price * Decimal(pos.quantity)).quantize(Decimal("0.01")))
    return {
        "expiry_date": expiry_date.isoformat() if expiry_date is not None else None,
        "delta": delta,
        "theta": theta,
        "gamma": gamma,
        "vega": vega,
        "margin_inr": margin_inr,
        "iv_pct": iv_pct,
    }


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
    # Enrichment inputs: instruments by token + latest recorded spot per
    # underlying. Both are best-effort lookups; missing data yields null
    # Greeks/IV rather than fabricated values. (No portfolio-level summary
    # object exists on this list response, so portfolio aggregates are not
    # attached here; /portfolio/heatmap remains the aggregate surface.)
    tokens = [r.symbol_token for r in rows if r.symbol_token]
    inst_by_token: dict[str, Instrument] = {}
    if tokens:
        inst_rows = (
            await db.scalars(select(Instrument).where(Instrument.token.in_(tokens)))
        ).all()
        inst_by_token = {i.token: i for i in inst_rows}
    underlyings = {
        (
            r.underlying_name
            or (inst_by_token[r.symbol_token].underlying_name if r.symbol_token in inst_by_token else "")
        )
        for r in rows
    }
    spot_by_underlying: dict[str, Decimal] = {}
    for underlying in sorted(u for u in underlyings if u):
        snap = await db.scalar(
            select(OptionChainSnapshot)
            .where(OptionChainSnapshot.underlying_name == underlying)
            .order_by(desc(OptionChainSnapshot.snapshot_ts))
            .limit(1)
        )
        if snap is not None and snap.spot_price is not None and snap.spot_price > Decimal("0"):
            spot_by_underlying[underlying] = snap.spot_price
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
            **_position_enrichment(
                r,
                instrument=inst_by_token.get(r.symbol_token),
                spot_price=spot_by_underlying.get(
                    r.underlying_name
                    or (inst_by_token[r.symbol_token].underlying_name if r.symbol_token in inst_by_token else "")
                ),
            ),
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
        await publish_order_update(
            current_user.id,
            order_id=order.id,
            status=order.status,
            trading_symbol=order.trading_symbol,
            updated_at=order.updated_at,
        )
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


class SquareOffAllRequest(BaseModel):
    snapshot_hash: str = Field(min_length=16, max_length=128)
    mfa_code: str | None = Field(default=None, max_length=16)
    confirm: bool = False


@router.get("/square-off-all/preview")
async def preview_square_off_all(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Hash-bound snapshot of every exitable open position (live + paper)."""
    return await build_square_off_preview(db, user_id=current_user.id)


@router.post("/square-off-all")
async def square_off_all_positions(
    payload: SquareOffAllRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Exit every position in the preview snapshot.

    Fail-closed: requires confirm=true, a fresh MFA step-up (inline
    ``mfa_code`` or a <=5-minute verified session), and an exact
    ``snapshot_hash`` match — drift returns 409 with zero exits.
    """
    if not payload.confirm:
        raise SafetyViolationError(
            "Square-off-all requires explicit confirmation (confirm=true)",
            code="CONFIRMATION_REQUIRED",
        )
    await verify_fresh_mfa_step_up(request, current_user, db, inline_code=payload.mfa_code)
    return await execute_square_off_all(
        db,
        broker=get_broker_adapter(),
        user_id=current_user.id,
        snapshot_hash=payload.snapshot_hash,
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
    # H-11: manual staging honours the same enable flag as auto paths.
    if not get_settings().condor_adjustment_enabled:
        raise SafetyViolationError(
            "Condor adjustments are disabled (CONDOR_ADJUSTMENT_ENABLED=false)",
            code="ADJUSTMENT_DISABLED",
        )
    return await stage_adjustment_proposal(
        db,
        get_broker_adapter(),
        user_id=current_user.id,
        basket_id=basket_id,
        adjustment_rule=payload.adjustment_rule,
    )
