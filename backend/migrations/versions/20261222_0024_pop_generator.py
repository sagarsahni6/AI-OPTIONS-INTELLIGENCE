"""Advanced POP Strategy Generator persistence.

Additive research stores: generator runs/candidates and learned POP
calibration state. Nothing here places orders; the only trading-adjacent
write is a standard TradeProposal created through the approval service.
Defensive inspector guards follow the 0023 style.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261222_0024"
down_revision = "20261220_0023"
branch_labels = None
depends_on = None


def _json_type() -> sa.types.TypeEngine:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        return postgresql.JSONB()
    return sa.JSON()


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    json_type = _json_type()

    if "generator_runs" not in tables:
        op.create_table(
            "generator_runs",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("underlying_name", sa.String(64), nullable=False),
            sa.Column("expiry_date", sa.Date(), nullable=True),
            sa.Column("run_type", sa.String(16), nullable=False, server_default="LIVE"),
            sa.Column("preset", sa.String(32), nullable=True),
            sa.Column("constraints", json_type, nullable=False),
            sa.Column("chain_snapshot_ts", sa.DateTime(timezone=True), nullable=True),
            sa.Column("chain_provenance", sa.String(32), nullable=True),
            sa.Column("spot_price", sa.Numeric(18, 4), nullable=True),
            sa.Column("status", sa.String(32), nullable=False, server_default="FAILED"),
            sa.Column("feasibility", json_type, nullable=False),
            sa.Column("pareto", json_type, nullable=False),
            sa.Column("calibration", json_type, nullable=False),
            sa.Column("evaluated_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("actionable_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("backtest_report", json_type, nullable=True),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_generator_runs_user_id", "generator_runs", ["user_id"])
        op.create_index("ix_generator_runs_user_created", "generator_runs", ["user_id", "created_at"])
        op.create_index("ix_generator_runs_user_type", "generator_runs", ["user_id", "run_type"])

    if "generator_candidates" not in tables:
        op.create_table(
            "generator_candidates",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("run_id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("candidate_ref", sa.String(64), nullable=False, server_default=""),
            sa.Column("catalog_code", sa.String(64), nullable=False),
            sa.Column("family", sa.String(32), nullable=False),
            sa.Column("direction", sa.String(16), nullable=False, server_default="NEUTRAL"),
            sa.Column("label", sa.String(255), nullable=False, server_default=""),
            sa.Column("legs", json_type, nullable=False),
            sa.Column("payoff", json_type, nullable=False),
            sa.Column("pop", json_type, nullable=False),
            sa.Column("ev", json_type, nullable=False),
            sa.Column("sizing", json_type, nullable=False),
            sa.Column("constraint_results", json_type, nullable=False),
            sa.Column("veto_reasons", json_type, nullable=False),
            sa.Column("actionable", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("score", sa.Numeric(18, 6), nullable=False, server_default="0"),
            sa.Column("score_breakdown", json_type, nullable=False),
            sa.Column("rank", sa.Integer(), nullable=True),
            sa.Column("pareto", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("greeks", json_type, nullable=True),
            sa.Column("scenarios", json_type, nullable=True),
            sa.Column("adjustment", json_type, nullable=True),
            sa.Column("portfolio_impact", json_type, nullable=True),
            sa.Column("explanation", json_type, nullable=True),
            sa.Column("action_status", sa.String(32), nullable=False, server_default="NONE"),
            sa.Column("saved", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("proposal_id", sa.Uuid(as_uuid=True), nullable=True),
            sa.Column("shadow_candidate_ref", sa.String(64), nullable=False, server_default=""),
            sa.ForeignKeyConstraint(["run_id"], ["generator_runs.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["proposal_id"], ["trade_proposals.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_generator_candidates_run_id", "generator_candidates", ["run_id"])
        op.create_index("ix_generator_candidates_user_id", "generator_candidates", ["user_id"])
        op.create_index("ix_generator_candidates_candidate_ref", "generator_candidates", ["candidate_ref"])
        op.create_index("ix_generator_candidates_run", "generator_candidates", ["run_id"])
        op.create_index("ix_generator_candidates_saved_user", "generator_candidates", ["saved", "user_id"])
        op.create_index("ix_generator_candidates_user_created", "generator_candidates", ["user_id", "created_at"])

    if "pop_calibration_states" not in tables:
        op.create_table(
            "pop_calibration_states",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("method", sa.String(16), nullable=False),
            sa.Column("params", json_type, nullable=False),
            sa.Column("buckets", json_type, nullable=False),
            sa.Column("n_settled", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("brier_raw", sa.Numeric(18, 6), nullable=True),
            sa.Column("brier_calibrated", sa.Numeric(18, 6), nullable=True),
            sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("trained_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_pop_calibration_active", "pop_calibration_states", ["active", "trained_at"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "pop_calibration_states" in tables:
        op.drop_table("pop_calibration_states")
    if "generator_candidates" in tables:
        op.drop_table("generator_candidates")
    if "generator_runs" in tables:
        op.drop_table("generator_runs")
