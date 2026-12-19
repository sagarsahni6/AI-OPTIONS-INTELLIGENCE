from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utc_now
from app.database.base import Base, JSONBType, MetricNumeric, MoneyNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class RiskProfile(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "risk_profiles"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    capital_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("50000.00"))
    # Selectable risk preset: STANDARD (defaults unchanged) or SMALL_ACCOUNT
    # (2%/trade cap, -4% daily stop, structure-width/credit-floor selectivity).
    profile_tier: Mapped[str] = mapped_column(String(32), nullable=False, default="STANDARD", server_default="STANDARD")
    risk_per_trade_pct: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("0.50"))
    max_risk_per_trade_pct: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("1.00"))
    scalping_risk_pct: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("0.50"))
    intraday_risk_pct: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("0.50"))
    swing_risk_pct: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("0.50"))
    daily_loss_limit_pct: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("2.00"))
    weekly_loss_limit_pct: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("4.00"))
    max_simultaneous_positions: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    consecutive_loss_pause_count: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    max_open_exposure_pct: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("40.00"))
    allow_naked_short: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    allow_averaging_losers: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    max_bid_ask_spread_pct: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("2.50"))
    kill_switch_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    peak_equity_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    peak_drawdown_halved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pending_risk_limits: Mapped[dict[str, Any] | None] = mapped_column(JSONBType, nullable=True)
    pending_limits_effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    live_safety_review_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    live_safety_incident_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    live_safety_incident_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    live_safety_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RiskCheck(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "risk_checks"

    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("trade_proposals.id", ondelete="SET NULL"), nullable=True, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    computed_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    computed_max_loss_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    failed_rules: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    check_results: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class RiskEvent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "risk_events"

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="WARNING")
    message: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class DailyRiskSnapshot(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "daily_risk_snapshots"
    __table_args__ = (UniqueConstraint("user_id", "trading_date", "execution_mode", name="uq_daily_risk_user_date"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    trading_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    execution_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="PAPER")
    realized_pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    unrealized_pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    consecutive_losses: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    daily_lockout_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    weekly_lockout_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class KillSwitchEvent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "kill_switch_events"

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    trigger_source: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    cancelled_orders_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
