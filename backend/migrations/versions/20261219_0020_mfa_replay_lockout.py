"""Track-1 auth hardening: TOTP replay counter + per-account MFA lockout (M-11/M-12)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261219_0020"
down_revision = "20261219_0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    cols = {c["name"] for c in insp.get_columns("users")}
    if "mfa_last_counter" not in cols:
        op.add_column("users", sa.Column("mfa_last_counter", sa.BigInteger(), nullable=True))
    if "mfa_last_session_id" not in cols:
        op.add_column("users", sa.Column("mfa_last_session_id", sa.String(64), nullable=True))
    if "mfa_last_counter_at" not in cols:
        op.add_column("users", sa.Column("mfa_last_counter_at", sa.DateTime(timezone=True), nullable=True))
    if "mfa_failed_attempts" not in cols:
        op.add_column(
            "users", sa.Column("mfa_failed_attempts", sa.Integer(), nullable=False, server_default="0")
        )
    if "mfa_locked_until" not in cols:
        op.add_column("users", sa.Column("mfa_locked_until", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    cols = {c["name"] for c in insp.get_columns("users")}
    for col in (
        "mfa_locked_until",
        "mfa_failed_attempts",
        "mfa_last_counter_at",
        "mfa_last_session_id",
        "mfa_last_counter",
    ):
        if col in cols:
            op.drop_column("users", col)
