"""Institutional intel: participant-wise OI columns on fii_dii_snapshots."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261219_0017"
down_revision = "20261219_0016"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("fii_idx_fut_long_contracts", sa.BigInteger()),
    ("fii_idx_fut_short_contracts", sa.BigInteger()),
    ("fii_idx_fut_net_contracts", sa.BigInteger()),
    ("fii_idx_opt_net_bullish_contracts", sa.BigInteger()),
    ("participant_oi_source", sa.String(32)),
)


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "fii_dii_snapshots" not in set(insp.get_table_names()):
        return
    existing = {c["name"] for c in insp.get_columns("fii_dii_snapshots")}
    for name, col_type in _COLUMNS:
        if name not in existing:
            op.add_column("fii_dii_snapshots", sa.Column(name, col_type, nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "fii_dii_snapshots" not in set(insp.get_table_names()):
        return
    existing = {c["name"] for c in insp.get_columns("fii_dii_snapshots")}
    for name, _col_type in _COLUMNS:
        if name in existing:
            op.drop_column("fii_dii_snapshots", name)
