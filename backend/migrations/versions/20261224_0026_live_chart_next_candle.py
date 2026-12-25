"""Live chart advance + next-candle prediction persistence.

Additive stores: per-user chart prefs/drawings, immutable next-candle
predictions (+ one-shot scores inline), and ML calibration state.
Nothing here places orders or feeds execution/EV/risk/sizing.
Defensive inspector guards follow the 0024 style.

NOTE: down_revision is 20261222_0024 (master head at branch time).  The
unpushed Tomorrow Predictor PR plans 0025; whichever PR merges second
must rebase its down_revision — coordinator handles the PR-body note.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261224_0026"
down_revision = "20261222_0024"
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

    if "chart_prefs" not in tables:
        op.create_table(
            "chart_prefs",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("prefs", json_type, nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("user_id", name="uq_chart_prefs_user"),
        )
        op.create_index("ix_chart_prefs_user_id", "chart_prefs", ["user_id"])

    if "chart_drawings" not in tables:
        op.create_table(
            "chart_drawings",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("symbol", sa.String(64), nullable=False),
            sa.Column("timeframe", sa.String(16), nullable=False),
            sa.Column("kind", sa.String(32), nullable=False),
            sa.Column("points", json_type, nullable=False),
            sa.Column("style", json_type, nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_chart_drawings_user_id", "chart_drawings", ["user_id"])
        op.create_index("ix_chart_drawings_user_symbol_tf", "chart_drawings", ["user_id", "symbol", "timeframe"])

    if "next_candle_predictions" not in tables:
        op.create_table(
            "next_candle_predictions",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("symbol", sa.String(64), nullable=False),
            sa.Column("timeframe", sa.String(16), nullable=False),
            sa.Column("target_candle_start", sa.DateTime(timezone=True), nullable=False),
            sa.Column("as_of_candle_start", sa.DateTime(timezone=True), nullable=True),
            sa.Column("status", sa.String(16), nullable=False, server_default="PENDING"),
            sa.Column("refusal_reason", sa.String(255), nullable=True),
            sa.Column("model_version", sa.String(64), nullable=False, server_default="v1-rules"),
            sa.Column("calibrated", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("p_up", sa.Float(), nullable=True),
            sa.Column("p_flat", sa.Float(), nullable=True),
            sa.Column("p_down", sa.Float(), nullable=True),
            sa.Column("range_lo", sa.Numeric(18, 4), nullable=True),
            sa.Column("range_hi", sa.Numeric(18, 4), nullable=True),
            sa.Column("close_lo", sa.Numeric(18, 4), nullable=True),
            sa.Column("close_hi", sa.Numeric(18, 4), nullable=True),
            sa.Column("expected_range_pts", sa.Numeric(18, 4), nullable=True),
            sa.Column("atr_pts", sa.Numeric(18, 4), nullable=True),
            sa.Column("reference_close", sa.Numeric(18, 4), nullable=True),
            sa.Column("drivers", json_type, nullable=False),
            sa.Column("features", json_type, nullable=False),
            sa.Column("provenance", sa.String(32), nullable=False, server_default="LIVE"),
            sa.Column("outcome_class", sa.String(8), nullable=True),
            sa.Column("outcome_open", sa.Numeric(18, 4), nullable=True),
            sa.Column("outcome_high", sa.Numeric(18, 4), nullable=True),
            sa.Column("outcome_low", sa.Numeric(18, 4), nullable=True),
            sa.Column("outcome_close", sa.Numeric(18, 4), nullable=True),
            sa.Column("brier", sa.Numeric(18, 6), nullable=True),
            sa.Column("base_rate_brier", sa.Numeric(18, 6), nullable=True),
            sa.Column("interval_covered", sa.Boolean(), nullable=True),
            sa.Column("close_covered", sa.Boolean(), nullable=True),
            sa.Column("scored_at", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("symbol", "timeframe", "target_candle_start", name="uq_next_candle_target"),
        )
        op.create_index(
            "ix_next_candle_symbol_tf_target",
            "next_candle_predictions",
            ["symbol", "timeframe", "target_candle_start"],
        )
        op.create_index("ix_next_candle_status_target", "next_candle_predictions", ["status", "target_candle_start"])

    if "next_candle_calibration_states" not in tables:
        op.create_table(
            "next_candle_calibration_states",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("symbol", sa.String(64), nullable=False),
            sa.Column("timeframe", sa.String(16), nullable=False),
            sa.Column("model_version", sa.String(64), nullable=False),
            sa.Column("status", sa.String(32), nullable=False),
            sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("n_samples", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("metrics", json_type, nullable=False),
            sa.Column("params", json_type, nullable=False),
            sa.Column("trained_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_next_candle_calib_symbol_tf",
            "next_candle_calibration_states",
            ["symbol", "timeframe", "trained_at"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "next_candle_calibration_states" in tables:
        op.drop_table("next_candle_calibration_states")
    if "next_candle_predictions" in tables:
        op.drop_table("next_candle_predictions")
    if "chart_drawings" in tables:
        op.drop_table("chart_drawings")
    if "chart_prefs" in tables:
        op.drop_table("chart_prefs")
