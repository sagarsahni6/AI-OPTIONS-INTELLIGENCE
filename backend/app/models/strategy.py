from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, JSONBType, MetricNumeric, MoneyNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class StrategyTemplate(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "strategy_templates"

    strategy_code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)  # BUYING, DEFINED_RISK_SELLING, SCALPING
    trading_style: Mapped[str] = mapped_column(String(32), nullable=False)  # SCALPING, INTRADAY
    is_defined_risk: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)


class StrategyVersion(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "strategy_versions"
    __table_args__ = (UniqueConstraint("template_id", "version", name="uq_strategy_template_version"),)

    template_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("strategy_templates.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    eligible_regimes: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    required_indicators: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    entry_rules: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    exit_rules: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    invalidation_rules: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    backtest_config: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    max_holding_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=120)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    lifecycle_mode: Mapped[str] = mapped_column(String(24), default="SHADOW", nullable=False)
    live_eligible: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    promoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    shadow_metrics: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    scaling_stage: Mapped[str] = mapped_column(String(32), default="PAPER_SHADOW", nullable=False)
    allowed_max_lots: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    stage_baseline_equity_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, default=Decimal("0.00"), nullable=False)
    stage_entered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    demoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    demotion_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class StrategyCandidate(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "strategy_candidates"

    strategy_version_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("strategy_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ai_analysis_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ai_analysis.id", ondelete="SET NULL"), nullable=True
    )
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    direction: Mapped[str] = mapped_column(String(16), nullable=False)
    quality_score: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="GENERATED")
    legs_spec: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    score_breakdown: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class StrategyEvaluation(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "strategy_evaluations"

    candidate_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("strategy_candidates.id", ondelete="CASCADE"), nullable=False, index=True
    )
    validation_status: Mapped[str] = mapped_column(String(32), nullable=False)
    reward_to_risk: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False)
    # Nullable: honest unavailable expectancy (no surface/POP/measured source)
    # persists as NULL instead of a fabricated neutral default.
    expected_value: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    evaluation_notes: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
