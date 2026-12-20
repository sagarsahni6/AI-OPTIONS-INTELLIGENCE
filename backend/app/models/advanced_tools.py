"""Persistence for the advanced analytics tools (GEX / Coach / Regime Lab).

Both tables are additive, read-only analytics stores: nothing in the live
trading path reads them, so they can never gate or alter a trade decision.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class TradeReview(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One AI Trade Review Coach verdict per journal entry (regenerable)."""

    __tablename__ = "trade_reviews"
    __table_args__ = (
        UniqueConstraint("journal_id", name="uq_trade_reviews_journal_id"),
        Index("ix_trade_reviews_user_created", "user_id", "created_at"),
    )

    journal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("trade_journal.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # COMPLETED (NIM narrative grounded) | DEGRADED (deterministic only)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="DEGRADED")
    # Deterministic facts + rule checks, computed server-side (source of truth).
    metrics: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    # Mistake taxonomy tags, e.g. ["CHASED_ENTRY", "OVERSIZED"] or ["NONE"].
    tags: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    # NIM narrative (grounded) — null when NIM unavailable or ungrounded.
    narrative: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_action: Mapped[str | None] = mapped_column(Text, nullable=True)
    grounding_status: Mapped[str] = mapped_column(String(32), nullable=False, default="NOT_CHECKED")
    model_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False, default="coach-v1")
    generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RegimeLabSnapshot(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One Regime Lab classification (recorded for evidence joins only)."""

    __tablename__ = "regime_lab_snapshots"
    __table_args__ = (
        Index("ix_regime_lab_underlying_ts", "underlying_name", "snapshot_ts"),
    )

    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    snapshot_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False, default="5m")
    # TREND_UP | TREND_DOWN | RANGE | HIGH_VOL | EVENT | INSUFFICIENT_DATA
    lab_regime: Mapped[str] = mapped_column(String(32), nullable=False)
    # Platform vocabulary (BULLISH_TREND / BEARISH_TREND / SIDEWAYS_RANGE /
    # HIGH_VOLATILITY / INSUFFICIENT_DATA) for joins with shadow/journal rows.
    platform_regime: Mapped[str] = mapped_column(String(32), nullable=False, default="INSUFFICIENT_DATA")
    bias: Mapped[str] = mapped_column(String(16), nullable=False, default="NEUTRAL")
    probabilities: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    inputs: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    drivers: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    model_version: Mapped[str] = mapped_column(String(32), nullable=False, default="regime-lab-v1")
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="API")
