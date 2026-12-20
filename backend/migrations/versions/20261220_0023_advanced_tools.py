"""Advanced tools persistence: trade_reviews + regime_lab_snapshots.

Additive analytics stores for the AI Trade Review Coach and the Regime Lab.
Nothing in the live trading path reads these tables; they exist so reviews
are cacheable and regime classifications can be joined to settled evidence
later. Defensive inspector guards follow the 0021 style.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261220_0023"
down_revision = "20261220_0022"
branch_labels = None
depends_on = None


def _json_type() -> sa.types.TypeEngine:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        return postgresql.JSONB()
    return sa.JSON()


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    json_type = _json_type()

    if "trade_reviews" not in tables:
        op.create_table(
            "trade_reviews",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("journal_id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("status", sa.String(32), nullable=False, server_default="DEGRADED"),
            sa.Column("metrics", json_type, nullable=False),
            sa.Column("tags", json_type, nullable=False),
            sa.Column("narrative", sa.Text(), nullable=True),
            sa.Column("next_action", sa.Text(), nullable=True),
            sa.Column("grounding_status", sa.String(32), nullable=False, server_default="NOT_CHECKED"),
            sa.Column("model_id", sa.String(128), nullable=True),
            sa.Column("prompt_version", sa.String(32), nullable=False, server_default="coach-v1"),
            sa.Column("generated_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["journal_id"], ["trade_journal.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("journal_id", name="uq_trade_reviews_journal_id"),
        )
        op.create_index("ix_trade_reviews_journal_id", "trade_reviews", ["journal_id"])
        op.create_index("ix_trade_reviews_user_id", "trade_reviews", ["user_id"])
        op.create_index("ix_trade_reviews_user_created", "trade_reviews", ["user_id", "created_at"])

    if "regime_lab_snapshots" not in tables:
        op.create_table(
            "regime_lab_snapshots",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("underlying_name", sa.String(64), nullable=False),
            sa.Column("snapshot_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("timeframe", sa.String(16), nullable=False, server_default="5m"),
            sa.Column("lab_regime", sa.String(32), nullable=False),
            sa.Column("platform_regime", sa.String(32), nullable=False, server_default="INSUFFICIENT_DATA"),
            sa.Column("bias", sa.String(16), nullable=False, server_default="NEUTRAL"),
            sa.Column("probabilities", json_type, nullable=False),
            sa.Column("inputs", json_type, nullable=False),
            sa.Column("drivers", json_type, nullable=False),
            sa.Column("model_version", sa.String(32), nullable=False, server_default="regime-lab-v1"),
            sa.Column("source", sa.String(32), nullable=False, server_default="API"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_regime_lab_snapshots_underlying_name", "regime_lab_snapshots", ["underlying_name"])
        op.create_index("ix_regime_lab_underlying_ts", "regime_lab_snapshots", ["underlying_name", "snapshot_ts"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "regime_lab_snapshots" in tables:
        op.drop_table("regime_lab_snapshots")
    if "trade_reviews" in tables:
        op.drop_table("trade_reviews")
