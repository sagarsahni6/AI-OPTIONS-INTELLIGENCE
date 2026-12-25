from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import desc, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_roles, verify_password_confirmation
from app.brokers.angel_one.rate_limiter import get_exchange_ops_snapshot
from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db, reset_broker_adapter
from app.compliance.service import evaluate_live_compliance_gate
from app.core.config import TradingMode, UserRole, apply_runtime_overrides, get_settings
from app.core.exceptions import SafetyViolationError
from app.core.market_session import get_nse_market_status, parse_custom_holidays, reload_holiday_calendar
from app.core.time_utils import format_ist_iso, utc_now
from app.database.redis_client import get_redis
from app.database.session import get_db_session
from app.models.system import AuditLog, IntegrationHealth
from app.models.user import SystemSetting, User
from app.schemas.system import (
    AuditLogItem,
    HealthResponse,
    IntegrationStatusItem,
    ReadinessResponse,
)
from app.websocket.hub import ws_hub

router = APIRouter(prefix="/system", tags=["System"])

_optional_bearer = HTTPBearer(auto_error=False)


async def _optional_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_optional_bearer)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> User | None:
    """Resolve the caller when a valid token is present; never raise.

    Used by health/readiness so unauthenticated probes get a minimal
    response while authenticated operators keep the full detail payload.
    """
    if credentials is None and "access_token" not in request.cookies:
        return None
    try:
        return await get_current_user(request, credentials, db)
    except Exception:
        return None


class ModeSwitchRequest(BaseModel):
    trading_mode: TradingMode
    broker_adapter: Literal["mock", "angel_one", "zerodha_kite"]
    live_execution_enabled: bool = False
    confirmed: bool = False
    reason: str = Field(default="Operator mode switch", min_length=3, max_length=200)


class AdvancedIntegrationsSettingsRequest(BaseModel):
    telegram_enabled: bool | None = None
    telegram_bot_token: str | None = Field(default=None, max_length=256)
    telegram_chat_id: str | None = Field(default=None, max_length=64)
    telegram_webhook_secret: str | None = Field(default=None, max_length=128)
    smart_limit_chase_enabled: bool | None = None
    adaptive_learning_enabled: bool | None = None


class MarketSessionControlsRequest(BaseModel):
    after_hours_testing_override: bool | None = None
    custom_holidays: list[str] | None = Field(default=None, max_length=120)


@router.get("/healthz")
async def liveness_check() -> dict[str, str]:
    """Minimal public liveness probe (no mode/recorder reconnaissance detail)."""
    return {"status": "ok"}


@router.get("/health")
async def health_check(
    db: Annotated[AsyncSession, Depends(get_db_session)],
    current_user: Annotated[User | None, Depends(_optional_current_user)],
) -> JSONResponse:
    # Unauthenticated callers (load balancers, uptime checks, attackers doing
    # recon) learn nothing beyond liveness; the detailed payload - trading
    # mode, live flag, recorder state - requires a valid session.
    if current_user is None:
        return JSONResponse(content={"status": "ok"})
    settings = get_settings()
    now = utc_now()
    recorder_health: dict[str, Any] = {}
    try:
        from app.market_data.recorder import get_recorder_health

        recorder_health = await get_recorder_health(db, now_utc=now)
    except Exception:
        recorder_health = {"stalled": None, "error": "recorder health unavailable"}
    detailed = HealthResponse(
        status="ok",
        app_name=settings.app_name,
        version=settings.app_version,
        environment=settings.environment,
        trading_mode=settings.trading_mode.value,
        live_execution_enabled=settings.live_execution_enabled,
        timestamp_utc=now,
        timestamp_ist=format_ist_iso(now),
        market_session=get_nse_market_status(now).to_dict(),
        recorder=recorder_health,
    )
    return JSONResponse(content=detailed.model_dump(mode="json"))


@router.get("/market-status")
async def get_system_market_status(
    _user: Annotated[User, Depends(get_current_user)],
) -> dict[str, Any]:
    s = get_settings()
    return {
        **get_nse_market_status().to_dict(),
        "trading_mode": s.trading_mode.value,
        "live_execution_enabled": bool(s.live_execution_enabled),
        "broker_adapter": s.broker_adapter,
    }


