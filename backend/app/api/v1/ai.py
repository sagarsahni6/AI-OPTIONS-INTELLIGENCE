from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.definitions import ModelProfile
from app.ai.models.router import upsert_model_profile_config
from app.ai.nim.client import NvidiaNIMClient
from app.ai.orchestration.pipeline import MultiAgentOrchestrator
from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.config import UserRole, get_settings
from app.core.exceptions import NotFoundError
from app.database.session import get_db_session
from app.models.ai import AIAgent, AIAgentOutput, AIAnalysis, AICostRecord, AIModelRegistry, AIModelRun
from app.models.user import AIModelConfig, User

router = APIRouter(prefix="/ai", tags=["AI"])


class AnalyzeRequest(BaseModel):
    instrument: str = Field(default="NIFTY", min_length=1, max_length=64)
    timeframe: str = Field(default="5m")
    force: bool = True


class ScanRequest(BaseModel):
    instruments: list[str] = Field(default_factory=lambda: ["NIFTY", "BANKNIFTY", "FINNIFTY"], max_length=10)
    timeframe: str = Field(default="5m")


class ModelConfigUpdateRequest(BaseModel):
    profile_name: ModelProfile
    model_id: str = Field(min_length=2, max_length=255)
    temperature: str = Field(default="0.10")
    max_tokens: int = Field(default=1200, ge=128, le=8192)
    timeout_seconds: int = Field(default=30, ge=5, le=120)


def _orchestrator() -> MultiAgentOrchestrator:
    return MultiAgentOrchestrator(broker=get_broker_adapter())


