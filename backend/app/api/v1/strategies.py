from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole
from app.core.exceptions import NotFoundError
from app.database.session import get_db_session
from app.models.strategy import StrategyCandidate, StrategyTemplate, StrategyVersion
from app.models.user import User
from app.strategies.engine import StrategyEngine
from app.strategies.registry import sync_strategy_catalog

router = APIRouter(prefix="/strategies", tags=["Strategies"])


class GenerateStrategyRequest(BaseModel):
    underlying: str = Field(default="NIFTY", min_length=1, max_length=64)
    timeframe: str = Field(default="5m")


@router.get("")
async def list_strategies(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    await sync_strategy_catalog(db)
    templates = (await db.scalars(select(StrategyTemplate).order_by(StrategyTemplate.strategy_code))).all()
    out: list[dict[str, Any]] = []
    for tpl in templates:
        ver = await db.scalar(
            select(StrategyVersion).where(StrategyVersion.template_id == tpl.id, StrategyVersion.is_active.is_(True))
        )
        out.append(
            {
                "id": str(tpl.id),
                "strategy_code": tpl.strategy_code,
                "name": tpl.name,
                "category": tpl.category,
                "trading_style": tpl.trading_style,
                "is_defined_risk": tpl.is_defined_risk,
                "is_enabled": tpl.is_enabled,
                "description": tpl.description,
                "active_version": ver.version if ver else "1.0.0",
                "eligible_regimes": ver.eligible_regimes if ver else [],
                "max_holding_minutes": ver.max_holding_minutes if ver else 120,
            }
        )
    return out


@router.post("/generate")
async def generate_strategies(
    payload: GenerateStrategyRequest,
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    engine = StrategyEngine(get_broker_adapter())
    return await engine.generate_candidates(db, underlying=payload.underlying, timeframe=payload.timeframe)


@router.get("/candidates")
async def list_candidates(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=25, ge=1, le=100),
) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(select(StrategyCandidate).order_by(desc(StrategyCandidate.quality_score)).limit(limit))
    ).all()
    return [
        {
            "id": str(r.id),
            "strategy_version_id": str(r.strategy_version_id),
            "underlying_name": r.underlying_name,
            "direction": r.direction,
            "quality_score": str(r.quality_score),
            "status": r.status,
            "legs_spec": r.legs_spec,
            "score_breakdown": r.score_breakdown,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]


@router.get("/{strategy_id}")
async def get_strategy_detail(
    strategy_id: str,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    await sync_strategy_catalog(db)
    tpl = await db.scalar(select(StrategyTemplate).where(StrategyTemplate.strategy_code == strategy_id))
    if tpl is None:
        try:
            tpl = await db.scalar(select(StrategyTemplate).where(StrategyTemplate.id == uuid.UUID(strategy_id)))
        except ValueError:
            tpl = None
    if tpl is None:
        raise NotFoundError("Strategy", strategy_id)
    versions = (await db.scalars(select(StrategyVersion).where(StrategyVersion.template_id == tpl.id))).all()
    return {
        "id": str(tpl.id),
        "strategy_code": tpl.strategy_code,
        "name": tpl.name,
        "category": tpl.category,
        "trading_style": tpl.trading_style,
        "is_defined_risk": tpl.is_defined_risk,
        "description": tpl.description,
        "versions": [
            {
                "id": str(v.id),
                "version": v.version,
                "eligible_regimes": v.eligible_regimes,
                "required_indicators": v.required_indicators,
                "entry_rules": v.entry_rules,
                "exit_rules": v.exit_rules,
                "invalidation_rules": v.invalidation_rules,
                "max_holding_minutes": v.max_holding_minutes,
            }
            for v in versions
        ],
    }


@router.post("/{strategy_id}/backtest")
async def trigger_strategy_backtest(
    strategy_id: str,
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    detail = await get_strategy_detail(strategy_id, _user, db)
    return {
        "status": "QUEUED_USE_BACKTESTS_ENDPOINT",
        "strategy_code": detail["strategy_code"],
        "message": "Execute full event-driven run via POST /api/v1/backtests.",
    }
