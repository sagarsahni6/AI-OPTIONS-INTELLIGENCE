from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utc_now
from app.database.base import Base, MoneyNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class AIAgent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "ai_agents"

    agent_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    role_description: Mapped[str] = mapped_column(Text, nullable=False)
    model_profile: Mapped[str] = mapped_column(String(64), nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class AIModelRegistry(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "ai_model_registry"
    __table_args__ = (UniqueConstraint("provider", "model_id", name="uq_ai_model_provider_id"),)

    provider: Mapped[str] = mapped_column(String(64), nullable=False, default="nvidia_nim")
    model_id: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    capabilities: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    is_available: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AIPromptVersion(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "ai_prompt_versions"
    __table_args__ = (UniqueConstraint("agent_key", "version", name="uq_prompt_agent_version"),)

    agent_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    output_schema_version: Mapped[str] = mapped_column(String(32), nullable=False, default="v1")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class AIModelRun(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "ai_model_runs"
    __table_args__ = (Index("ix_ai_runs_corr_status", "correlation_id", "status"),)

    correlation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    trigger_reason: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="RUNNING")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class AIAnalysis(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "ai_analysis"

    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_model_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    instrument: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    market_regime: Mapped[str] = mapped_column(String(32), nullable=False)
    bias: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[int] = mapped_column(Integer, nullable=False)
    data_quality: Mapped[str] = mapped_column(String(32), nullable=False)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)
    structured_payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    input_data_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AIAgentOutput(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "ai_agent_outputs"

    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_model_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    agent_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    model_id: Mapped[str] = mapped_column(String(255), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    validation_status: Mapped[str] = mapped_column(String(32), nullable=False)
    output_payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)


class AICostRecord(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "ai_cost_records"

    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_model_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    agent_key: Mapped[str] = mapped_column(String(64), nullable=False)
    model_id: Mapped[str] = mapped_column(String(255), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    estimated_cost_usd: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.0000"))