@router.post("/analyze")
async def analyze_instrument(
    payload: AnalyzeRequest,
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await _orchestrator().analyze_instrument(
        db,
        underlying=payload.instrument,
        timeframe=payload.timeframe,
        force=payload.force,
    )


@router.post("/scan")
async def scan_instruments(
    payload: ScanRequest,
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    orch = _orchestrator()
    results = []
    for inst in payload.instruments:
        res = await orch.analyze_instrument(db, underlying=inst, timeframe=payload.timeframe, force=True)
        results.append(res)
    return {"count": len(results), "results": results}


@router.get("/agents")
async def list_agents(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    orch = _orchestrator()
    await orch.ensure_agent_metadata(db)
    agents = (await db.scalars(select(AIAgent).order_by(AIAgent.agent_key))).all()
    out: list[dict[str, Any]] = []
    for a in agents:
        latest = await db.scalar(
            select(AIAgentOutput).where(AIAgentOutput.agent_key == a.agent_key).order_by(desc(AIAgentOutput.created_at))
        )
        out.append(
            {
                "id": str(a.id),
                "agent_key": a.agent_key,
                "name": a.name,
                "role_description": a.role_description,
                "model_profile": a.model_profile,
                "is_enabled": a.is_enabled,
                "latest_status": latest.status if latest else "IDLE",
                "latest_model_id": latest.model_id if latest else None,
                "latest_latency_ms": latest.latency_ms if latest else None,
                "latest_validation": latest.validation_status if latest else None,
                "latest_output": latest.output_payload if latest else None,
                "latest_run_at": latest.created_at.isoformat() if latest else None,
            }
        )
    return out


@router.get("/agents/{agent_id}")
async def get_agent_detail(
    agent_id: str,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    orch = _orchestrator()
    await orch.ensure_agent_metadata(db)
    agent = await db.scalar(select(AIAgent).where(AIAgent.agent_key == agent_id))
    if agent is None:
        try:
            agent = await db.scalar(select(AIAgent).where(AIAgent.id == uuid.UUID(agent_id)))
        except ValueError:
            agent = None
    if agent is None:
        raise NotFoundError("AI Agent", agent_id)

    recent = (
        await db.scalars(
            select(AIAgentOutput)
            .where(AIAgentOutput.agent_key == agent.agent_key)
            .order_by(desc(AIAgentOutput.created_at))
            .limit(10)
        )
    ).all()
    return {
        "id": str(agent.id),
        "agent_key": agent.agent_key,
        "name": agent.name,
        "role_description": agent.role_description,
        "model_profile": agent.model_profile,
        "recent_outputs": [
            {
                "run_id": str(r.run_id),
                "model_id": r.model_id,
                "latency_ms": r.latency_ms,
                "validation_status": r.validation_status,
                "output_payload": r.output_payload,
                "created_at": r.created_at.isoformat(),
            }
            for r in recent
        ],
    }


@router.get("/runs")
async def list_ai_runs(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=25, ge=1, le=100),
) -> list[dict[str, Any]]:
    runs = (await db.scalars(select(AIModelRun).order_by(desc(AIModelRun.started_at)).limit(limit))).all()
    return [
        {
            "id": str(r.id),
            "correlation_id": r.correlation_id,
            "underlying_name": r.underlying_name,
            "trigger_reason": r.trigger_reason,
            "status": r.status,
            "started_at": r.started_at.isoformat(),
            "completed_at": r.completed_at.isoformat() if r.completed_at else None,
        }
        for r in runs
    ]


@router.get("/runs/{run_id}")
async def get_ai_run_detail(
    run_id: uuid.UUID,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    run = await db.scalar(select(AIModelRun).where(AIModelRun.id == run_id))
    if run is None:
        raise NotFoundError("AI Run", str(run_id))
    analysis = await db.scalar(select(AIAnalysis).where(AIAnalysis.run_id == run.id))
    outputs = (await db.scalars(select(AIAgentOutput).where(AIAgentOutput.run_id == run.id))).all()
    costs = (await db.scalars(select(AICostRecord).where(AICostRecord.run_id == run.id))).all()
    return {
        "id": str(run.id),
        "underlying_name": run.underlying_name,
        "trigger_reason": run.trigger_reason,
        "status": run.status,
        "analysis": analysis.structured_payload if analysis else None,
        "agent_outputs": [
            {
                "agent_key": o.agent_key,
                "model_id": o.model_id,
                "latency_ms": o.latency_ms,
                "validation_status": o.validation_status,
                "output_payload": o.output_payload,
            }
            for o in outputs
        ],
        "total_tokens": sum(c.total_tokens for c in costs),
        "estimated_cost_usd": str(sum(c.estimated_cost_usd for c in costs)),
    }


@router.get("/models")
async def list_models_and_profiles(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    configs = (await db.scalars(select(AIModelConfig))).all()
    registry = (await db.scalars(select(AIModelRegistry))).all()
    return {
        "profiles": [
            {
                "profile_name": c.profile_name,
                "provider": c.provider,
                "model_id": c.model_id,
                "temperature": c.temperature,
                "max_tokens": c.max_tokens,
                "is_active": c.is_active,
            }
            for c in configs
        ],
        "discovered_models": [
            {
                "model_id": r.model_id,
                "provider": r.provider,
                "is_available": r.is_available,
                "last_verified_at": r.last_verified_at.isoformat() if r.last_verified_at else None,
            }
            for r in registry
        ],
    }


@router.put("/models/config")
async def update_model_profile(
    payload: ModelConfigUpdateRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    cfg = await upsert_model_profile_config(
        db,
        profile=payload.profile_name,
        model_id=payload.model_id,
        temperature=payload.temperature,
        max_tokens=payload.max_tokens,
        timeout_seconds=payload.timeout_seconds,
    )
    await record_audit_log(
        db,
        action="AI_MODEL_PROFILE_UPDATED",
        resource_type="ai_model_config",
        actor_user_id=current_user.id,
        resource_id=str(cfg.id),
        details={"profile_name": cfg.profile_name, "model_id": cfg.model_id},
    )
    await db.commit()
    return {
        "profile_name": cfg.profile_name,
        "model_id": cfg.model_id,
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
    }


@router.post("/models/sync")
async def sync_models_from_nim(
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    items = await _orchestrator().sync_nim_models(db)
    return {"synced_count": len(items), "models": items}


@router.get("/health")
async def get_ai_health(
    _user: Annotated[User, Depends(get_current_user)],
) -> dict[str, Any]:
    settings = get_settings()
    client = NvidiaNIMClient(settings)
    return {
        "provider": "nvidia_nim",
        "base_url": settings.nvidia_base_url,
        "api_key_configured": client.is_configured(),
        "circuit_breaker_open": client.circuit_breaker.is_open(),
        "status": "CONFIGURED" if client.is_configured() else "UNCONFIGURED_SAFE_WAIT",
    }
