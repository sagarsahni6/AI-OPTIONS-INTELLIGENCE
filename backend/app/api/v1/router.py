from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import (
    ai,
    analytics,
    approvals,
    auth,
    backtests,
    compliance,
    dashboard,
    equity_delivery,
    generator,
    gex_tools,
    intel,
    journal,
    market,
    notifications,
    paper,
    portfolio,
    predictor,
    regime_lab,
    reports,
    risk,
    signals,
    strategies,
    system,
    trading,
)

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(auth.router)
api_v1_router.include_router(dashboard.router)
api_v1_router.include_router(market.router)
api_v1_router.include_router(analytics.router)
api_v1_router.include_router(intel.router)
api_v1_router.include_router(ai.router)
api_v1_router.include_router(strategies.router)
api_v1_router.include_router(signals.router)
api_v1_router.include_router(approvals.router)
api_v1_router.include_router(trading.router)
api_v1_router.include_router(risk.router)
api_v1_router.include_router(backtests.router)
api_v1_router.include_router(paper.router)
api_v1_router.include_router(portfolio.router)
api_v1_router.include_router(reports.router)
api_v1_router.include_router(journal.router)
api_v1_router.include_router(notifications.router)
api_v1_router.include_router(compliance.router)
api_v1_router.include_router(system.router)
api_v1_router.include_router(equity_delivery.router)
api_v1_router.include_router(gex_tools.router)
api_v1_router.include_router(regime_lab.router)
api_v1_router.include_router(generator.router)
api_v1_router.include_router(predictor.router)
