"""Phase 5 schema additions: scaling ladder stages, auto-demotion metadata & live safety-review locks."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261218_0013"
down_revision = "20261218_0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "strategy_versions" in tables:
        cols = {c["name"] for c in insp.get_columns("strategy_versions")}
        if "scaling_stage" not in cols:
            op.add_column(
                "strategy_versions",
                sa.Column("scaling_stage", sa.String(32), nullable=False, server_default="PAPER_SHADOW"),
            )
        if "allowed_max_lots" not in cols:
            op.add_column(
                "strategy_versions",
                sa.Column("allowed_max_lots", sa.Integer(), nullable=False, server_default="0"),
            )
        if "stage_baseline_equity_inr" not in cols:
            op.add_column(
                "strategy_versions",
                sa.Column("stage_baseline_equity_inr", sa.Numeric(18, 2), nullable=False, server_default="0.00"),
            )
        if "stage_entered_at" not in cols:
            op.add_column(
                "strategy_versions",
                sa.Column("stage_entered_at", sa.DateTime(timezone=True), nullable=True),
            )
        if "demoted_at" not in cols:
            op.add_column(
                "strategy_versions",
                sa.Column("demoted_at", sa.DateTime(timezone=True), nullable=True),
            )
        if "demotion_reason" not in cols:
            op.add_column(
                "strategy_versions",
                sa.Column("demotion_reason", sa.Text(), nullable=True),
            )

    if "risk_profiles" in tables:
        cols = {c["name"] for c in insp.get_columns("risk_profiles")}
        if "live_safety_review_required" not in cols:
            op.add_column(
                "risk_profiles",
                sa.Column("live_safety_review_required", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            )
        if "live_safety_incident_reason" not in cols:
            op.add_column(
                "risk_profiles",
                sa.Column("live_safety_incident_reason", sa.Text(), nullable=True),
            )
        if "live_safety_incident_at" not in cols:
            op.add_column(
                "risk_profiles",
                sa.Column("live_safety_incident_at", sa.DateTime(timezone=True), nullable=True),
            )
        if "live_safety_reviewed_at" not in cols:
            op.add_column(
                "risk_profiles",
                sa.Column("live_safety_reviewed_at", sa.DateTime(timezone=True), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "risk_profiles" in tables:
        cols = {c["name"] for c in insp.get_columns("risk_profiles")}
        drop_rp = [
            n
            for n in (
                "live_safety_reviewed_at",
                "live_safety_incident_at",
                "live_safety_incident_reason",
                "live_safety_review_required",
            )
            if n in cols
        ]
        if drop_rp:
            with op.batch_alter_table("risk_profiles") as batch_op:
                for col_name in drop_rp:
                    batch_op.drop_column(col_name)

    if "strategy_versions" in tables:
        cols = {c["name"] for c in insp.get_columns("strategy_versions")}
        drop_sv = [
            n
            for n in (
                "demotion_reason",
                "demoted_at",
                "stage_entered_at",
                "stage_baseline_equity_inr",
                "allowed_max_lots",
                "scaling_stage",
            )
            if n in cols
        ]
        if drop_sv:
            with op.batch_alter_table("strategy_versions") as batch_op:
                for col_name in drop_sv:
                    batch_op.drop_column(col_name)
