from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import (
    ai,
    analytics,
    auth,
    backtests,
    dashboard,
    journal,
    market,
    notifications,
    paper,
    risk,
    signals,
    strategies,
    system,
)

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(auth.router)
api_v1_router.include_router(dashboard.router)
api_v1_router.include_router(market.router)
api_v1_router.include_router(analytics.router)
api_v1_router.include_router(ai.router)
api_v1_router.include_router(strategies.router)
api_v1_router.include_router(signals.router)
api_v1_router.include_router(risk.router)
api_v1_router.include_router(backtests.router)
api_v1_router.include_router(paper.router)
api_v1_router.include_router(journal.router)
api_v1_router.include_router(notifications.router)
api_v1_router.include_router(system.router)
