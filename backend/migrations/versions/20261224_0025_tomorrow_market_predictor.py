"""Tomorrow Market Predictor persistence.

Additive, informational stores: immutable next-session forecasts and
their settlement scores (separate table so scoring never rewrites a
forecast). Nothing here places, sizes or gates orders. Defensive
inspector guards follow the 0024 style.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261224_0026"
down_revision = "20261224_0025"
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

    if "predictor_forecasts" not in tables:
        op.create_table(
            "predictor_forecasts",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("underlying_name", sa.String(64), nullable=False, server_default="NIFTY"),
            sa.Column("kind", sa.String(16), nullable=False),
            sa.Column("target_date", sa.Date(), nullable=False),
            sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("reference_close", sa.Numeric(18, 4), nullable=False),
            sa.Column("direction", json_type, nullable=False),
            sa.Column("gap", json_type, nullable=False),
            sa.Column("range_band", json_type, nullable=False),
            sa.Column("regime", sa.String(32), nullable=False),
            sa.Column("regime_probabilities", json_type, nullable=True),
            sa.Column("drivers", json_type, nullable=False),
            sa.Column("explanation", sa.Text(), nullable=True),
            sa.Column("explanation_source", sa.String(16), nullable=False, server_default="deterministic"),
            sa.Column("model_version", sa.String(64), nullable=False),
            sa.Column("calibrated", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("feature_snapshot", json_type, nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "underlying_name",
                "target_date",
                "kind",
                name="uq_predictor_forecast_target_kind",
            ),
        )
        op.create_index("ix_predictor_forecast_target", "predictor_forecasts", ["target_date", "generated_at"])

    if "predictor_scores" not in tables:
        op.create_table(
            "predictor_scores",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("forecast_id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("status", sa.String(16), nullable=False, server_default="UNSCORED"),
            sa.Column("reason", sa.String(255), nullable=True),
            sa.Column("scored_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("brier_direction", sa.Numeric(18, 6), nullable=True),
            sa.Column("range_hit", sa.Boolean(), nullable=True),
            sa.Column("gap_correct", sa.Boolean(), nullable=True),
            sa.Column("brier_gap", sa.Numeric(18, 6), nullable=True),
            sa.Column("actual", json_type, nullable=True),
            sa.ForeignKeyConstraint(["forecast_id"], ["predictor_forecasts.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("forecast_id", name="uq_predictor_score_forecast"),
        )
        op.create_index("ix_predictor_scores_forecast_id", "predictor_scores", ["forecast_id"])
        op.create_index("ix_predictor_score_status", "predictor_scores", ["status"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "predictor_scores" in tables:
        op.drop_table("predictor_scores")
    if "predictor_forecasts" in tables:
        op.drop_table("predictor_forecasts")
