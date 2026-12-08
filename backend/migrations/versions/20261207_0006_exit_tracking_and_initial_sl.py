"""Add initial_stop_loss_price and exit_reason to paper_positions and positions.

Revision ID: 20261207_0006
Revises: 20261204_0005
Create Date: 2026-12-07
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261207_0006"
down_revision = "20261204_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    for tbl in ("paper_positions", "positions"):
        if tbl not in tables:
            continue
        cols = {c["name"] for c in insp.get_columns(tbl)}
        if "initial_stop_loss_price" not in cols:
            op.add_column(tbl, sa.Column("initial_stop_loss_price", sa.Numeric(18, 4), nullable=True))
            op.execute(
                sa.text(
                    f"UPDATE {tbl} SET initial_stop_loss_price = stop_loss_price "  # noqa: S608
                    "WHERE initial_stop_loss_price IS NULL AND stop_loss_price IS NOT NULL"
                )
            )
        if "exit_reason" not in cols:
            op.add_column(tbl, sa.Column("exit_reason", sa.String(64), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    for tbl in ("positions", "paper_positions"):
        if tbl not in tables:
            continue
        cols = {c["name"] for c in insp.get_columns(tbl)}
        if "exit_reason" in cols:
            op.drop_column(tbl, "exit_reason")
        if "initial_stop_loss_price" in cols:
            op.drop_column(tbl, "initial_stop_loss_price")
