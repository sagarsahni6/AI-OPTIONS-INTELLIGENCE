"""Live-chart persistence: per-user prefs/drawings and next-candle predictions.

Next-candle rows are immutable once created (unique per
symbol/timeframe/target candle); scoring fields are filled exactly once
when the target candle closes and never rewritten afterwards.  Nothing in
this module feeds execution, EV, risk, or sizing.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utc_now
from app.database.base import Base, MetricNumeric, PriceNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class ChartPrefs(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "chart_prefs"
    __table_args__ = (UniqueConstraint("user_id", name="uq_chart_prefs_user"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    prefs: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class ChartDrawing(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "chart_drawings"
    __table_args__ = (Index("ix_chart_drawings_user_symbol_tf", "user_id", "symbol", "timeframe"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)  # trendline|hline|fibonacci|rectangle
    points: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    style: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class NextCandlePrediction(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Immutable next-candle forecast + one-shot score.

    ``status`` is PENDING until the target candle closes, then SCORED.
    Refusals (stale/insufficient data) are recorded with status=REFUSED and
    a reason so the absence of a prediction is auditable, never silent.
    """

    __tablename__ = "next_candle_predictions"
    __table_args__ = (
        UniqueConstraint("symbol", "timeframe", "target_candle_start", name="uq_next_candle_target"),
        Index("ix_next_candle_symbol_tf_target", "symbol", "timeframe", "target_candle_start"),
        Index("ix_next_candle_status_target", "status", "target_candle_start"),
    )

    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    target_candle_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    as_of_candle_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    refusal_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    model_version: Mapped[str] = mapped_column(String(64), nullable=False, default="v1-rules")
    calibrated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    p_up: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_flat: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_down: Mapped[float | None] = mapped_column(Float, nullable=True)
    range_lo: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    range_hi: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    close_lo: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    close_hi: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    expected_range_pts: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    atr_pts: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    reference_close: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    drivers: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    features: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    provenance: Mapped[str] = mapped_column(String(32), nullable=False, default="LIVE")
    # Scoring (written once at target close).
    outcome_class: Mapped[str | None] = mapped_column(String(8), nullable=True)  # up|flat|down
    outcome_open: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    outcome_high: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    outcome_low: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    outcome_close: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    brier: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    base_rate_brier: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    interval_covered: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    close_covered: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    scored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class NextCandleCalibrationState(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Walk-forward ML/calibration state per symbol+timeframe (Phase 4).

    ``active`` only when the model beat base rates out-of-sample; otherwise
    the v1 rule model stays in charge and this row explains why.
    """

    __tablename__ = "next_candle_calibration_states"
    __table_args__ = (Index("ix_next_candle_calib_symbol_tf", "symbol", "timeframe", "trained_at"),)

    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    model_version: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)  # TRAINED|INSUFFICIENT_HISTORY|NO_SKILL
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    n_samples: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    metrics: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    params: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    trained_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
