"""API v1 endpoints for AI-Powered Equity Delivery (CNC)."""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, require_roles, verify_fresh_mfa_step_up
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.database.session import get_db_session
from app.equity_delivery.agents import get_delivery_agents_status
from app.equity_delivery.ensemble import DeliveryHorizon
from app.equity_delivery.risk_manager import calculate_cnc_charges
from app.equity_delivery.service import EquityDeliveryService
from app.equity_delivery.universe import list_delivery_sectors
from app.models.user import User

router = APIRouter(prefix="/equity-delivery", tags=["Equity Delivery"])


class ScanRequest(BaseModel):
    horizon: DeliveryHorizon = DeliveryHorizon.SWING
    custom_watchlist: list[str] = Field(default_factory=list)
    sector_filter: str | None = None
    min_score: float = Field(default=62.0, ge=0.0, le=100.0)
    limit: int = Field(default=15, ge=1, le=50)
    capital_inr: float = Field(default=500_000.0, ge=10_000.0, le=100_000_000.0)
    use_nim_ai: bool = True


class ApproveSignalRequest(BaseModel):
    mode: Literal["PAPER", "LIVE"] = "PAPER"
    qty_override: int | None = Field(default=None, ge=1)
    bypass_sector_cap: bool = False


class AnalyzeSymbolRequest(BaseModel):
    horizon: DeliveryHorizon = DeliveryHorizon.SWING
    capital_inr: float = Field(default=500_000.0, ge=10_000.0, le=100_000_000.0)
    use_nim_ai: bool = True
    refresh_sentiment: bool = False


class DeliverySettingsRequest(BaseModel):
    capital_inr: float = Field(default=100_000.0, ge=10_000.0, le=100_000_000.0)
    max_sector_pct: float = Field(default=35.0, ge=10.0, le=100.0)
    max_deployed_pct: float = Field(default=85.0, ge=20.0, le=100.0)
    auto_trade_paper: bool = False
    risk_per_trade_pct: float = Field(default=1.0, ge=0.1, le=3.0)
    paper_proof_mode: bool = True
    max_positions: int = Field(default=6, ge=1, le=20)
    heat_cap_pct: float = Field(default=4.0, ge=0.5, le=15.0)
    max_sector_risk_pct: float = Field(default=25.0, ge=5.0, le=60.0)
    cash_reserve_pct: float = Field(default=20.0, ge=0.0, le=60.0)


class UpdatePositionRiskRequest(BaseModel):
    stop_loss: float = Field(gt=0.0)
    target_1: float = Field(gt=0.0)
    target_2: float = Field(gt=0.0)


class BacktestRequest(BaseModel):
    horizon: DeliveryHorizon = DeliveryHorizon.SWING
    lookback_days: int = Field(default=90, ge=40, le=200)
    capital_inr: float = Field(default=500_000.0, ge=10_000.0, le=100_000_000.0)


class RecheckHoldingRequest(BaseModel):
    use_nim_ai: bool = True


class WalkForwardBacktestRequest(BaseModel):
    symbols: list[str] = Field(default_factory=list)
    horizon: DeliveryHorizon = DeliveryHorizon.SWING
    lookback_days: int = Field(default=365, ge=90, le=1500)
    capital_inr: float = Field(default=100_000.0, ge=10_000.0, le=100_000_000.0)


class AddOnRequest(BaseModel):
    add_qty: int = Field(ge=1, le=100_000)


def _svc() -> EquityDeliveryService:
    return EquityDeliveryService(get_broker_adapter())