@router.put("/market-controls")
async def update_system_market_controls(
    payload: MarketSessionControlsRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    s = get_settings()
    updates: dict[str, Any] = {}
    if payload.after_hours_testing_override is not None:
        if payload.after_hours_testing_override and s.live_execution_enabled:
            raise SafetyViolationError(
                "After-hours testing override cannot be enabled while live execution is active.",
                code="AFTER_HOURS_LIVE_FORBIDDEN",
            )
        updates["after_hours_testing_override"] = bool(payload.after_hours_testing_override)
    if payload.custom_holidays is not None:
        normalized_holidays = parse_custom_holidays(payload.custom_holidays)
        updates["nse_custom_holidays"] = ",".join(normalized_holidays)

    if updates:
        apply_runtime_overrides(**updates)

    refreshed = get_settings()
    persisted = {
        "after_hours_testing_override": bool(refreshed.after_hours_testing_override),
        "custom_holidays": parse_custom_holidays(refreshed.nse_custom_holidays),
    }
    row = await db.scalar(select(SystemSetting).where(SystemSetting.setting_key == "market_session_controls"))
    if row is None:
        db.add(
            SystemSetting(
                setting_key="market_session_controls",
                setting_value=persisted,
                description="NSE market-hours gating override and custom holiday calendar",
                updated_by=current_user.id,
                last_changed_at=utc_now(),
            )
        )
    else:
        row.setting_value = {**(row.setting_value or {}), **persisted}
        row.updated_by = current_user.id
        row.last_changed_at = utc_now()

    await record_audit_log(
        db,
        action="MARKET_CONTROLS_UPDATED",
        resource_type="system_setting",
        actor_user_id=current_user.id,
        details=persisted,
    )
    await db.commit()
    mkt_dict = get_nse_market_status().to_dict()
    await ws_hub.broadcast("system:health", "MARKET_SESSION_CHANGED", mkt_dict)
    return {"status": "updated", **mkt_dict}


@router.get("/readiness")
async def readiness_check(
    db: Annotated[AsyncSession, Depends(get_db_session)],
    current_user: Annotated[User | None, Depends(_optional_current_user)],
) -> JSONResponse:
    settings = get_settings()
    db_status = "ok"
    try:
        await db.execute(text("SELECT 1"))
    except Exception:
        db_status = "error"

    redis_client = await get_redis()
    redis_status = "ok" if redis_client is not None else "unavailable"
    ready = db_status == "ok" and (redis_status == "ok" or settings.environment in {"development", "test"})

    if current_user is None:
        return JSONResponse(content={"ready": ready})
    detailed = ReadinessResponse(
        ready=ready,
        database=db_status,
        redis=redis_status,
        broker_adapter=settings.broker_adapter,
        trading_mode=settings.trading_mode.value,
        live_execution_enabled=settings.live_execution_enabled,
        timestamp_utc=utc_now(),
    )
    return JSONResponse(content=detailed.model_dump(mode="json"))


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


@router.post("/mode")
async def switch_runtime_mode(
    payload: ModeSwitchRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Safely switch runtime trading mode & broker adapter with explicit compliance verification."""
    if not payload.confirmed:
        raise SafetyViolationError(
            "Changing trading mode or broker adapter requires confirmed=true",
            code="CONFIRMATION_REQUIRED",
        )

    if payload.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED or payload.live_execution_enabled:
        await verify_password_confirmation(request, current_user)
        from app.risk.kill_switch import get_or_create_risk_profile

        risk_prof = await get_or_create_risk_profile(db, current_user.id)
        if risk_prof.live_safety_review_required:
            raise SafetyViolationError(
                "Live execution cannot be enabled until manual safety review is completed on /risk "
                f"({risk_prof.live_safety_incident_reason or 'SAFETY_INCIDENT'}).",
                code="SAFETY_INCIDENT_REVIEW_REQUIRED",
            )
        if current_user.role != UserRole.ADMIN.value:
            raise SafetyViolationError(
                "Only ADMIN role may enable LIVE_APPROVAL_REQUIRED execution",
                code="ADMIN_REQUIRED_FOR_LIVE",
            )
        if payload.broker_adapter not in {"angel_one", "zerodha_kite"}:
            raise SafetyViolationError(
                "LIVE_APPROVAL_REQUIRED mode requires broker_adapter='angel_one' or 'zerodha_kite'",
                code="MOCK_FORBIDDEN_IN_LIVE",
            )
        if payload.broker_adapter == "angel_one":
            await prime_broker_credentials_from_db(db, user_id=current_user.id)
        candidate_cfg = get_settings().model_copy(
            update={
                "trading_mode": payload.trading_mode,
                "broker_adapter": payload.broker_adapter,
                "live_execution_enabled": payload.live_execution_enabled,
            }
        )
        permitted, blockers, _ = await evaluate_live_compliance_gate(db, current_user.id, candidate_cfg)
        if not permitted:
            raise SafetyViolationError(
                f"Cannot enable LIVE mode; compliance gate blocked: {'; '.join(blockers)}",
                code="COMPLIANCE_GATE_BLOCKED",
                details={"blockers": blockers},
            )
        if payload.broker_adapter == "angel_one" and not (
            candidate_cfg.angel_api_key and candidate_cfg.angel_client_id
        ):
            raise SafetyViolationError(
                "Angel One API key & Client ID must be configured in Vault or .env before enabling LIVE mode",
                code="LIVE_BROKER_MISSING",
            )
        if payload.broker_adapter == "zerodha_kite" and not (
            candidate_cfg.zerodha_api_key and candidate_cfg.zerodha_access_token
        ):
            raise SafetyViolationError(
                "Zerodha Kite API key & Access Token must be configured before enabling LIVE mode",
                code="LIVE_BROKER_MISSING",
            )
    elif payload.broker_adapter == "angel_one":
        await prime_broker_credentials_from_db(db, user_id=current_user.id)

    apply_runtime_overrides(
        trading_mode=payload.trading_mode,
        broker_adapter=payload.broker_adapter,
        live_execution_enabled=payload.live_execution_enabled,
    )
    reset_broker_adapter()

    setting_val = {
        "trading_mode": payload.trading_mode.value,
        "broker_adapter": payload.broker_adapter,
        "live_execution_enabled": payload.live_execution_enabled,
    }
    existing = await db.scalar(select(SystemSetting).where(SystemSetting.setting_key == "runtime_execution_mode"))
    if existing is None:
        db.add(
            SystemSetting(
                setting_key="runtime_execution_mode",
                setting_value=setting_val,
                description="Active execution mode and broker adapter configuration",
                updated_by=current_user.id,
                last_changed_at=utc_now(),
            )
        )
    else:
        existing.setting_value = setting_val
        existing.updated_by = current_user.id
        existing.last_changed_at = utc_now()

    await record_audit_log(
        db,
        action="SYSTEM_MODE_SWITCHED",
        resource_type="system_setting",
        actor_user_id=current_user.id,
        details={**setting_val, "reason": payload.reason},
    )
    await db.commit()
    await ws_hub.broadcast("system:health", "MODE_CHANGED", setting_val)
    return {"status": "updated", **setting_val}


@router.get("/integrations/settings")
async def get_advanced_integration_settings(
    _user: Annotated[User, Depends(get_current_user)],
) -> dict[str, Any]:
    s = get_settings()
    warning = None
    if s.telegram_enabled and not ((s.telegram_bot_token or "").strip() and (s.telegram_chat_id or "").strip()):
        warning = "Telegram is enabled but bot token/chat id are missing — alerts will not be delivered."
    return {
        "telegram_enabled": bool(s.telegram_enabled),
        "telegram_bot_token_configured": bool((s.telegram_bot_token or "").strip()),
        "telegram_chat_id": s.telegram_chat_id or "",
        "telegram_webhook_secret_configured": bool((s.telegram_webhook_secret or "").strip()),
        "telegram_warning": warning,
        "smart_limit_chase_enabled": bool(s.smart_limit_chase_enabled),
        "adaptive_learning_enabled": bool(s.adaptive_learning_enabled),
    }


@router.put("/integrations/settings")
async def update_advanced_integration_settings(
    payload: AdvancedIntegrationsSettingsRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    s = get_settings()
    updates: dict[str, Any] = {}
    if payload.telegram_enabled is not None:
        updates["telegram_enabled"] = payload.telegram_enabled
    if payload.telegram_bot_token is not None and payload.telegram_bot_token.strip():
        updates["telegram_bot_token"] = payload.telegram_bot_token.strip()
    if payload.telegram_chat_id is not None:
        updates["telegram_chat_id"] = payload.telegram_chat_id.strip()
    if payload.telegram_webhook_secret is not None and payload.telegram_webhook_secret.strip():
        updates["telegram_webhook_secret"] = payload.telegram_webhook_secret.strip()
    if payload.smart_limit_chase_enabled is not None:
        updates["smart_limit_chase_enabled"] = payload.smart_limit_chase_enabled
    if payload.adaptive_learning_enabled is not None:
        updates["adaptive_learning_enabled"] = payload.adaptive_learning_enabled

    if updates:
        apply_runtime_overrides(**updates)

    persisted = {
        "telegram_enabled": updates.get("telegram_enabled", s.telegram_enabled),
        "telegram_chat_id": updates.get("telegram_chat_id", s.telegram_chat_id),
        "smart_limit_chase_enabled": updates.get("smart_limit_chase_enabled", s.smart_limit_chase_enabled),
        "adaptive_learning_enabled": updates.get("adaptive_learning_enabled", s.adaptive_learning_enabled),
    }
    row = await db.scalar(select(SystemSetting).where(SystemSetting.setting_key == "advanced_integrations"))
    if row is None:
        db.add(
            SystemSetting(
                setting_key="advanced_integrations",
                setting_value=persisted,
                description="Non-secret Telegram toggle, Smart Limit Chaser, and Adaptive Learning preferences",
                updated_by=current_user.id,
                last_changed_at=utc_now(),
            )
        )
    else:
        row.setting_value = {**(row.setting_value or {}), **persisted}
        row.updated_by = current_user.id
        row.last_changed_at = utc_now()

    # Persist telegram secrets encrypted so UI-entered values survive restarts.
    secrets_persisted = False
    if "telegram_bot_token" in updates or "telegram_webhook_secret" in updates:
        from app.notifications.secrets_store import persist_telegram_secrets

        secrets_persisted = await persist_telegram_secrets(db, updated_by=current_user.id)

    await record_audit_log(
        db,
        action="ADVANCED_INTEGRATIONS_UPDATED",
        resource_type="system_setting",
        actor_user_id=current_user.id,
        details={**persisted, "telegram_secrets_persisted": secrets_persisted},
    )
    await db.commit()
    return await get_advanced_integration_settings(current_user)


@router.get("/broker/session")
async def get_broker_session_status(
    current_user: Annotated[User, Depends(get_current_user)],
) -> dict[str, Any]:
    s = get_settings()
    broker = get_broker_adapter()
    return {
        "broker_adapter": getattr(broker, "adapter_name", s.broker_adapter),
        "session": broker.get_session_state(),
        "ops_limit_per_second": s.angel_ops_limit_per_second,
        "ops_alert_threshold_pct": s.angel_ops_alert_threshold_pct,
        "exchange_ops": get_exchange_ops_snapshot(),
    }


@router.post("/broker/session/logout")
async def logout_broker_session(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    broker = get_broker_adapter()
    logged_out = await broker.logout()
    await record_audit_log(
        db,
        action="BROKER_SESSION_LOGOUT",
        resource_type="broker_session",
        actor_user_id=current_user.id,
        details={"broker_adapter": getattr(broker, "adapter_name", "unknown"), "logged_out": logged_out},
    )
    await db.commit()
    return {"status": "logged_out" if logged_out else "error", "session": broker.get_session_state()}


@router.post("/market/scrip-master/sync")
async def sync_market_scrip_master(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    from app.market_data.ingestion.service import MarketDataService

    reload_holiday_calendar()
    broker = get_broker_adapter()
    if get_settings().broker_adapter == "angel_one":
        await prime_broker_credentials_from_db(db)
    svc = MarketDataService(broker)
    synced = await svc.sync_instruments(db)
    summary = dict(svc.last_sync_summary)
    await record_audit_log(
        db,
        action="SCRIP_MASTER_SYNCED",
        resource_type="instrument_master",
        actor_user_id=current_user.id,
        details=summary,
    )
    await db.commit()
    return {"status": "synced", "synced_count": synced, **summary}
