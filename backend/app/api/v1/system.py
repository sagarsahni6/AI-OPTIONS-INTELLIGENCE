from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import desc, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user, require_roles
from app.core.config import UserRole, get_settings
from app.core.time_utils import format_ist_iso, utc_now
from app.database.redis_client import get_redis
from app.database.session import get_db_session
from app.models.system import AuditLog, IntegrationHealth
from app.models.user import User
from app.schemas.system import (
    AuditLogItem,
    HealthResponse,
    IntegrationStatusItem,
    ReadinessResponse,
)

router = APIRouter(prefix="/system", tags=["System"])


@router.get("/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    settings = get_settings()
    now = utc_now()
    return HealthResponse(
        status="ok",
        app_name=settings.app_name,
        version=settings.app_version,
        environment=settings.environment,
        trading_mode=settings.trading_mode.value,
        live_execution_enabled=settings.live_execution_enabled,
        timestamp_utc=now,
        timestamp_ist=format_ist_iso(now),
    )


@router.get("/readiness", response_model=ReadinessResponse)
async def readiness_check(
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> ReadinessResponse:
    settings = get_settings()
    db_status = "ok"
    try:
        await db.execute(text("SELECT 1"))
    except Exception:
        db_status = "error"

    redis_client = await get_redis()
    redis_status = "ok" if redis_client is not None else "unavailable"
    ready = db_status == "ok" and (redis_status == "ok" or settings.environment in {"development", "test"})

    return ReadinessResponse(
        ready=ready,
        database=db_status,
        redis=redis_status,
        broker_adapter=settings.broker_adapter,
        trading_mode=settings.trading_mode.value,
        live_execution_enabled=settings.live_execution_enabled,
        timestamp_utc=utc_now(),
    )


@router.get("/integrations", response_model=list[IntegrationStatusItem])
async def list_integrations(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[IntegrationStatusItem]:
    rows = (await db.scalars(select(IntegrationHealth).order_by(IntegrationHealth.service_name))).all()
    if not rows:
        settings = get_settings()
        now = utc_now()
        return [
            IntegrationStatusItem(
                service_name="angel_one_smartapi",
                status="CONFIGURED" if settings.angel_api_key else "MOCK_MODE",
                last_checked_at=now,
                details={"adapter": settings.broker_adapter},
            ),
            IntegrationStatusItem(
                service_name="nvidia_nim",
                status="CONFIGURED" if settings.nvidia_api_key else "UNCONFIGURED",
                last_checked_at=now,
                details={"base_url": settings.nvidia_base_url},
            ),
        ]
    return [
        IntegrationStatusItem(
            service_name=r.service_name,
            status=r.status,
            latency_ms=r.latency_ms,
            last_checked_at=r.last_checked_at,
            last_error=r.last_error,
            details=r.details,
        )
        for r in rows
    ]


@router.get("/logs", response_model=list[AuditLogItem])
async def get_system_logs(
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=50, ge=1, le=200),
) -> list[AuditLogItem]:
    rows = (await db.scalars(select(AuditLog).order_by(desc(AuditLog.occurred_at)).limit(limit))).all()
    return [
        AuditLogItem(
            id=str(row.id),
            actor_user_id=str(row.actor_user_id) if row.actor_user_id else None,
            action=row.action,
            resource_type=row.resource_type,
            resource_id=row.resource_id,
            correlation_id=row.correlation_id,
            ip_address=row.ip_address,
            details=row.details,
            occurred_at=row.occurred_at,
        )
        for row in rows
    ]


@router.get("/configuration")
async def get_sanitized_configuration(
    _user: Annotated[User, Depends(get_current_user)],
) -> dict[str, Any]:
    """Return non-secret operational parameters only."""
    settings = get_settings()
    return {
        "app_name": settings.app_name,
        "version": settings.app_version,
        "environment": settings.environment,
        "timezone": settings.timezone,
        "trading_mode": settings.trading_mode.value,
        "live_execution_enabled": settings.live_execution_enabled,
        "broker_adapter": settings.broker_adapter,
        "nvidia_base_url": settings.nvidia_base_url,
        "nvidia_configured": bool(settings.nvidia_api_key),
        "angel_configured": bool(settings.angel_api_key and settings.angel_client_id),
        "initial_capital_inr": str(settings.initial_capital_inr),
        "default_risk_per_trade_pct": str(settings.default_risk_per_trade_pct),
        "max_risk_per_trade_pct": str(settings.max_risk_per_trade_pct),
        "daily_loss_limit_pct": str(settings.daily_loss_limit_pct),
        "weekly_loss_limit_pct": str(settings.weekly_loss_limit_pct),
        "max_simultaneous_positions": settings.max_simultaneous_positions,
        "market_data_stale_ms": settings.market_data_stale_ms,
    }
