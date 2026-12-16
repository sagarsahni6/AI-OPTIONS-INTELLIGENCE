"""Add delivery_signals and delivery_positions tables for Equity Delivery (CNC).

Revision ID: 20261215_0007
Revises: 20261207_0006
Create Date: 2026-12-15
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261215_0007"
down_revision = "20261207_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

    if "delivery_signals" not in tables:
        op.create_table(
            "delivery_signals",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("user_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("symbol", sa.String(32), nullable=False),
            sa.Column("trading_symbol", sa.String(64), nullable=False, server_default=""),
            sa.Column("exchange", sa.String(16), nullable=False, server_default="NSE"),
            sa.Column("symbol_token", sa.String(64), nullable=False, server_default=""),
            sa.Column("sector", sa.String(64), nullable=False, server_default="General"),
            sa.Column("horizon", sa.String(16), nullable=False),
            sa.Column("ai_score", sa.Numeric(18, 6), nullable=False),
            sa.Column("conviction", sa.String(16), nullable=False),
            sa.Column("data_provenance", sa.String(16), nullable=False, server_default="PAPER"),
            sa.Column("factor_breakdown", json_type, nullable=False),
            sa.Column("ai_thesis", json_type, nullable=False),
            sa.Column("entry_price", sa.Numeric(18, 4), nullable=False),
            sa.Column("stop_loss", sa.Numeric(18, 4), nullable=False),
            sa.Column("target_1", sa.Numeric(18, 4), nullable=False),
            sa.Column("target_2", sa.Numeric(18, 4), nullable=False),
            sa.Column("atr_14", sa.Numeric(18, 4), nullable=False, server_default="0"),
            sa.Column("suggested_qty", sa.Integer(), nullable=False),
            sa.Column("max_risk_inr", sa.Numeric(18, 4), nullable=False, server_default="0"),
            sa.Column("reward_risk_t1", sa.Numeric(18, 6), nullable=False, server_default="1.5"),
            sa.Column("reward_risk_t2", sa.Numeric(18, 6), nullable=False, server_default="3.0"),
            sa.Column("status", sa.String(16), nullable=False, server_default="PENDING"),
            sa.Column("rationale", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_delivery_signals_user_status", "delivery_signals", ["user_id", "status"])
        op.create_index("ix_delivery_signals_symbol", "delivery_signals", ["symbol"])

    if "delivery_positions" not in tables:
        op.create_table(
            "delivery_positions",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("user_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column(
                "signal_id",
                sa.Uuid(as_uuid=True),
                sa.ForeignKey("delivery_signals.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("symbol", sa.String(32), nullable=False),
            sa.Column("trading_symbol", sa.String(64), nullable=False, server_default=""),
            sa.Column("exchange", sa.String(16), nullable=False, server_default="NSE"),
            sa.Column("symbol_token", sa.String(64), nullable=False, server_default=""),
            sa.Column("sector", sa.String(64), nullable=False, server_default="General"),
            sa.Column("horizon", sa.String(16), nullable=False),
            sa.Column("mode", sa.String(16), nullable=False, server_default="PAPER"),
            sa.Column("product_type", sa.String(24), nullable=False, server_default="DELIVERY"),
            sa.Column("initial_qty", sa.Integer(), nullable=False),
            sa.Column("qty", sa.Integer(), nullable=False),
            sa.Column("avg_price", sa.Numeric(18, 4), nullable=False),
            sa.Column("current_price", sa.Numeric(18, 4), nullable=False),
            sa.Column("highest_price", sa.Numeric(18, 4), nullable=False),
            sa.Column("atr_14", sa.Numeric(18, 4), nullable=False, server_default="0"),
            sa.Column("initial_stop_loss", sa.Numeric(18, 4), nullable=False),
            sa.Column("stop_loss", sa.Numeric(18, 4), nullable=False),
            sa.Column("trailing_sl", sa.Numeric(18, 4), nullable=False),
            sa.Column("target_1", sa.Numeric(18, 4), nullable=False),
            sa.Column("target_2", sa.Numeric(18, 4), nullable=False),
            sa.Column("t1_hit", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("unrealized_pnl", sa.Numeric(18, 4), nullable=False, server_default="0"),
            sa.Column("realized_pnl", sa.Numeric(18, 4), nullable=False, server_default="0"),
            sa.Column("broker_order_id", sa.String(128), nullable=True),
            sa.Column("exit_order_id", sa.String(128), nullable=True),
            sa.Column("exit_reason", sa.String(64), nullable=True),
            sa.Column("status", sa.String(16), nullable=False, server_default="OPEN"),
            sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_delivery_positions_user_status", "delivery_positions", ["user_id", "status"])
        op.create_index("ix_delivery_positions_symbol", "delivery_positions", ["symbol"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "delivery_positions" in tables:
        op.drop_table("delivery_positions")
    if "delivery_signals" in tables:
        op.drop_table("delivery_signals")
