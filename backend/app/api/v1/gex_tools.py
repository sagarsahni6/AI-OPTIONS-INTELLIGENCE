"""GEX Visualizer endpoints (read-only analytics; never gates trades).

Serves the dealer gamma-exposure profile (strike bars, flip, walls,
max-pain curve) and a delta-hedging flow simulation under a hypothetical
spot shift. Both endpoints read the enriched option chain through
``AnalyticsService`` — the same source as ``/analytics/gex-v2`` — and
delegate all maths to ``app.option_chain.gex_visualizer``.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.auth.dependencies import get_current_user
from app.brokers.factory import get_broker_adapter
from app.database.session import get_db_session
from app.models.user import User
from app.option_chain.gex_visualizer import (
    SHIFT_PCT_MAX,
    SHIFT_PCT_MIN,
    build_gex_visualizer_payload,
    simulate_dealer_hedging,
)

router = APIRouter(prefix="/tools/gex", tags=["Advanced Tools"])


def _svc() -> AnalyticsService:
    return AnalyticsService(get_broker_adapter())


@router.get("/profile")
async def get_gex_visualizer_profile(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str = Query(default="NIFTY"),
    expiry_date: date | None = Query(default=None),
) -> dict[str, Any]:
    chain = await _svc().get_enriched_option_chain(
        db,
        underlying,
        expiry_date=expiry_date,
        include_term_structure=False,
    )
    return build_gex_visualizer_payload(chain)


@router.get("/simulate")
async def get_gex_hedging_simulation(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    underlying: str = Query(default="NIFTY"),
    expiry_date: date | None = Query(default=None),
    shift_pct: float = Query(default=0.0, ge=SHIFT_PCT_MIN, le=SHIFT_PCT_MAX),
) -> dict[str, Any]:
    chain = await _svc().get_enriched_option_chain(
        db,
        underlying,
        expiry_date=expiry_date,
        include_term_structure=False,
    )
    return simulate_dealer_hedging(chain, spot_shift_pct=shift_pct)
