"""Persistence for the Tomorrow Market Predictor.

Forecasts are market-wide (not per-user), following the Regime Lab
precedent: one immutable row per (underlying, target session, kind).
The service layer never updates a forecast row after insert; scoring
lives in a separate table so settlement cannot rewrite history.
Nothing here places, sizes or gates orders.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import (
    Base,
    JSONBType,
    MetricNumeric,
    PriceNumeric,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)


class PredictorForecast(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One immutable next-session probability forecast (evening|morning)."""

    __tablename__ = "predictor_forecasts"
    __table_args__ = (
        UniqueConstraint(
            "underlying_name",
            "target_date",
            "kind",
            name="uq_predictor_forecast_target_kind",
        ),
        Index("ix_predictor_forecast_target", "target_date", "generated_at"),
    )

    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False, default="NIFTY")
    # evening (post-close, ~16:00 IST) | morning (pre-open update, ~08:45 IST)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    target_date: Mapped[date] = mapped_column(Date, nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reference_close: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    # {"up": p, "flat": p, "down": p} — 0..1 floats summing to 1.
    direction: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    gap: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    # {"low": x, "high": y, "confidence": c}
    range_band: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    # Regime Lab taxonomy: TREND_UP | TREND_DOWN | RANGE | HIGH_VOL | EVENT
    regime: Mapped[str] = mapped_column(String(32), nullable=False)
    regime_probabilities: Mapped[dict[str, Any] | None] = mapped_column(JSONBType, nullable=True)
    drivers: Mapped[list[Any]] = mapped_column(JSONBType, nullable=False, default=list)
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    # nim | deterministic
    explanation_source: Mapped[str] = mapped_column(String(16), nullable=False, default="deterministic")
    model_version: Mapped[str] = mapped_column(String(64), nullable=False)
    calibrated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # [{name, value, status: ok|unavailable|stale, as_of}] — as-of snapshot.
    feature_snapshot: Mapped[list[Any]] = mapped_column(JSONBType, nullable=False, default=list)


class PredictorScore(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Settlement outcome for one forecast.

    Separate from the forecast row so scoring never mutates the forecast.
    ``status=UNSCORED`` rows record *why* settlement could not happen yet
    (e.g. outcome OHLC unavailable) instead of guessing an outcome; the
    row flips to ``SCORED`` once real outcome data exists.
    """

    __tablename__ = "predictor_scores"
    __table_args__ = (
        UniqueConstraint("forecast_id", name="uq_predictor_score_forecast"),
        Index("ix_predictor_score_status", "status"),
    )

    forecast_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("predictor_forecasts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # SCORED | UNSCORED
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="UNSCORED")
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    brier_direction: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    range_hit: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    gap_correct: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    brier_gap: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    # {open, high, low, close, change_pct, gap_pct}
    actual: Mapped[dict[str, Any] | None] = mapped_column(JSONBType, nullable=True)
