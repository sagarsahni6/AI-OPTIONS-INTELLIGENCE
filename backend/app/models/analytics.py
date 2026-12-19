from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utc_now
from app.database.base import Base, MetricNumeric, PriceNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class IndicatorSnapshot(Base):
    __tablename__ = "indicator_snapshots"
    __table_args__ = (Index("ix_indicator_inst_tf_ts", "instrument_id", "timeframe", "snapshot_ts"),)

    snapshot_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    ema_9: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    ema_20: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    ema_50: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    vwap: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    rsi_14: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    macd: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    macd_signal: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    atr_14: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    bb_upper: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    bb_middle: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    bb_lower: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    extra_indicators: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class GreeksSnapshot(Base):
    __tablename__ = "greeks_snapshots"
    __table_args__ = (
        UniqueConstraint("instrument_id", "snapshot_ts", name="uq_greeks_inst_ts"),
        Index("ix_greeks_inst_ts", "instrument_id", "snapshot_ts"),
    )

    snapshot_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    spot_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    implied_volatility: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    delta: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    gamma: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    theta: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    vega: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    rho: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    time_to_expiry_years: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False)
    pricing_model: Mapped[str] = mapped_column(String(32), default="BSM_EUROPEAN", nullable=False)
    # VALID only when the IV was solved from a two-sided market mid;
    # anything else means the Greeks columns are NULL (audit H2).
    iv_status: Mapped[str] = mapped_column(String(32), default="UNKNOWN", nullable=False)


class VolatilitySnapshot(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "volatility_snapshots"
    __table_args__ = (Index("ix_vol_inst_ts", "instrument_id", "snapshot_ts"),)

    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    snapshot_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    atm_iv: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    iv_percentile: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    iv_rank: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    near_expiry_iv: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    next_expiry_iv: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    term_structure_slope: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    iv_skew_25d: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    call_25d_iv: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    put_25d_iv: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    hv_20: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    expected_move_points: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    expected_move_pct: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class RegimeSnapshot(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "regime_snapshots"
    __table_args__ = (Index("ix_regime_inst_ts", "instrument_id", "snapshot_ts"),)

    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    snapshot_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    regime: Mapped[str] = mapped_column(String(32), nullable=False)
    bias: Mapped[str] = mapped_column(String(16), nullable=False)
    trend_strength: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False)
    volatility_regime: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class LiquiditySnapshot(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "liquidity_snapshots"
    __table_args__ = (Index("ix_liquidity_inst_ts", "instrument_id", "snapshot_ts"),)

    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    snapshot_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    spread_points: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    spread_pct: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    liquidity_score: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False)
    is_liquid: Mapped[bool] = mapped_column(nullable=False, default=True)
    metrics_payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
