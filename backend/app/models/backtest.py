from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utc_now
from app.database.base import Base, MetricNumeric, MoneyNumeric, PriceNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class BacktestRun(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "backtest_runs"

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    strategy_version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("strategy_versions.id", ondelete="SET NULL"), nullable=True
    )
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    data_source: Mapped[str] = mapped_column(String(64), nullable=False)
    dataset_version: Mapped[str] = mapped_column(String(64), nullable=False)
    software_version: Mapped[str] = mapped_column(String(32), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    initial_capital_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("50000.00"))
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    is_synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class BacktestParameter(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "backtest_parameters"

    backtest_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("backtest_runs.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    strategy_params: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    cost_assumptions: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    execution_assumptions: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    validation_config: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class BacktestTrade(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "backtest_trades"

    backtest_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("backtest_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    trading_symbol: Mapped[str] = mapped_column(String(128), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    entry_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exit_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    exit_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    gross_pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False)
    charges_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False)
    slippage_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False)
    net_pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False)
    market_regime: Mapped[str] = mapped_column(String(32), nullable=False)
    exit_reason: Mapped[str] = mapped_column(String(64), nullable=False)


class BacktestMetric(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "backtest_metrics"

    backtest_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("backtest_runs.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    total_trades: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    net_pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    win_rate_pct: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("0.00"))
    profit_factor: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("0.00"))
    expectancy_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    max_drawdown_pct: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("0.00"))
    sharpe_ratio: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("0.00"))
    deflated_sharpe_ratio: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    sortino_ratio: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("0.00"))
    avg_winner_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    avg_loser_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    max_consecutive_losses: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_slippage_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    total_charges_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    regime_breakdown: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class BacktestReport(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "backtest_reports"

    backtest_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("backtest_runs.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    walk_forward_summary: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    monte_carlo_summary: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    sensitivity_summary: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    benchmark_comparison: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    equity_curve: Mapped[list[Any]] = mapped_column(nullable=False, default=list)


class HistoricalDatasetRecord(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Persisted historical NSE CSV/Bhavcopy or recorded datasets for point-in-time backtesting."""

    __tablename__ = "historical_datasets"

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    data_source: Mapped[str] = mapped_column(String(64), nullable=False, default="NSE_CSV_UPLOAD")
    dataset_version: Mapped[str] = mapped_column(String(64), nullable=False, default="v1.0")
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False, default=75)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    csv_payload: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
