"""Track 2D audit H2: persist IV provenance on Greeks snapshots.

Adds ``greeks_snapshots.iv_status`` so recorded Greeks carry whether the
IV behind them was measured from a two-sided market (VALID) or is absent
(NO_TWO_SIDED_QUOTE / solver statuses). Legacy rows default to UNKNOWN:
their fallback-IV Greeks cannot be distinguished retroactively.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261219_0021"
down_revision = "20261219_0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "greeks_snapshots" not in set(insp.get_table_names()):
        return
    columns = {col["name"] for col in insp.get_columns("greeks_snapshots")}
    if "iv_status" not in columns:
        op.add_column(
            "greeks_snapshots",
            sa.Column("iv_status", sa.String(32), nullable=False, server_default="UNKNOWN"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "greeks_snapshots" not in set(insp.get_table_names()):
        return
    columns = {col["name"] for col in insp.get_columns("greeks_snapshots")}
    if "iv_status" in columns:
        op.drop_column("greeks_snapshots", "iv_status")
