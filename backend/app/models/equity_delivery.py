"""SQLAlchemy ORM models for AI Equity Delivery (CNC) signals and positions."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, MetricNumeric, MoneyNumeric, PriceNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class DeliverySignal(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "delivery_signals"
    __table_args__ = (Index("ix_delivery_signals_user_status", "user_id", "status"),)

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    trading_symbol: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    exchange: Mapped[str] = mapped_column(String(16), nullable=False, default="NSE")
    symbol_token: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    sector: Mapped[str] = mapped_column(String(64), nullable=False, default="General")
    horizon: Mapped[str] = mapped_column(String(16), nullable=False, index=True)  # SWING | POSITIONAL
    ai_score: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, index=True)
    conviction: Mapped[str] = mapped_column(String(16), nullable=False)  # HIGH | MEDIUM | LOW
    data_provenance: Mapped[str] = mapped_column(String(16), nullable=False, default="PAPER")
    factor_breakdown: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    ai_thesis: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    entry_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    stop_loss: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    target_1: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    target_2: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    atr_14: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False, default=Decimal("0.00"))
    suggested_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    max_risk_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    reward_risk_t1: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("1.5"))
    reward_risk_t2: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("3.0"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING", index=True)
    rationale: Mapped[str] = mapped_column(Text, nullable=False, default="")


class DeliveryPosition(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "delivery_positions"
    __table_args__ = (Index("ix_delivery_positions_user_status", "user_id", "status"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    signal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("delivery_signals.id", ondelete="SET NULL"), nullable=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    trading_symbol: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    exchange: Mapped[str] = mapped_column(String(16), nullable=False, default="NSE")
    symbol_token: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    sector: Mapped[str] = mapped_column(String(64), nullable=False, default="General")
    horizon: Mapped[str] = mapped_column(String(16), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="PAPER")  # LIVE | PAPER
    product_type: Mapped[str] = mapped_column(String(24), nullable=False, default="DELIVERY")
    initial_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    avg_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    current_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    highest_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    atr_14: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False, default=Decimal("0.00"))
    initial_stop_loss: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    stop_loss: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    trailing_sl: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    target_1: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    target_2: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    t1_hit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    unrealized_pnl: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    realized_pnl: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    broker_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    exit_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OPEN", index=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
