"""Nullable strategy_evaluations.expected_value for honest unavailable EV.

Revision ID: 20261219_0015
Revises: 20261219_0014
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261219_0015"
down_revision: str | None = "20261219_0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("strategy_evaluations") as batch_op:
        batch_op.alter_column("expected_value", existing_type=sa.Numeric(), nullable=True)


def downgrade() -> None:
    op.execute("UPDATE strategy_evaluations SET expected_value = 0 WHERE expected_value IS NULL")
    with op.batch_alter_table("strategy_evaluations") as batch_op:
        batch_op.alter_column("expected_value", existing_type=sa.Numeric(), nullable=False)
