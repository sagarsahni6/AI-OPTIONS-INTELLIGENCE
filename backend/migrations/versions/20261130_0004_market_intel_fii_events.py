"""Add FII/DII snapshots and manual macro/news market event entries.

Revision ID: 20261130_0004
Revises: 20261130_0003
Create Date: 2026-11-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261130_0004"
down_revision = "20261130_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "fii_dii_snapshots" not in tables:
        op.create_table(
            "fii_dii_snapshots",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("trade_date", sa.Date(), nullable=False),
            sa.Column("fii_net_cash_inr", sa.Numeric(14, 2), nullable=False),
            sa.Column("dii_net_cash_inr", sa.Numeric(14, 2), nullable=False),
            sa.Column("fii_index_fut_net_inr", sa.Numeric(14, 2), nullable=False),
            sa.Column("fii_index_opt_net_inr", sa.Numeric(14, 2), nullable=False),
            sa.Column("net_bias", sa.String(length=16), nullable=False),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("updated_by_user_id", sa.Uuid(as_uuid=True), nullable=True),
            sa.ForeignKeyConstraint(["updated_by_user_id"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("trade_date", name="uq_fii_dii_trade_date"),
        )
        op.create_index("ix_fii_dii_snapshots_trade_date", "fii_dii_snapshots", ["trade_date"])

    if "market_event_entries" not in tables:
        op.create_table(
            "market_event_entries",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("title", sa.String(length=160), nullable=False),
            sa.Column("category", sa.String(length=32), nullable=False),
            sa.Column("event_date", sa.Date(), nullable=False),
            sa.Column("start_time_ist", sa.String(length=8), nullable=True),
            sa.Column("end_time_ist", sa.String(length=8), nullable=True),
            sa.Column("impact_level", sa.String(length=16), nullable=False),
            sa.Column("block_new_trades", sa.Boolean(), nullable=False),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False),
            sa.Column("created_by_user_id", sa.Uuid(as_uuid=True), nullable=True),
            sa.Column("expires_at_utc", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_market_events_date_active",
            "market_event_entries",
            ["event_date", "is_active"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "market_event_entries" in tables:
        op.drop_index("ix_market_events_date_active", table_name="market_event_entries")
        op.drop_table("market_event_entries")
    if "fii_dii_snapshots" in tables:
        op.drop_index("ix_fii_dii_snapshots_trade_date", table_name="fii_dii_snapshots")
        op.drop_table("fii_dii_snapshots")
