"""Telegram alerts hardening: delivery outbox + one-time action tokens."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261219_0019"
down_revision = "20261219_0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "notification_deliveries" not in tables:
        op.create_table(
            "notification_deliveries",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
            sa.Column(
                "event_id",
                sa.Uuid(as_uuid=True),
                sa.ForeignKey("notification_events.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("channel", sa.String(32), nullable=False, server_default="telegram"),
            sa.Column("status", sa.String(16), nullable=False, server_default="PENDING"),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("provider_message_id", sa.String(64), nullable=True),
            sa.Column("repeat_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("event_id", "channel", name="uq_notification_delivery_event_channel"),
        )
        op.create_index("ix_notification_deliveries_event_id", "notification_deliveries", ["event_id"])
        op.create_index(
            "ix_notification_delivery_status_due",
            "notification_deliveries",
            ["status", "next_attempt_at"],
        )

    if "telegram_action_tokens" not in tables:
        op.create_table(
            "telegram_action_tokens",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("action", sa.String(128), nullable=False),
            sa.Column(
                "user_id",
                sa.Uuid(as_uuid=True),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_telegram_action_token_hash", "telegram_action_tokens", ["token_hash"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "telegram_action_tokens" in tables:
        op.drop_table("telegram_action_tokens")
    if "notification_deliveries" in tables:
        op.drop_table("notification_deliveries")
