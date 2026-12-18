"""Phase 2 schema additions: corporate actions, IV/skew history, event targets & ML shadow logs."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261218_0010"
down_revision = "20261218_0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    json_type = JSONB() if bind.dialect.name == "postgresql" else sa.JSON()

    if "market_candles" in tables:
        cols = {c["name"] for c in insp.get_columns("market_candles")}
        if "adjustment_factor_applied" not in cols:
            op.add_column(
                "market_candles",
                sa.Column(
                    "adjustment_factor_applied",
                    sa.Numeric(18, 6),
                    nullable=False,
                    server_default="1.000000",
                ),
            )

    if "corporate_actions" not in tables:
        op.create_table(
            "corporate_actions",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("underlying_name", sa.String(64), nullable=False),
            sa.Column("symbol_token", sa.String(64), nullable=True),
            sa.Column("action_type", sa.String(24), nullable=False),
            sa.Column("ex_date", sa.Date(), nullable=False),
            sa.Column("ratio_numerator", sa.Numeric(18, 6), nullable=False, server_default="1.000000"),
            sa.Column("ratio_denominator", sa.Numeric(18, 6), nullable=False, server_default="1.000000"),
            sa.Column("adjustment_factor", sa.Numeric(18, 6), nullable=False, server_default="1.000000"),
            sa.Column("applied", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("notes", sa.String(255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("underlying_name", "ex_date", "action_type", name="uq_corporate_actions_key"),
        )
        op.create_index("ix_corporate_actions_underlying_name", "corporate_actions", ["underlying_name"])
        op.create_index("ix_corporate_actions_ex_date", "corporate_actions", ["ex_date"])

    if "volatility_snapshots" in tables:
        cols = {c["name"] for c in insp.get_columns("volatility_snapshots")}
        for cname in (
            "iv_rank",
            "near_expiry_iv",
            "next_expiry_iv",
            "term_structure_slope",
            "iv_skew_25d",
            "call_25d_iv",
            "put_25d_iv",
        ):
            if cname not in cols:
                op.add_column("volatility_snapshots", sa.Column(cname, sa.Numeric(18, 6), nullable=True))

    if "market_event_entries" in tables:
        cols = {c["name"] for c in insp.get_columns("market_event_entries")}
        if "affected_symbols" not in cols:
            op.add_column(
                "market_event_entries",
                sa.Column("affected_symbols", json_type, nullable=False, server_default="[]"),
            )
        if "source" not in cols:
            op.add_column(
                "market_event_entries",
                sa.Column("source", sa.String(32), nullable=False, server_default="MANUAL"),
            )

    if "ml_shadow_predictions" not in tables:
        op.create_table(
            "ml_shadow_predictions",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("artifact_name", sa.String(64), nullable=False),
            sa.Column("model_version", sa.String(64), nullable=False),
            sa.Column("underlying_name", sa.String(64), nullable=False),
            sa.Column("strategy_code", sa.String(64), nullable=True),
            sa.Column("trading_symbol", sa.String(128), nullable=True),
            sa.Column("direction", sa.String(16), nullable=False, server_default="NEUTRAL"),
            sa.Column("feature_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("predicted_prob_pct", sa.Numeric(8, 2), nullable=False),
            sa.Column("raw_prob", sa.Numeric(18, 6), nullable=False),
            sa.Column("shadow_only", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("model_active", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("features_payload", json_type, nullable=False, server_default="{}"),
            sa.Column("outcome_evaluated", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("realized_return_pct", sa.Numeric(10, 4), nullable=True),
            sa.Column("realized_pnl_inr", sa.Numeric(18, 2), nullable=True),
            sa.Column("realized_label", sa.Integer(), nullable=True),
            sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_ml_shadow_artifact_ts", "ml_shadow_predictions", ["artifact_name", "feature_ts"])
        op.create_index("ix_ml_shadow_sym_ts", "ml_shadow_predictions", ["underlying_name", "feature_ts"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "ml_shadow_predictions" in tables:
        op.drop_table("ml_shadow_predictions")

    if "market_event_entries" in tables:
        cols = {c["name"] for c in insp.get_columns("market_event_entries")}
        to_drop = [c for c in ("source", "affected_symbols") if c in cols]
        if to_drop:
            with op.batch_alter_table("market_event_entries") as batch_op:
                for col in to_drop:
                    batch_op.drop_column(col)

    if "volatility_snapshots" in tables:
        cols = {c["name"] for c in insp.get_columns("volatility_snapshots")}
        to_drop = [
            c
            for c in (
                "put_25d_iv",
                "call_25d_iv",
                "iv_skew_25d",
                "term_structure_slope",
                "next_expiry_iv",
                "near_expiry_iv",
                "iv_rank",
            )
            if c in cols
        ]
        if to_drop:
            with op.batch_alter_table("volatility_snapshots") as batch_op:
                for col in to_drop:
                    batch_op.drop_column(col)

    if "corporate_actions" in tables:
        op.drop_table("corporate_actions")

    if "market_candles" in tables:
        cols = {c["name"] for c in insp.get_columns("market_candles")}
        if "adjustment_factor_applied" in cols:
            with op.batch_alter_table("market_candles") as batch_op:
                batch_op.drop_column("adjustment_factor_applied")
