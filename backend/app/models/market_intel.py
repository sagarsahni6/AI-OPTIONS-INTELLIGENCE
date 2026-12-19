from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Boolean, Date, DateTime, ForeignKey, Index, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time_utils import utc_now
from app.database.base import Base, JSONBType, MoneyNumeric, TimestampMixin, UUIDPrimaryKeyMixin


class FiiDiiSnapshot(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "fii_dii_snapshots"
    __table_args__ = (UniqueConstraint("trade_date", name="uq_fii_dii_trade_date"),)

    trade_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    # NOTE: despite the historical ``_inr`` suffix, NSE reports these flows in
    # ₹ crore and every writer must use ₹ crore (validated in intel.service).
    fii_net_cash_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    dii_net_cash_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    fii_index_fut_net_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    fii_index_opt_net_inr: Mapped[Decimal] = mapped_column(MoneyNumeric, nullable=False, default=Decimal("0.00"))
    # Participant-wise OI (NSE fao_participant_oi archive), in contracts.
    # NULL means "not recorded" — never fabricated as zero positioning.
    fii_idx_fut_long_contracts: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    fii_idx_fut_short_contracts: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    fii_idx_fut_net_contracts: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    fii_idx_opt_net_bullish_contracts: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    participant_oi_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    net_bias: Mapped[str] = mapped_column(String(16), nullable=False, default="NEUTRAL")
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class MarketEventEntry(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "market_event_entries"
    __table_args__ = (Index("ix_market_events_date_active", "event_date", "is_active"),)

    title: Mapped[str] = mapped_column(String(160), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="CUSTOM")
    event_date: Mapped[date] = mapped_column(Date, nullable=False)
    start_time_ist: Mapped[str | None] = mapped_column(String(8), nullable=True)
    end_time_ist: Mapped[str | None] = mapped_column(String(8), nullable=True)
    impact_level: Mapped[str] = mapped_column(String(16), nullable=False, default="HIGH")
    block_new_trades: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    affected_symbols: Mapped[list[str]] = mapped_column(JSONBType, nullable=False, default=list)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="MANUAL")
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    expires_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=True)
