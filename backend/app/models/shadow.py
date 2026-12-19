"""Counterfactual shadow ledger models (Workstream S2).

Every generated strategy candidate — taken, vetoed, WAIT, capital-infeasible —
is persisted with a features snapshot and later settled with simulated managed
exits at bid/ask under the full Indian cost model. The ledger is read-only
analytics: it never blocks trading and feeds calibration / meta-labeling.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, JSONBType, MetricNumeric, MoneyNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class ShadowCandidate(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One generated candidate and its counterfactual settled outcome."""

    __tablename__ = "shadow_candidates"
    __table_args__ = (
        Index("ix_shadow_strategy_status", "strategy_code", "status"),
        Index("ix_shadow_decision_status", "decision", "status"),
        Index("ix_shadow_entry_ts", "entry_ts"),
        Index("ix_shadow_user_entry", "user_id", "entry_ts"),
        Index("ix_shadow_candidate_ref", "candidate_ref"),
    )

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    candidate_ref: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # PAPER / LIVE_GENERATION / BACKTEST
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="PAPER")
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_code: Mapped[str] = mapped_column(String(64), nullable=False)
    market_regime: Mapped[str] = mapped_column(String(32), nullable=False, default="UNKNOWN")
    direction: Mapped[str] = mapped_column(String(16), nullable=False, default="NEUTRAL")
    # TAKEN / VETOED / WAIT / CAPITAL_INFEASIBLE
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    executed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    veto_reasons: Mapped[list[Any]] = mapped_column(JSONBType, nullable=False, default=list)
    entry_rule_failures: Mapped[list[Any]] = mapped_column(JSONBType, nullable=False, default=list)
    quality_score: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    expected_value_inr: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    prob_of_profit_pct: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    max_loss_per_lot_inr: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    max_profit_per_lot_inr: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    reward_to_risk: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    suggested_lots: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    capital_inr: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    risk_pct: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    spot_price: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    features: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    legs: Mapped[list[Any]] = mapped_column(JSONBType, nullable=False, default=list)
    stop_loss_price: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    target_price: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    holding_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="INTRADAY")
    entry_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # OPEN / SETTLED / EXPIRED_NO_DATA
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="OPEN")
    exit_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exit_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    gross_pnl_inr: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    charges_inr: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    slippage_inr: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    net_pnl_inr: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    r_multiple: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    settlement_marks: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    mark_path: Mapped[list[Any]] = mapped_column(JSONBType, nullable=False, default=list)


class ShadowCalibratorState(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Persisted probability-calibrator state with training metadata."""

    __tablename__ = "shadow_calibrator_states"
    __table_args__ = (Index("ix_shadow_calibrator_active", "active", "trained_at"),)

    method: Mapped[str] = mapped_column(String(32), nullable=False)  # logistic / isotonic
    params: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    feature_names: Mapped[list[Any]] = mapped_column(JSONBType, nullable=False, default=list)
    n_train: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    n_holdout: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    brier: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    base_rate_brier: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    brier_skill: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    trained_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
