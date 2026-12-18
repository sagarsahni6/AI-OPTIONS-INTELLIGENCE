"""Phase 4 schema additions: drawdown-ladder hysteresis & next-session risk-limit loosening state."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261218_0012"
down_revision = "20261218_0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    json_type = JSONB() if bind.dialect.name == "postgresql" else sa.JSON()

    if "risk_profiles" in tables:
        cols = {c["name"] for c in insp.get_columns("risk_profiles")}
        if "peak_equity_inr" not in cols:
            op.add_column(
                "risk_profiles",
                sa.Column("peak_equity_inr", sa.Numeric(18, 2), nullable=False, server_default="0.00"),
            )
        if "peak_drawdown_halved" not in cols:
            op.add_column(
                "risk_profiles",
                sa.Column("peak_drawdown_halved", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            )
        if "pending_risk_limits" not in cols:
            op.add_column(
                "risk_profiles",
                sa.Column("pending_risk_limits", json_type, nullable=True),
            )
        if "pending_limits_effective_date" not in cols:
            op.add_column(
                "risk_profiles",
                sa.Column("pending_limits_effective_date", sa.Date(), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "risk_profiles" in tables:
        cols = {c["name"] for c in insp.get_columns("risk_profiles")}
        drop_targets = [
            name
            for name in (
                "pending_limits_effective_date",
                "pending_risk_limits",
                "peak_drawdown_halved",
                "peak_equity_inr",
            )
            if name in cols
        ]
        if drop_targets:
            with op.batch_alter_table("risk_profiles") as batch_op:
                for col_name in drop_targets:
                    batch_op.drop_column(col_name)