@router.get("/agents")
async def list_delivery_agents(
    _current_user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """List the 7 specialized Equity Delivery AI Agents and their latest telemetry."""
    agents = get_delivery_agents_status()
    return {"agents": agents, "count": len(agents)}


@router.post("/analyze/{symbol}")
async def analyze_delivery_symbol(
    symbol: str,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: AnalyzeSymbolRequest | None = None,
) -> dict:
    """Run all 7 Equity Delivery AI Agents + live News & Social Sentiment on any NSE symbol."""
    req = payload or AnalyzeSymbolRequest()
    signal = await _svc().analyze_symbol_with_agents(
        db,
        user_id=current_user.id,
        symbol=symbol,
        horizon=req.horizon,
        capital_inr=req.capital_inr,
        use_nim_ai=req.use_nim_ai,
        refresh_sentiment=req.refresh_sentiment,
    )
    return {"signal": signal, "agents": get_delivery_agents_status()}


@router.get("/sectors")
async def get_delivery_sectors(
    _current_user: Annotated[User, Depends(get_current_user)],
    horizon: DeliveryHorizon | None = Query(default=None),
) -> dict:
    """List available NSE Equity Delivery sectors."""
    return {
        "sectors": list_delivery_sectors(
            breakout_radar=(horizon == DeliveryHorizon.BREAKOUT_RADAR)
        )
    }


@router.get("/signals")
async def list_delivery_signals(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    horizon: DeliveryHorizon | None = Query(default=None),
    sector: str | None = Query(default=None),
    min_score: float = Query(default=0.0, ge=0.0, le=100.0),
    status: str | None = Query(default=None),
    auto_scan: bool = Query(default=True),
) -> dict:
    """List fresh PENDING (default) or filtered historical AI Equity Delivery signals."""
    svc = _svc()
    items = await svc.list_signals(
        db,
        user_id=current_user.id,
        horizon=horizon,
        sector=sector,
        min_score=min_score,
        status=status,
    )
    target_horizon = horizon or DeliveryHorizon.SWING
    scan_in_progress = svc.is_scan_locked(current_user.id, target_horizon)
    if (
        auto_scan
        and not items
        and not scan_in_progress
        and (status is None or status.strip().upper() == "PENDING")
        and svc.should_auto_scan(current_user.id, target_horizon)
    ):
        items = await svc.scan_and_persist(
            db,
            user_id=current_user.id,
            horizon=target_horizon,
            sector_filter=sector,
            min_score=max(58.0, min_score),
            use_nim_ai=False,
        )
    return {
        "signals": items,
        "count": len(items),
        "scan_in_progress": svc.is_scan_locked(current_user.id, target_horizon),
    }


@router.post("/scan")
async def run_delivery_scan(
    payload: ScanRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Trigger an on-demand AI Equity Delivery universe scan."""
    items = await _svc().scan_and_persist(
        db,
        user_id=current_user.id,
        horizon=payload.horizon,
        custom_watchlist=payload.custom_watchlist or None,
        sector_filter=payload.sector_filter,
        min_score=payload.min_score,
        limit=payload.limit,
        capital_inr=payload.capital_inr,
        use_nim_ai=payload.use_nim_ai,
    )
    auto_count = sum(1 for item in items if item.get("status") == "APPROVED")
    return {"scanned": len(items), "auto_executed": auto_count, "signals": items}


@router.post("/signals/{signal_id}/approve")
async def approve_delivery_signal(
    signal_id: uuid.UUID,
    payload: ApproveSignalRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """1-click approval to place a CNC/DELIVERY order (Paper or Live Angel One)."""
    if payload.mode == "LIVE":
        await verify_fresh_mfa_step_up(request, current_user, db)
    position = await _svc().approve_signal(
        db,
        user_id=current_user.id,
        signal_id=signal_id,
        mode=payload.mode,
        qty_override=payload.qty_override,
        bypass_sector_cap=payload.bypass_sector_cap,
    )
    return {"status": "APPROVED", "position": position}


@router.post("/signals/{signal_id}/reject")
async def reject_delivery_signal(
    signal_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Dismiss a Delivery signal."""
    return await _svc().reject_signal(db, user_id=current_user.id, signal_id=signal_id)


@router.get("/positions")
async def list_delivery_positions(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    status: str | None = Query(default=None),
) -> dict:
    """List Equity Delivery positions with trailing SL and P&L."""
    items = await _svc().list_positions(db, user_id=current_user.id, status=status)
    return {"positions": items, "count": len(items)}


@router.post("/positions/monitor")
async def monitor_delivery_positions(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Refresh live MTM, T1 partial profit booking, and Trailing SL across open Delivery positions."""
    svc = _svc()
    summary = await svc.monitor_open_positions(db, user_id=current_user.id)
    positions = await svc.list_positions(db, user_id=current_user.id)
    return {"summary": summary, "positions": positions}


@router.post("/positions/{position_id}/exit")
async def exit_delivery_position(
    position_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """1-click manual exit for an open Equity Delivery position."""
    pos = await _svc().exit_position(db, user_id=current_user.id, position_id=position_id)
    return {"status": "CLOSED", "position": pos}


@router.patch("/positions/{position_id}/risk")
async def update_delivery_position_risk(
    position_id: uuid.UUID,
    payload: UpdatePositionRiskRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Update Stop-Loss, Target 1, or Target 2 on an open Equity Delivery holding."""
    pos = await _svc().update_position_risk(
        db,
        user_id=current_user.id,
        position_id=position_id,
        stop_loss=payload.stop_loss,
        target_1=payload.target_1,
        target_2=payload.target_2,
    )
    return {"status": "UPDATED", "position": pos}


@router.post("/positions/{position_id}/recheck")
async def recheck_delivery_position(
    position_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: RecheckHoldingRequest | None = None,
) -> dict:
    """Ask the 7-Agent Committee to re-evaluate an open CNC holding (HOLD/TRAIL/BOOK_PARTIAL/EXIT)."""
    req = payload or RecheckHoldingRequest()
    return await _svc().recheck_position_with_agents(
        db,
        user_id=current_user.id,
        position_id=position_id,
        use_nim_ai=req.use_nim_ai,
    )


@router.get("/instruments")
async def search_delivery_instruments(
    _current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    q: str = Query(default=""),
    limit: int = Query(default=15, ge=1, le=50),
) -> dict:
    """Autocomplete search across synced NSE EQ equities."""
    items = await _svc().search_instruments(db, query=q, limit=limit)
    return {"instruments": items, "count": len(items)}


@router.get("/settings")
async def get_delivery_settings(
    current_user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Get Equity Delivery portfolio risk caps & Paper Auto-Pilot setting."""
    return await EquityDeliveryService.get_delivery_settings(current_user.id)


@router.put("/settings")
async def update_delivery_settings(
    payload: DeliverySettingsRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
) -> dict:
    """Update Equity Delivery portfolio risk caps & Paper Auto-Pilot setting."""
    return await EquityDeliveryService.update_delivery_settings(
        current_user.id,
        capital_inr=payload.capital_inr,
        max_sector_pct=payload.max_sector_pct,
        max_deployed_pct=payload.max_deployed_pct,
        auto_trade_paper=payload.auto_trade_paper,
        risk_per_trade_pct=payload.risk_per_trade_pct,
        paper_proof_mode=payload.paper_proof_mode,
        max_positions=payload.max_positions,
        heat_cap_pct=payload.heat_cap_pct,
        max_sector_risk_pct=payload.max_sector_risk_pct,
        cash_reserve_pct=payload.cash_reserve_pct,
    )


@router.get("/charges-preview")
async def get_cnc_charges_preview(
    _current_user: Annotated[User, Depends(get_current_user)],
    qty: int = Query(default=1, ge=1),
    price: float = Query(default=100.0, gt=0.0),
    side: Literal["BUY", "SELL"] = Query(default="BUY"),
) -> dict:
    """Calculate statutory NSE CNC Delivery charges & breakeven %."""
    return calculate_cnc_charges(qty=qty, price=price, side=side)


@router.get("/analytics")
async def get_delivery_analytics(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Return historical Equity Delivery win-rate, sector exposure & live regime snapshot."""
    return await _svc().get_analytics(db, user_id=current_user.id)


@router.post("/backtest/{symbol}")
async def run_delivery_backtest(
    symbol: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: BacktestRequest | None = None,
) -> dict:
    """Run a walk-forward historical signal backtest over trailing daily candles."""
    _ = current_user
    req = payload or BacktestRequest()
    return await _svc().run_backtest(
        db,
        symbol=symbol,
        horizon=req.horizon,
        lookback_days=req.lookback_days,
        capital_inr=req.capital_inr,
    )


@router.get("/plans")
async def list_delivery_plans(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    status: str | None = Query(default=None),
) -> dict:
    """List trigger-based trade plans (WAITING/TRIGGERED/ENTERED/EXPIRED/INVALIDATED)."""
    items = await _svc().list_plans(db, user_id=current_user.id, status=status)
    return {"plans": items, "count": len(items)}


@router.get("/portfolio-risk")
async def get_delivery_portfolio_risk(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Portfolio heat, sector risk, drawdown ladder and regime state."""
    return await _svc().get_portfolio_risk(db, user_id=current_user.id)


@router.get("/journal")
async def get_delivery_journal(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Closed paper trades with R multiples, MAE/MFE and expectancy summary."""
    return await _svc().get_journal(db, user_id=current_user.id)


@router.get("/paper-proof")
async def get_delivery_paper_proof(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Paper-proof criteria state; live CNC remains locked until all pass."""
    return await _svc().get_paper_proof(db, user_id=current_user.id)


@router.get("/universe")
async def get_delivery_universe_board(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Universe tiers and veto reasons from the latest scan."""
    return await _svc().get_universe_board(db, user_id=current_user.id)


@router.post("/backtest-walkforward")
async def run_delivery_walkforward_backtest(
    payload: WalkForwardBacktestRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Walk-forward multi-symbol backtest with ladder parity and full costs."""
    _ = current_user
    return await _svc().run_walkforward_backtest(
        db,
        symbols=payload.symbols or None,
        horizon=payload.horizon,
        lookback_days=payload.lookback_days,
        capital_inr=payload.capital_inr,
    )


@router.post("/positions/{position_id}/add-on")
async def add_on_delivery_position(
    position_id: uuid.UUID,
    payload: AddOnRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Pyramid add-on (paper only; requires +1R progress and a raised stop)."""
    pos = await _svc().add_on_position(
        db, user_id=current_user.id, position_id=position_id, add_qty=payload.add_qty
    )
    return {"status": "ADDED", "position": pos}
