"""Add holding modes, product types, style risk profiles, and nullable exit broker order refs.

Revision ID: 20261130_0003
Revises: 20261128_0002
Create Date: 2026-11-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261130_0003"
down_revision = "20261128_0002"
branch_labels = None
depends_on = None


def _add_col_if_missing(table: str, col: sa.Column[object]) -> None:
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns(table)}
    if col.name not in cols:
        op.add_column(table, col)


def _drop_cols_if_exist(table: str, col_names: list[str]) -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if table not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_columns(table)}
    targets = [c for c in col_names if c in existing]
    if targets:
        with op.batch_alter_table(table) as batch:
            for col_name in targets:
                batch.drop_column(col_name)


def upgrade() -> None:
    _add_col_if_missing(
        "trade_proposals",
        sa.Column("holding_mode", sa.String(length=16), nullable=False, server_default="INTRADAY"),
    )
    _add_col_if_missing(
        "trade_proposals",
        sa.Column("product_type", sa.String(length=24), nullable=False, server_default="INTRADAY"),
    )

    with op.batch_alter_table("broker_orders") as batch:
        batch.alter_column("proposal_id", existing_type=sa.Uuid(as_uuid=True), nullable=True)
        batch.alter_column("approval_id", existing_type=sa.Uuid(as_uuid=True), nullable=True)

    _add_col_if_missing("positions", sa.Column("strategy_code", sa.String(length=64), nullable=True))
    _add_col_if_missing(
        "positions",
        sa.Column("exchange", sa.String(length=16), nullable=False, server_default="NFO"),
    )
    _add_col_if_missing(
        "positions",
        sa.Column("product_type", sa.String(length=24), nullable=False, server_default="INTRADAY"),
    )
    _add_col_if_missing(
        "positions",
        sa.Column("holding_mode", sa.String(length=16), nullable=False, server_default="INTRADAY"),
    )

    _add_col_if_missing(
        "paper_orders",
        sa.Column("exchange", sa.String(length=16), nullable=False, server_default="NFO"),
    )
    _add_col_if_missing(
        "paper_orders",
        sa.Column("holding_mode", sa.String(length=16), nullable=False, server_default="INTRADAY"),
    )

    _add_col_if_missing(
        "paper_positions",
        sa.Column("exchange", sa.String(length=16), nullable=False, server_default="NFO"),
    )
    _add_col_if_missing(
        "paper_positions",
        sa.Column("holding_mode", sa.String(length=16), nullable=False, server_default="INTRADAY"),
    )
    _add_col_if_missing(
        "paper_positions",
        sa.Column("basket_stop_loss_inr", sa.Numeric(14, 2), nullable=True),
    )
    _add_col_if_missing(
        "paper_positions",
        sa.Column("basket_target_inr", sa.Numeric(14, 2), nullable=True),
    )

    _add_col_if_missing(
        "risk_profiles",
        sa.Column("scalping_risk_pct", sa.Numeric(10, 4), nullable=False, server_default="0.50"),
    )
    _add_col_if_missing(
        "risk_profiles",
        sa.Column("intraday_risk_pct", sa.Numeric(10, 4), nullable=False, server_default="0.50"),
    )
    _add_col_if_missing(
        "risk_profiles",
        sa.Column("swing_risk_pct", sa.Numeric(10, 4), nullable=False, server_default="0.50"),
    )


def downgrade() -> None:
    _drop_cols_if_exist("risk_profiles", ["swing_risk_pct", "intraday_risk_pct", "scalping_risk_pct"])
    _drop_cols_if_exist(
        "paper_positions",
        ["basket_target_inr", "basket_stop_loss_inr", "holding_mode", "exchange"],
    )
    _drop_cols_if_exist("paper_orders", ["holding_mode", "exchange"])
    _drop_cols_if_exist("positions", ["holding_mode", "product_type", "exchange", "strategy_code"])

    with op.batch_alter_table("broker_orders") as batch:
        batch.alter_column("approval_id", existing_type=sa.Uuid(as_uuid=True), nullable=False)
        batch.alter_column("proposal_id", existing_type=sa.Uuid(as_uuid=True), nullable=False)

    _drop_cols_if_exist("trade_proposals", ["product_type", "holding_mode"])
