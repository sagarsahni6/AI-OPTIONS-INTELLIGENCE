"""API v1 endpoints for AI-Powered Equity Delivery (CNC)."""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.database.session import get_db_session
from app.equity_delivery.agents import get_delivery_agents_status
from app.equity_delivery.ensemble import DeliveryHorizon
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


class AnalyzeSymbolRequest(BaseModel):
    horizon: DeliveryHorizon = DeliveryHorizon.SWING
    capital_inr: float = Field(default=500_000.0, ge=10_000.0, le=100_000_000.0)
    use_nim_ai: bool = True
    refresh_sentiment: bool = False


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
) -> dict:
    """List persisted AI Equity Delivery signals for the current user."""
    svc = _svc()
    items = await svc.list_signals(
        db,
        user_id=current_user.id,
        horizon=horizon,
        sector=sector,
        min_score=min_score,
        status=status,
    )
    if not items and not status:
        items = await svc.scan_and_persist(
            db,
            user_id=current_user.id,
            horizon=horizon or DeliveryHorizon.SWING,
            sector_filter=sector,
            min_score=max(60.0, min_score),
        )
    return {"signals": items, "count": len(items)}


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
    return {"scanned": len(items), "signals": items}


@router.post("/signals/{signal_id}/approve")
async def approve_delivery_signal(
    signal_id: uuid.UUID,
    payload: ApproveSignalRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """1-click approval to place a CNC/DELIVERY order (Paper or Live Angel One)."""
    position = await _svc().approve_signal(
        db,
        user_id=current_user.id,
        signal_id=signal_id,
        mode=payload.mode,
        qty_override=payload.qty_override,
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
