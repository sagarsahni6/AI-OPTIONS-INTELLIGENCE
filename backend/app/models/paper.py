from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utc_now
from app.database.base import Base, MetricNumeric, MoneyNumeric, PriceNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class PaperAccount(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "paper_accounts"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    initial_capital_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("50000.00"))
    cash_balance_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("50000.00"))
    reserved_margin_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    realized_pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    total_charges_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))


class PaperOrder(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "paper_orders"
    __table_args__ = (Index("ix_paper_orders_account_status", "paper_account_id", "status"),)

    paper_account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("paper_accounts.id", ondelete="CASCADE"), nullable=False
    )
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("trade_proposals.id", ondelete="SET NULL"), nullable=True
    )
    basket_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True, index=True)
    leg_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False, default="NFO")
    holding_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="INTRADAY")
    trading_symbol: Mapped[str] = mapped_column(String(128), nullable=False)
    symbol_token: Mapped[str] = mapped_column(String(64), nullable=False)
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    order_type: Mapped[str] = mapped_column(String(24), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    filled_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    limit_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    stop_loss_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    target_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    average_fill_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="OPEN")
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class PaperExecution(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "paper_executions"

    paper_order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("paper_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    trading_symbol: Mapped[str] = mapped_column(String(128), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    fill_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    slippage_points: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False, default=Decimal("0.00"))
    charges_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    executed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class PaperPosition(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "paper_positions"
    __table_args__ = (Index("ix_paper_positions_account_status", "paper_account_id", "status"),)

    paper_account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("paper_accounts.id", ondelete="CASCADE"), nullable=False
    )
    basket_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True, index=True)
    underlying_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    strategy_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False, default="NFO")
    holding_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="INTRADAY")
    trading_symbol: Mapped[str] = mapped_column(String(128), nullable=False)
    symbol_token: Mapped[str] = mapped_column(String(64), nullable=False)
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    initial_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    average_entry_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    current_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    initial_stop_loss_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    stop_loss_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    target_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    highest_favorable_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    trailing_sl_pct: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    breakeven_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    partial_exit_taken: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    adjustment_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    basket_stop_loss_inr: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    basket_target_inr: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    reserved_margin_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    realized_pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    unrealized_pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OPEN")
    exit_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PaperPositionEvent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "paper_position_events"

    paper_position_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("paper_positions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    trigger_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    event_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
