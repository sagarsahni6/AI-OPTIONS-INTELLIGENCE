"""Phase 1 schema additions: arrival mid price and slippage tracking on broker orders & executions."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261218_0009"
down_revision = "20261218_0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "broker_orders" in tables:
        cols = {c["name"] for c in insp.get_columns("broker_orders")}
        if "arrival_mid_price" not in cols:
            op.add_column("broker_orders", sa.Column("arrival_mid_price", sa.Numeric(18, 4), nullable=True))

    if "executions" in tables:
        cols = {c["name"] for c in insp.get_columns("executions")}
        if "arrival_mid_price" not in cols:
            op.add_column("executions", sa.Column("arrival_mid_price", sa.Numeric(18, 4), nullable=True))
        if "slippage_vs_mid_inr" not in cols:
            op.add_column("executions", sa.Column("slippage_vs_mid_inr", sa.Numeric(18, 2), nullable=True))
        if "slippage_bps" not in cols:
            op.add_column("executions", sa.Column("slippage_bps", sa.Numeric(12, 4), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "executions" in tables:
        cols = {c["name"] for c in insp.get_columns("executions")}
        cols_to_drop = [c for c in ("slippage_bps", "slippage_vs_mid_inr", "arrival_mid_price") if c in cols]
        if cols_to_drop:
            with op.batch_alter_table("executions") as batch_op:
                for col in cols_to_drop:
                    batch_op.drop_column(col)

    if "broker_orders" in tables:
        cols = {c["name"] for c in insp.get_columns("broker_orders")}
        if "arrival_mid_price" in cols:
            with op.batch_alter_table("broker_orders") as batch_op:
                batch_op.drop_column("arrival_mid_price")
