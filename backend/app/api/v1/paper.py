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
from app.core.config import TradingMode, UserRole, get_settings
from app.core.exceptions import SafetyViolationError
from app.core.locks import acquire_sqlite_write_lock
from app.core.market_session import get_nse_market_status
from app.database.session import get_db_session
from app.models.paper import PaperAccount, PaperOrder, PaperPosition
from app.models.user import User
from app.notifications.scanner import is_scan_in_progress, run_trade_suggestion_scan
from app.paper_trading.auto_trader import get_auto_trade_status, manage_open_auto_positions, update_auto_trade_config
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
    trailing_sl_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("50"))
    strategy_code: str = "MANUAL_PAPER"
    holding_mode: str = Field(default="INTRADAY", pattern=r"^(INTRADAY|SWING)$")


class BasketLegInput(BaseModel):
    trading_symbol: str = Field(min_length=2, max_length=128)
    side: str = Field(pattern=r"^(BUY|SELL)$")


class SubmitPaperBasketRequest(BaseModel):
    legs: list[BasketLegInput] = Field(min_length=2, max_length=6)
    lots: int = Field(default=1, ge=1, le=20)
    strategy_code: str = "MULTI_LEG_PAPER"
    holding_mode: str = Field(default="INTRADAY", pattern=r"^(INTRADAY|SWING)$")
    basket_stop_loss_inr: Decimal | None = None
    basket_target_inr: Decimal | None = None


class PartialExitRequest(BaseModel):
    fraction: Decimal = Field(default=Decimal("0.50"), ge=Decimal("0.10"), le=Decimal("0.90"))


class RollWingRequest(BaseModel):
    shift_steps: int = Field(default=1, ge=1, le=2)


class AutoTradeConfigRequest(BaseModel):
    enabled: bool
    min_confidence: float = Field(default=65.0, ge=50.0, le=99.0)  # paper default; see DEFAULT_AUTO_TRADE_CONFIG
    allow_ai_signals: bool = True
    allow_strategy_signals: bool = True
    holding_mode: str = Field(default="INTRADAY", pattern=r"^(INTRADAY|SWING)$")
    max_trades_per_scan: int = Field(default=2, ge=1, le=5)
    require_ai_alignment: bool | None = None
    paper_research_mode: bool | None = None
    min_reward_to_risk: float | None = Field(default=None, ge=0.5, le=5.0)
    min_liquidity_score: float | None = Field(default=None, ge=0.0, le=95.0)
    lot_sizing_mode: str | None = Field(default=None, pattern=r"^(FIXED_1_LOT|RISK_BUDGET|CONFIDENCE_SCALED)$")
    max_lots_per_trade: int | None = Field(default=None, ge=1, le=10)
    max_daily_auto_trades: int | None = Field(default=None, ge=1, le=30)
    cooldown_minutes: int | None = Field(default=None, ge=0, le=120)
    drawdown_pause_pct: float | None = Field(default=None, ge=10.0, le=100.0)
    trailing_sl_pct: float | None = Field(default=None, ge=3.0, le=50.0)
    auto_exit_on_time_stop: bool | None = None
    auto_exit_on_ai_reversal: bool | None = None
    avoid_opening_closing_window: bool | None = None
    partial_scale_out_enabled: bool | None = None
    auto_roll_untested_wings: bool | None = None
    avoid_midday_chop_ist: bool | None = None
    max_correlated_positions: int | None = Field(default=None, ge=1, le=5)
    enable_vix_kelly_sizing: bool | None = None
    scan_watchlist: list[str] | None = Field(default=None, min_length=1, max_length=75)


class AutoTradeRunRequest(BaseModel):
    instruments: list[str] | None = Field(default=None, max_length=75)
    timeframe: str = Field(default="5m")
    force: bool = True


def _engine() -> PaperTradingEngine:
    return PaperTradingEngine(get_broker_adapter())


