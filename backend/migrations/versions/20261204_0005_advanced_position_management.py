"""Add partial scale-out and basket wing-roll tracking columns to paper_positions.

Revision ID: 20261204_0005
Revises: 20261130_0004
Create Date: 2026-12-04
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261204_0005"
down_revision = "20261130_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "paper_positions" not in set(insp.get_table_names()):
        return

    cols = {c["name"] for c in insp.get_columns("paper_positions")}
    if "initial_quantity" not in cols:
        op.add_column("paper_positions", sa.Column("initial_quantity", sa.Integer(), nullable=True))
    if "partial_exit_taken" not in cols:
        op.add_column(
            "paper_positions",
            sa.Column("partial_exit_taken", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        )
    if "adjustment_count" not in cols:
        op.add_column(
            "paper_positions",
            sa.Column("adjustment_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "paper_positions" not in set(insp.get_table_names()):
        return

    cols = {c["name"] for c in insp.get_columns("paper_positions")}
    if "adjustment_count" in cols:
        op.drop_column("paper_positions", "adjustment_count")
    if "partial_exit_taken" in cols:
        op.drop_column("paper_positions", "partial_exit_taken")
    if "initial_quantity" in cols:
        op.drop_column("paper_positions", "initial_quantity")
