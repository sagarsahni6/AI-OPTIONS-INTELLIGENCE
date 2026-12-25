"""Remove user-facing TOTP MFA columns from users and user_sessions.

Angel One SmartAPI broker TOTP (encrypted_broker_credentials / ANGEL_TOTP_SECRET)
is unaffected and remains required for broker authentication.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261224_0025"
down_revision = "20261222_0024"
branch_labels = None
depends_on = None

_USER_MFA_COLS = (
    "mfa_enabled",
    "mfa_secret_encrypted",
    "mfa_last_counter",
    "mfa_last_session_id",
    "mfa_last_counter_at",
    "mfa_failed_attempts",
    "mfa_locked_until",
)
_SESSION_MFA_COLS = (
    "mfa_verified",
    "mfa_verified_at",
)


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "users" in tables:
        existing_user_cols = {c["name"] for c in insp.get_columns("users")}
        with op.batch_alter_table("users") as batch:
            for col in _USER_MFA_COLS:
                if col in existing_user_cols:
                    batch.drop_column(col)

    if "user_sessions" in tables:
        existing_sess_cols = {c["name"] for c in insp.get_columns("user_sessions")}
        with op.batch_alter_table("user_sessions") as batch:
            for col in _SESSION_MFA_COLS:
                if col in existing_sess_cols:
                    batch.drop_column(col)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "users" in tables:
        existing_user_cols = {c["name"] for c in insp.get_columns("users")}
        with op.batch_alter_table("users") as batch:
            if "mfa_enabled" not in existing_user_cols:
                batch.add_column(sa.Column("mfa_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
            if "mfa_secret_encrypted" not in existing_user_cols:
                batch.add_column(sa.Column("mfa_secret_encrypted", sa.Text(), nullable=True))
            if "mfa_last_counter" not in existing_user_cols:
                batch.add_column(sa.Column("mfa_last_counter", sa.BigInteger(), nullable=True))
            if "mfa_last_session_id" not in existing_user_cols:
                batch.add_column(sa.Column("mfa_last_session_id", sa.String(64), nullable=True))
            if "mfa_last_counter_at" not in existing_user_cols:
                batch.add_column(sa.Column("mfa_last_counter_at", sa.DateTime(timezone=True), nullable=True))
            if "mfa_failed_attempts" not in existing_user_cols:
                batch.add_column(sa.Column("mfa_failed_attempts", sa.Integer(), nullable=False, server_default="0"))
            if "mfa_locked_until" not in existing_user_cols:
                batch.add_column(sa.Column("mfa_locked_until", sa.DateTime(timezone=True), nullable=True))

    if "user_sessions" in tables:
        existing_sess_cols = {c["name"] for c in insp.get_columns("user_sessions")}
        with op.batch_alter_table("user_sessions") as batch:
            if "mfa_verified" not in existing_sess_cols:
                batch.add_column(sa.Column("mfa_verified", sa.Boolean(), nullable=False, server_default=sa.false()))
            if "mfa_verified_at" not in existing_sess_cols:
                batch.add_column(sa.Column("mfa_verified_at", sa.DateTime(timezone=True), nullable=True))