@router.get("/account")
async def get_paper_account(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    engine = _engine()
    acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == current_user.id))
    if acc is None:
        acc = await engine.get_or_create_account(db, current_user.id)
        async with acquire_sqlite_write_lock(db):
            await db.commit()
    open_rows = list(
        (
            await db.scalars(
                select(PaperPosition).where(
                    PaperPosition.paper_account_id == acc.id,
                    PaperPosition.status == "OPEN",
                )
            )
        ).all()
    )
    live_overlay = (
        await engine.get_open_positions_live_overlay(db, current_user.id, acc=acc, positions=open_rows)
        if open_rows
        else {}
    )
    unrealized_pnl = sum((mtm for _, mtm in live_overlay.values()), Decimal("0.00")).quantize(Decimal("0.01"))
    net_pnl = (acc.realized_pnl_inr + unrealized_pnl).quantize(Decimal("0.01"))
    return {
        "id": str(acc.id),
        "provenance": "PAPER",
        "initial_capital_inr": str(acc.initial_capital_inr.quantize(Decimal("0.01"))),
        "cash_balance_inr": str(acc.cash_balance_inr.quantize(Decimal("0.01"))),
        "reserved_margin_inr": str(acc.reserved_margin_inr.quantize(Decimal("0.01"))),
        "available_funds_inr": str((acc.cash_balance_inr - acc.reserved_margin_inr).quantize(Decimal("0.01"))),
        "realized_pnl_inr": str(acc.realized_pnl_inr.quantize(Decimal("0.01"))),
        "unrealized_pnl_inr": str(unrealized_pnl),
        "net_pnl_inr": str(net_pnl),
        "open_positions_count": len(live_overlay),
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
        trailing_sl_pct=payload.trailing_sl_pct,
        strategy_code=payload.strategy_code,
        holding_mode=payload.holding_mode,
    )


