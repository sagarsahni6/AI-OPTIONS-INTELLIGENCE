"""Regime Lab endpoints (read-only analytics; never gates trades)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.database.session import get_db_session
from app.models.user import User
from app.regimes.lab import build_suitability_matrix, get_current_regime_lab, get_regime_history

router = APIRouter(prefix="/tools/regime", tags=["Advanced Tools"])


@router.get("/current")
async def get_current_regime(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str = Query(default="NIFTY", min_length=1, max_length=32),
    timeframe: str = Query(default="5m", pattern="^(1m|3m|5m|15m|30m|60m|1D)$"),
) -> dict[str, Any]:
    """Current Regime Lab read (records a throttled snapshot)."""
    return await get_current_regime_lab(db, underlying=underlying, timeframe=timeframe)


@router.get("/history")
async def get_regime_lab_history(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str = Query(default="NIFTY", min_length=1, max_length=32),
    days: int = Query(default=7, ge=1, le=90),
) -> dict[str, Any]:
    """Recorded Regime Lab snapshots for one underlying, newest first."""
    return await get_regime_history(db, underlying=underlying, days=days)


@router.get("/suitability")
async def get_regime_suitability(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Strategy × regime-bucket expectancy from shadow + backtest evidence."""
    return await build_suitability_matrix(db)
