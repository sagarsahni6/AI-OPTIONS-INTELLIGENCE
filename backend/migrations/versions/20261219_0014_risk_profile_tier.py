"""Add selectable risk profile tier (STANDARD / SMALL_ACCOUNT).

Revision ID: 20261219_0014
Revises: 20261218_0013
Create Date: 2026-12-19
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261219_0014"
down_revision = "20261218_0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    columns = {col["name"] for col in sa.inspect(bind).get_columns("risk_profiles")}
    if "profile_tier" not in columns:
        op.add_column(
            "risk_profiles",
            sa.Column("profile_tier", sa.String(length=32), nullable=False, server_default="STANDARD"),
        )


def downgrade() -> None:
    with op.batch_alter_table("risk_profiles") as batch_op:
        batch_op.drop_column("profile_tier")