@router.post("/baskets")
async def submit_paper_basket(
    payload: SubmitPaperBasketRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await _engine().submit_basket(
        db,
        user_id=current_user.id,
        legs=[leg.model_dump() for leg in payload.legs],
        lots=payload.lots,
        strategy_code=payload.strategy_code,
        holding_mode=payload.holding_mode,
        basket_stop_loss_inr=payload.basket_stop_loss_inr,
        basket_target_inr=payload.basket_target_inr,
    )


@router.post("/baskets/{basket_id}/exit")
async def exit_paper_basket(
    basket_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await _engine().exit_basket(db, user_id=current_user.id, basket_id=basket_id)


@router.post("/baskets/{basket_id}/roll-wing")
async def roll_paper_basket_wing(
    basket_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: RollWingRequest | None = None,
) -> dict[str, Any]:
    req = payload or RollWingRequest()
    return await _engine().roll_untested_wing(
        db,
        user_id=current_user.id,
        basket_id=basket_id,
        shift_steps=req.shift_steps,
    )


@router.get("/positions")
async def list_paper_positions(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    engine = _engine()
    acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == current_user.id))
    if acc is None:
        acc = await engine.get_or_create_account(db, current_user.id)
        async with acquire_sqlite_write_lock(db):
            await db.commit()
    rows = (
        await db.scalars(
            select(PaperPosition)
            .where(PaperPosition.paper_account_id == acc.id)
            .order_by(desc(PaperPosition.opened_at))
            .limit(50)
        )
    ).all()
    open_rows = [r for r in rows if r.status == "OPEN"]
    live_overlay = (
        await engine.get_open_positions_live_overlay(db, current_user.id, acc=acc, positions=open_rows)
        if open_rows
        else {}
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        live_ltp, live_mtm = (
            live_overlay.get(r.id, (r.current_price, r.unrealized_pnl_inr))
            if r.status == "OPEN"
            else (r.current_price, r.unrealized_pnl_inr)
        )
        out.append(
            {
                "id": str(r.id),
                "basket_id": str(r.basket_id) if r.basket_id else None,
                "underlying_name": r.underlying_name,
                "strategy_code": r.strategy_code,
                "exchange": r.exchange,
                "holding_mode": r.holding_mode,
                "trading_symbol": r.trading_symbol,
                "side": r.side,
                "quantity": r.quantity,
                "initial_quantity": r.initial_quantity,
                "lot_size": r.lot_size,
                "partial_exit_taken": r.partial_exit_taken,
                "adjustment_count": r.adjustment_count,
                "average_entry_price": str(r.average_entry_price),
                "current_price": str(live_ltp),
                "initial_stop_loss_price": str(r.initial_stop_loss_price)
                if r.initial_stop_loss_price is not None
                else None,
                "stop_loss_price": str(r.stop_loss_price) if r.stop_loss_price else None,
                "target_price": str(r.target_price) if r.target_price else None,
                "trailing_sl_pct": str(r.trailing_sl_pct) if r.trailing_sl_pct else None,
                "breakeven_triggered": r.breakeven_triggered,
                "basket_stop_loss_inr": str(r.basket_stop_loss_inr) if r.basket_stop_loss_inr is not None else None,
                "basket_target_inr": str(r.basket_target_inr) if r.basket_target_inr is not None else None,
                "realized_pnl_inr": str(r.realized_pnl_inr.quantize(Decimal("0.01"))),
                "unrealized_pnl_inr": str(live_mtm.quantize(Decimal("0.01"))),
                "status": r.status,
                "exit_reason": r.exit_reason,
                "provenance": "PAPER",
                "opened_at": r.opened_at.isoformat(),
                "closed_at": r.closed_at.isoformat() if r.closed_at else None,
            }
        )
    return out


@router.post("/positions/{position_id}/exit")
async def exit_paper_position(
    position_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await _engine().exit_position(db, user_id=current_user.id, position_id=position_id)


@router.post("/positions/{position_id}/partial-exit")
async def partial_exit_paper_position(
    position_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: PartialExitRequest | None = None,
) -> dict[str, Any]:
    req = payload or PartialExitRequest()
    return await _engine().partial_exit_position(
        db,
        user_id=current_user.id,
        position_id=position_id,
        exit_fraction=req.fraction,
    )


@router.post("/monitor")
async def run_paper_monitor(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    actions = await _engine().monitor_open_positions(db, user_id=current_user.id)
    auto_lifecycle = await manage_open_auto_positions(
        db, broker=get_broker_adapter(), user_id=current_user.id, trigger_source="MONITOR"
    )
    all_actions = [*actions, *auto_lifecycle]
    return {"closed_count": len(all_actions), "actions": all_actions, "auto_lifecycle_actions": auto_lifecycle}


@router.post("/reset")
async def reset_paper_account(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await _engine().reset_account(db, user_id=current_user.id)


@router.get("/auto-trade/status")
async def get_paper_auto_trade_status(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    status = await get_auto_trade_status(db, current_user.id)
    return {"scan_in_progress": is_scan_in_progress(), **status}


@router.put("/auto-trade/config")
async def update_paper_auto_trade_config(
    payload: AutoTradeConfigRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    if payload.paper_research_mode is True and get_settings().trading_mode != TradingMode.PAPER:
        raise SafetyViolationError(
            "paper_research_mode is strictly forbidden outside PAPER mode",
            code="PAPER_RESEARCH_FORBIDDEN_IN_LIVE",
        )
    await update_auto_trade_config(
        db,
        user_id=current_user.id,
        updates=payload.model_dump(),
    )
    return await get_auto_trade_status(db, current_user.id)


@router.post("/auto-trade/run")
async def trigger_paper_auto_trade_run(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: AutoTradeRunRequest | None = None,
) -> dict[str, Any]:
    uid = current_user.id
    req = payload or AutoTradeRunRequest()
    settings = get_settings()
    mkt_status = get_nse_market_status()
    if settings.environment != "test" and not mkt_status.scanner_active:
        status = await get_auto_trade_status(db, uid)
        warning_msg = (
            f"NSE Market is CLOSED ({mkt_status.reason}). Automated scanning and execution are paused "
            f"until next open ({mkt_status.next_open_ist}). Enable 'After-Hours Testing Override' "
            "to run offline simulation scans."
        )
        return {
            "market_closed_warning": warning_msg,
            "scan_summary": {
                "scanned_instruments": [],
                "ai_analyzed_count": 0,
                "notifications_emitted": 0,
                "auto_traded_count": 0,
                "auto_trade_results": [],
                "paused_reason": warning_msg,
            },
            **status,
        }

    out = await run_trade_suggestion_scan(
        instruments=req.instruments,
        timeframe=req.timeframe,
        force=req.force,
        target_user_id=uid,
        db=db if settings.environment == "test" else None,
    )
    status = await get_auto_trade_status(db, uid)
    return {
        "scan_in_progress": is_scan_in_progress(),
        "scan_summary": {
            "scanned_instruments": out.get("scanned_instruments", []),
            "ai_analyzed_count": out.get("ai_analyzed_count", 0),
            "notifications_emitted": out.get("notifications_emitted", 0),
            "auto_traded_count": out.get("auto_traded_count", 0),
            "auto_trade_results": out.get("auto_trade_results", []),
            "skipped_reason": out.get("skipped_reason"),
        },
        **status,
    }
