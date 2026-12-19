from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: str
    app_name: str
    version: str
    environment: str
    trading_mode: str
    live_execution_enabled: bool
    timestamp_utc: datetime
    timestamp_ist: str
    market_session: dict[str, Any] = Field(default_factory=dict)
    recorder: dict[str, Any] = Field(default_factory=dict)


class ReadinessResponse(BaseModel):
    ready: bool
    database: str
    redis: str
    broker_adapter: str
    trading_mode: str
    live_execution_enabled: bool
    timestamp_utc: datetime


class IntegrationStatusItem(BaseModel):
    service_name: str
    status: str
    latency_ms: int | None = None
    last_checked_at: datetime
    last_error: str | None = None
    details: dict[str, Any] = {}


class AuditLogItem(BaseModel):
    id: str
    actor_user_id: str | None
    action: str
    resource_type: str
    resource_id: str | None
    correlation_id: str | None
    ip_address: str | None
    details: dict[str, Any]
    occurred_at: datetime
