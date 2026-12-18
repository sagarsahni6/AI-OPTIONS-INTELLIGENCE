from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, DateTime, Index, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utc_now
from app.database.base import Base, JSONBType, MetricNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class MLShadowPrediction(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Audit ledger for ML meta-model predictions logged in shadow mode & evaluated vs realized outcomes."""

    __tablename__ = "ml_shadow_predictions"
    __table_args__ = (
        Index("ix_ml_shadow_artifact_ts", "artifact_name", "feature_ts"),
        Index("ix_ml_shadow_sym_ts", "underlying_name", "feature_ts"),
    )

    artifact_name: Mapped[str] = mapped_column(String(64), nullable=False)
    model_version: Mapped[str] = mapped_column(String(64), nullable=False)
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    trading_symbol: Mapped[str | None] = mapped_column(String(128), nullable=True)
    direction: Mapped[str] = mapped_column(String(16), nullable=False, default="NEUTRAL")
    feature_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    predicted_prob_pct: Mapped[Decimal] = mapped_column(Numeric(8, 2), nullable=False)
    raw_prob: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False)
    shadow_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    model_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    features_payload: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    outcome_evaluated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    realized_return_pct: Mapped[Decimal | None] = mapped_column(Numeric(10, 4), nullable=True)
    realized_pnl_inr: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    realized_label: Mapped[int | None] = mapped_column(Integer, nullable=True)
    evaluated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
