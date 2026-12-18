from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utc_now
from app.database.base import Base, MetricNumeric, PriceNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class Instrument(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "instruments"
    __table_args__ = (
        UniqueConstraint("exchange", "token", name="uq_instruments_exchange_token"),
        Index("ix_instruments_name_type_expiry", "underlying_name", "instrument_type", "expiry_date"),
    )

    exchange: Mapped[str] = mapped_column(String(16), nullable=False)  # NSE, NFO
    token: Mapped[str] = mapped_column(String(64), nullable=False)
    trading_symbol: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    instrument_type: Mapped[str] = mapped_column(String(32), nullable=False)  # INDEX, EQ, OPTIDX, OPTSTK, FUTIDX
    option_type: Mapped[str | None] = mapped_column(String(8), nullable=True)  # CE, PE, None
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    strike_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    tick_size: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False, default=Decimal("0.05"))
    freeze_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_eligible_fno: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    raw_spec: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class InstrumentExpiry(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "instrument_expiries"
    __table_args__ = (UniqueConstraint("underlying_name", "expiry_date", "instrument_type", name="uq_expiry_key"),)

    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    instrument_type: Mapped[str] = mapped_column(String(32), nullable=False)
    expiry_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    is_weekly: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_monthly: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class MarketTick(Base):
    """High-volume tick stream hypertable partitioned by tick_ts."""

    __tablename__ = "market_ticks"
    __table_args__ = (Index("ix_market_ticks_inst_ts", "instrument_id", "tick_ts"),)

    tick_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    ltp: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    bid_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    ask_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    bid_qty: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ask_qty: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    open_interest: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    provenance: Mapped[str] = mapped_column(String(16), nullable=False, default="LIVE")
    sequence_no: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class MarketCandle(Base):
    """OHLCV time-series hypertable partitioned by candle_ts."""

    __tablename__ = "market_candles"
    __table_args__ = (
        UniqueConstraint("instrument_id", "timeframe", "candle_ts", name="uq_market_candles_bar"),
        Index("ix_market_candles_lookup", "instrument_id", "timeframe", "candle_ts"),
    )

    candle_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)  # 1m, 3m, 5m, 15m, 30m, 60m, 1D
    open_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    high_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    low_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    close_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    volume: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    open_interest: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    adjustment_factor_applied: Mapped[Decimal] = mapped_column(
        MetricNumeric, nullable=False, default=Decimal("1.000000")
    )
    provenance: Mapped[str] = mapped_column(String(16), nullable=False, default="LIVE")


class MarketQuote(Base):
    """Latest quote snapshots hypertable."""

    __tablename__ = "market_quotes"
    __table_args__ = (Index("ix_market_quotes_inst_ts", "instrument_id", "quote_ts"),)

    quote_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    ltp: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    open_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    high_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    low_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    prev_close: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    bid_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    ask_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    bid_qty: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ask_qty: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    volume: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    open_interest: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    depth_payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    provenance: Mapped[str] = mapped_column(String(16), nullable=False, default="LIVE")


class OptionChainSnapshot(Base):
    """Option chain snapshot hypertable partitioned by snapshot_ts."""

    __tablename__ = "option_chain_snapshots"
    __table_args__ = (Index("ix_opt_chain_underlying_exp_ts", "underlying_name", "expiry_date", "snapshot_ts"),)

    snapshot_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    underlying_instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False)
    expiry_date: Mapped[date] = mapped_column(Date, nullable=False)
    spot_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    atm_strike: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    pcr_oi: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    pcr_volume: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    chain_payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    provenance: Mapped[str] = mapped_column(String(16), nullable=False, default="LIVE")


class OptionContractHistory(Base):
    """Historical option contract bar/OI time-series for point-in-time backtesting."""

    __tablename__ = "option_contract_history"
    __table_args__ = (
        Index("ix_opt_history_inst_ts", "instrument_id", "bar_ts"),
        Index("ix_opt_history_lookup", "underlying_name", "expiry_date", "strike_price", "option_type", "bar_ts"),
    )

    bar_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False)
    expiry_date: Mapped[date] = mapped_column(Date, nullable=False)
    strike_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    option_type: Mapped[str] = mapped_column(String(8), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False, default="1m")
    open_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    high_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    low_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    close_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    bid_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    ask_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    volume: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    open_interest: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    implied_volatility: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    data_source: Mapped[str] = mapped_column(String(64), nullable=False, default="nse_bhavcopy")


class MarketSession(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "market_sessions"
    __table_args__ = (UniqueConstraint("exchange", "session_date", name="uq_market_sessions_date"),)

    exchange: Mapped[str] = mapped_column(String(16), nullable=False, default="NFO")
    session_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    is_trading_day: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_special_session: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    open_time_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    close_time_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[str | None] = mapped_column(String(255), nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class CorporateAction(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Corporate-action ledger for deterministic split/bonus/dividend historical adjustments."""

    __tablename__ = "corporate_actions"
    __table_args__ = (
        UniqueConstraint("underlying_name", "ex_date", "action_type", name="uq_corporate_actions_key"),
        Index("ix_corporate_actions_ex_date", "ex_date"),
    )

    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    symbol_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    action_type: Mapped[str] = mapped_column(String(24), nullable=False)  # SPLIT, BONUS, DIVIDEND, RIGHTS
    ex_date: Mapped[date] = mapped_column(Date, nullable=False)
    ratio_numerator: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("1.000000"))
    ratio_denominator: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("1.000000"))
    adjustment_factor: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("1.000000"))
    applied: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[str | None] = mapped_column(String(255), nullable=True)
