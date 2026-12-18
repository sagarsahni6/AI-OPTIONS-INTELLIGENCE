from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utc_now
from app.database.base import Base, MetricNumeric, MoneyNumeric, PriceNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class TradeSignal(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "trade_signals"

    strategy_version_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("strategy_versions.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    candidate_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("strategy_candidates.id", ondelete="SET NULL"), nullable=True
    )
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    direction: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="NEW")
    quality_score: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False)
    data_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    signal_payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class TradeProposal(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "trade_proposals"
    __table_args__ = (Index("ix_proposals_user_status", "user_id", "status"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    signal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("trade_signals.id", ondelete="SET NULL"), nullable=True
    )
    strategy_version_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("strategy_versions.id", ondelete="RESTRICT"), nullable=False
    )
    execution_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="PAPER")
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False)
    trading_symbol: Mapped[str] = mapped_column(String(128), nullable=False)
    expiry_date: Mapped[date] = mapped_column(Date, nullable=False)
    strike_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    option_type: Mapped[str] = mapped_column(String(8), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    order_type: Mapped[str] = mapped_column(String(16), nullable=False, default="LIMIT")
    proposed_entry_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    stop_loss_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    target_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    max_loss_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False)
    estimated_margin_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False)
    margin_is_estimated: Mapped[bool] = mapped_column(nullable=False, default=True)
    estimated_charges_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    reward_to_risk: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False)
    legs_payload: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    analysis_snapshot: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    data_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    binding_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PROPOSED")
    is_multi_leg: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    trailing_sl_pct: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    holding_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="INTRADAY")
    product_type: Mapped[str] = mapped_column(String(24), nullable=False, default="INTRADAY")


class TradeApproval(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "trade_approvals"

    proposal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("trade_proposals.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    decision: Mapped[str] = mapped_column(String(16), nullable=False)  # APPROVED, REJECTED
    bound_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    approval_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ExecutionIdempotencyClaim(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Server-derived atomic idempotency claim committed with APPROVED -> EXECUTING CAS."""

    __tablename__ = "execution_idempotency_claims"

    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    proposal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("trade_proposals.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    approval_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("trade_approvals.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="CLAIMED")


class BrokerOrder(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "broker_orders"
    __table_args__ = (Index("ix_broker_orders_user_status", "user_id", "status"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("trade_proposals.id", ondelete="SET NULL"), nullable=True
    )
    approval_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("trade_approvals.id", ondelete="SET NULL"), nullable=True
    )
    basket_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True, index=True)
    leg_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    broker_name: Mapped[str] = mapped_column(String(64), nullable=False, default="angel_one")
    broker_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    order_tag: Mapped[str] = mapped_column(String(64), nullable=False)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False, default="NFO")
    trading_symbol: Mapped[str] = mapped_column(String(128), nullable=False)
    symbol_token: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    order_type: Mapped[str] = mapped_column(String(24), nullable=False)
    product_type: Mapped[str] = mapped_column(String(24), nullable=False, default="INTRADAY")
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    filled_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    limit_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    trigger_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    arrival_mid_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    average_fill_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING_SUBMIT")
    order_purpose: Mapped[str] = mapped_column(String(24), nullable=False, default="ENTRY")
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_response: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class BrokerOrderEvent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "broker_order_events"

    broker_order_id_fk: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("broker_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    event_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)


class Execution(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "executions"

    broker_order_id_fk: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("broker_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    broker_trade_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    trading_symbol: Mapped[str] = mapped_column(String(128), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    fill_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    arrival_mid_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    slippage_vs_mid_inr: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    slippage_bps: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    charges_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    executed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Position(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "positions"
    __table_args__ = (Index("ix_positions_user_status", "user_id", "status"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("trade_proposals.id", ondelete="SET NULL"), nullable=True
    )
    basket_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True, index=True)
    underlying_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    strategy_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False, default="NFO")
    product_type: Mapped[str] = mapped_column(String(24), nullable=False, default="INTRADAY")
    holding_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="INTRADAY")
    trading_symbol: Mapped[str] = mapped_column(String(128), nullable=False)
    symbol_token: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    average_entry_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    current_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    initial_stop_loss_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    stop_loss_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    target_price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    highest_favorable_price: Mapped[Decimal | None] = mapped_column(PriceNumeric, nullable=True)
    trailing_sl_pct: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    breakeven_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    realized_pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    unrealized_pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OPEN")
    sl_broker_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PositionEvent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "position_events"

    position_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("positions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    price: Mapped[Decimal] = mapped_column(PriceNumeric, nullable=False)
    pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    event_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class TradeJournal(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "trade_journal"
    __table_args__ = (Index("ix_trade_journal_user_mode", "user_id", "execution_mode"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    execution_mode: Mapped[str] = mapped_column(String(32), nullable=False)  # PAPER, LIVE, REJECTED
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("trade_proposals.id", ondelete="SET NULL"), nullable=True
    )
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False)
    trading_symbol: Mapped[str] = mapped_column(String(128), nullable=False)
    strategy_code: Mapped[str] = mapped_column(String(64), nullable=False)
    market_regime: Mapped[str] = mapped_column(String(32), nullable=False)
    outcome_status: Mapped[str] = mapped_column(String(32), nullable=False)  # WIN, LOSS, BREAKEVEN, REJECTED, EXPIRED
    net_pnl_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    charges_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    slippage_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    entry_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_snapshot: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
