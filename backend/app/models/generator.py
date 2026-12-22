"""Persistence for the Advanced POP Strategy Generator.

Generator runs/candidates are research artefacts: generation never places
orders. The only trading-adjacent write path is ``send_to_paper``, which
creates a standard TradeProposal through ProposalApprovalService (paper
approval flow), never a direct order. Calibration state is learned from
settled POP_GENERATOR shadow outcomes only.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import (
    Base,
    JSONBType,
    MetricNumeric,
    MoneyNumeric,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)


class GeneratorRun(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One POP generator execution (live, recorded replay, or backtest)."""

    __tablename__ = "generator_runs"
    __table_args__ = (
        Index("ix_generator_runs_user_created", "user_id", "created_at"),
        Index("ix_generator_runs_user_type", "user_id", "run_type"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    underlying_name: Mapped[str] = mapped_column(String(64), nullable=False)
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # LIVE | RECORDED | BACKTEST
    run_type: Mapped[str] = mapped_column(String(16), nullable=False, default="LIVE")
    preset: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Resolved constraints + resolved_context (chain/regime/portfolio facts
    # needed to rebuild the run payload on read).
    constraints: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    chain_snapshot_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    chain_provenance: Mapped[str | None] = mapped_column(String(32), nullable=True)
    spot_price: Mapped[Decimal | None] = mapped_column(MoneyNumeric, nullable=True)
    # COMPLETED | INFEASIBLE | REFUSED_STALE | FAILED
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="FAILED")
    feasibility: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    pareto: Mapped[list[Any]] = mapped_column(JSONBType, nullable=False, default=list)
    calibration: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    evaluated_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    actionable_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    backtest_report: Mapped[dict[str, Any] | None] = mapped_column(JSONBType, nullable=True)


class GeneratorCandidate(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One evaluated generator candidate (top-12 / Pareto / nearest persisted)."""

    __tablename__ = "generator_candidates"
    __table_args__ = (
        Index("ix_generator_candidates_run", "run_id"),
        Index("ix_generator_candidates_saved_user", "saved", "user_id"),
        Index("ix_generator_candidates_user_created", "user_id", "created_at"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("generator_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Stable hex reference shared with the shadow ledger row.
    candidate_ref: Mapped[str] = mapped_column(String(64), nullable=False, default="", index=True)
    catalog_code: Mapped[str] = mapped_column(String(64), nullable=False)
    family: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(16), nullable=False, default="NEUTRAL")
    label: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    legs: Mapped[list[Any]] = mapped_column(JSONBType, nullable=False, default=list)
    payoff: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    pop: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    ev: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    sizing: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    constraint_results: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    veto_reasons: Mapped[list[Any]] = mapped_column(JSONBType, nullable=False, default=list)
    actionable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    score: Mapped[Decimal] = mapped_column(MetricNumeric, nullable=False, default=Decimal("0"))
    score_breakdown: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pareto: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    greeks: Mapped[dict[str, Any] | None] = mapped_column(JSONBType, nullable=True)
    scenarios: Mapped[list[Any] | None] = mapped_column(JSONBType, nullable=True)
    adjustment: Mapped[dict[str, Any] | None] = mapped_column(JSONBType, nullable=True)
    portfolio_impact: Mapped[dict[str, Any] | None] = mapped_column(JSONBType, nullable=True)
    explanation: Mapped[dict[str, Any] | None] = mapped_column(JSONBType, nullable=True)
    # NONE | SAVED | SHADOW_WATCH | SENT_TO_PAPER
    action_status: Mapped[str] = mapped_column(String(32), nullable=False, default="NONE")
    saved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("trade_proposals.id", ondelete="SET NULL"),
        nullable=True,
    )
    shadow_candidate_ref: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class PopCalibrationState(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Learned POP calibration (isotonic / Platt) from settled shadow outcomes."""

    __tablename__ = "pop_calibration_states"
    __table_args__ = (Index("ix_pop_calibration_active", "active", "trained_at"),)

    # ISOTONIC | PLATT
    method: Mapped[str] = mapped_column(String(16), nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False, default=dict)
    buckets: Mapped[list[Any]] = mapped_column(JSONBType, nullable=False, default=list)
    n_settled: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    brier_raw: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    brier_calibrated: Mapped[Decimal | None] = mapped_column(MetricNumeric, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    trained_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
