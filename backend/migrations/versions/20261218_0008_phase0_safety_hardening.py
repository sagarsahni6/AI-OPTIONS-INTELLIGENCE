"""Phase 0 safety hardening: execution idempotency claims, order_purpose, sl_broker_order_id, mfa_verified_at.

Revision ID: 20261218_0008
Revises: 20261215_0007
Create Date: 2026-12-18
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261218_0008"
down_revision = "20261215_0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "execution_idempotency_claims" not in tables:
        op.create_table(
            "execution_idempotency_claims",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("idempotency_key", sa.String(128), unique=True, nullable=False),
            sa.Column("user_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column(
                "proposal_id",
                sa.Uuid(as_uuid=True),
                sa.ForeignKey("trade_proposals.id", ondelete="CASCADE"),
                unique=True,
                nullable=False,
            ),
            sa.Column(
                "approval_id",
                sa.Uuid(as_uuid=True),
                sa.ForeignKey("trade_approvals.id", ondelete="CASCADE"),
                unique=True,
                nullable=False,
            ),
            sa.Column("status", sa.String(32), nullable=False, server_default="CLAIMED"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_exec_claims_user_id", "execution_idempotency_claims", ["user_id"])

    if "broker_orders" in tables:
        cols = {c["name"] for c in insp.get_columns("broker_orders")}
        if "order_purpose" not in cols:
            op.add_column(
                "broker_orders",
                sa.Column("order_purpose", sa.String(24), nullable=False, server_default="ENTRY"),
            )

    if "positions" in tables:
        cols = {c["name"] for c in insp.get_columns("positions")}
        if "sl_broker_order_id" not in cols:
            op.add_column(
                "positions",
                sa.Column("sl_broker_order_id", sa.String(128), nullable=True),
            )

    if "user_sessions" in tables:
        cols = {c["name"] for c in insp.get_columns("user_sessions")}
        if "mfa_verified_at" not in cols:
            op.add_column(
                "user_sessions",
                sa.Column("mfa_verified_at", sa.DateTime(timezone=True), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "user_sessions" in tables:
        cols = {c["name"] for c in insp.get_columns("user_sessions")}
        if "mfa_verified_at" in cols:
            with op.batch_alter_table("user_sessions") as batch_op:
                batch_op.drop_column("mfa_verified_at")

    if "positions" in tables:
        cols = {c["name"] for c in insp.get_columns("positions")}
        if "sl_broker_order_id" in cols:
            with op.batch_alter_table("positions") as batch_op:
                batch_op.drop_column("sl_broker_order_id")

    if "broker_orders" in tables:
        cols = {c["name"] for c in insp.get_columns("broker_orders")}
        if "order_purpose" in cols:
            with op.batch_alter_table("broker_orders") as batch_op:
                batch_op.drop_column("order_purpose")

    if "execution_idempotency_claims" in tables:
        op.drop_table("execution_idempotency_claims")
