from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import analytics, auth, dashboard, market, system

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(auth.router)
api_v1_router.include_router(dashboard.router)
api_v1_router.include_router(market.router)
api_v1_router.include_router(analytics.router)
api_v1_router.include_router(system.router)
