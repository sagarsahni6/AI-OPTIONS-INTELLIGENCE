"""Phase 3 schema additions: strategy shadow/promotion governance & backtest research honesty fields."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261218_0011"
down_revision = "20261218_0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    json_type = JSONB() if bind.dialect.name == "postgresql" else sa.JSON()

    if "strategy_versions" in tables:
        cols = {c["name"] for c in insp.get_columns("strategy_versions")}
        if "lifecycle_mode" not in cols:
            op.add_column(
                "strategy_versions",
                sa.Column("lifecycle_mode", sa.String(24), nullable=False, server_default="SHADOW"),
            )
        if "live_eligible" not in cols:
            op.add_column(
                "strategy_versions",
                sa.Column("live_eligible", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            )
        if "promoted_at" not in cols:
            op.add_column(
                "strategy_versions",
                sa.Column("promoted_at", sa.DateTime(timezone=True), nullable=True),
            )
        if "shadow_metrics" not in cols:
            op.add_column(
                "strategy_versions",
                sa.Column("shadow_metrics", json_type, nullable=False, server_default="{}"),
            )

    if "backtest_runs" in tables:
        cols = {c["name"] for c in insp.get_columns("backtest_runs")}
        if "is_synthetic" not in cols:
            op.add_column(
                "backtest_runs",
                sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            )

    if "backtest_metrics" in tables:
        cols = {c["name"] for c in insp.get_columns("backtest_metrics")}
        if "deflated_sharpe_ratio" not in cols:
            op.add_column(
                "backtest_metrics",
                sa.Column("deflated_sharpe_ratio", sa.Numeric(12, 4), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "backtest_metrics" in tables:
        cols = {c["name"] for c in insp.get_columns("backtest_metrics")}
        if "deflated_sharpe_ratio" in cols:
            with op.batch_alter_table("backtest_metrics") as batch_op:
                batch_op.drop_column("deflated_sharpe_ratio")

    if "backtest_runs" in tables:
        cols = {c["name"] for c in insp.get_columns("backtest_runs")}
        if "is_synthetic" in cols:
            with op.batch_alter_table("backtest_runs") as batch_op:
                batch_op.drop_column("is_synthetic")

    if "strategy_versions" in tables:
        cols = {c["name"] for c in insp.get_columns("strategy_versions")}
        drop_cols = [c for c in ("shadow_metrics", "promoted_at", "live_eligible", "lifecycle_mode") if c in cols]
        if drop_cols:
            with op.batch_alter_table("strategy_versions") as batch_op:
                for col in drop_cols:
                    batch_op.drop_column(col)
