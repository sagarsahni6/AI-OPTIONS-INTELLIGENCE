"""Add multi-leg basket fields, trailing SL tracking, and historical dataset registry.

Revision ID: 20261128_0002
Revises: 20261128_0001
Create Date: 2026-11-28
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261128_0002"
down_revision = "20261128_0001"
branch_labels = None
depends_on = None


def _add_col_if_missing(table: str, col: sa.Column[object]) -> None:
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns(table)}
    if col.name not in cols:
        op.add_column(table, col)


def _create_idx_if_missing(index_name: str, table: str, cols: list[str]) -> None:
    bind = op.get_bind()
    idxs = {i["name"] for i in sa.inspect(bind).get_indexes(table)}
    if index_name not in idxs:
        op.create_index(index_name, table, cols)


def _drop_idx_if_exists(index_name: str, table: str) -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if table not in insp.get_table_names():
        return
    idxs = {i["name"] for i in insp.get_indexes(table)}
    if index_name in idxs:
        op.drop_index(index_name, table_name=table)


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
    _add_col_if_missing("paper_orders", sa.Column("basket_id", sa.Uuid(as_uuid=True), nullable=True))
    _add_col_if_missing(
        "paper_orders", sa.Column("leg_index", sa.Integer(), nullable=False, server_default="0")
    )
    _create_idx_if_missing("ix_paper_orders_basket_id", "paper_orders", ["basket_id"])

    _add_col_if_missing("paper_positions", sa.Column("basket_id", sa.Uuid(as_uuid=True), nullable=True))
    _add_col_if_missing("paper_positions", sa.Column("underlying_name", sa.String(length=64), nullable=True))
    _add_col_if_missing("paper_positions", sa.Column("strategy_code", sa.String(length=64), nullable=True))
    _add_col_if_missing(
        "paper_positions", sa.Column("highest_favorable_price", sa.Numeric(14, 4), nullable=True)
    )
    _add_col_if_missing("paper_positions", sa.Column("trailing_sl_pct", sa.Numeric(10, 4), nullable=True))
    _add_col_if_missing(
        "paper_positions",
        sa.Column("breakeven_triggered", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    _add_col_if_missing(
        "paper_positions",
        sa.Column("reserved_margin_inr", sa.Numeric(16, 2), nullable=False, server_default="0.00"),
    )
    _create_idx_if_missing("ix_paper_positions_basket_id", "paper_positions", ["basket_id"])

    _add_col_if_missing(
        "trade_proposals",
        sa.Column("is_multi_leg", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    _add_col_if_missing("trade_proposals", sa.Column("trailing_sl_pct", sa.Numeric(10, 4), nullable=True))

    _add_col_if_missing("broker_orders", sa.Column("basket_id", sa.Uuid(as_uuid=True), nullable=True))
    _add_col_if_missing(
        "broker_orders", sa.Column("leg_index", sa.Integer(), nullable=False, server_default="0")
    )
    _create_idx_if_missing("ix_broker_orders_basket_id", "broker_orders", ["basket_id"])

    _add_col_if_missing("positions", sa.Column("basket_id", sa.Uuid(as_uuid=True), nullable=True))
    _add_col_if_missing("positions", sa.Column("underlying_name", sa.String(length=64), nullable=True))
    _add_col_if_missing("positions", sa.Column("highest_favorable_price", sa.Numeric(14, 4), nullable=True))
    _add_col_if_missing("positions", sa.Column("trailing_sl_pct", sa.Numeric(10, 4), nullable=True))
    _add_col_if_missing(
        "positions",
        sa.Column("breakeven_triggered", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    _create_idx_if_missing("ix_positions_basket_id", "positions", ["basket_id"])

    bind = op.get_bind()
    if "historical_datasets" not in sa.inspect(bind).get_table_names():
        op.create_table(
            "historical_datasets",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=True),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("underlying_name", sa.String(length=64), nullable=False),
            sa.Column("data_source", sa.String(length=64), nullable=False),
            sa.Column("dataset_version", sa.String(length=64), nullable=False),
            sa.Column("start_date", sa.Date(), nullable=False),
            sa.Column("end_date", sa.Date(), nullable=False),
            sa.Column("lot_size", sa.Integer(), nullable=False),
            sa.Column("row_count", sa.Integer(), nullable=False),
            sa.Column("csv_payload", sa.Text(), nullable=False),
            sa.Column("metadata_payload", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
        _create_idx_if_missing("ix_historical_datasets_user_id", "historical_datasets", ["user_id"])
        _create_idx_if_missing("ix_historical_datasets_underlying", "historical_datasets", ["underlying_name"])


def downgrade() -> None:
    bind = op.get_bind()
    if "historical_datasets" in sa.inspect(bind).get_table_names():
        _drop_idx_if_exists("ix_historical_datasets_underlying", "historical_datasets")
        _drop_idx_if_exists("ix_historical_datasets_user_id", "historical_datasets")
        op.drop_table("historical_datasets")

    _drop_idx_if_exists("ix_positions_basket_id", "positions")
    _drop_cols_if_exist(
        "positions",
        ["breakeven_triggered", "trailing_sl_pct", "highest_favorable_price", "underlying_name", "basket_id"],
    )

    _drop_idx_if_exists("ix_broker_orders_basket_id", "broker_orders")
    _drop_cols_if_exist("broker_orders", ["leg_index", "basket_id"])

    _drop_cols_if_exist("trade_proposals", ["trailing_sl_pct", "is_multi_leg"])

    _drop_idx_if_exists("ix_paper_positions_basket_id", "paper_positions")
    _drop_cols_if_exist(
        "paper_positions",
        [
            "reserved_margin_inr",
            "breakeven_triggered",
            "trailing_sl_pct",
            "highest_favorable_price",
            "strategy_code",
            "underlying_name",
            "basket_id",
        ],
    )

    _drop_idx_if_exists("ix_paper_orders_basket_id", "paper_orders")
    _drop_cols_if_exist("paper_orders", ["leg_index", "basket_id"])
