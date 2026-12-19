"""S2 schema additions: counterfactual shadow ledger + calibrator state tables."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261219_0016"
down_revision = "20261219_0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    json_type = JSONB() if bind.dialect.name == "postgresql" else sa.JSON()
    money = sa.Numeric(18, 4)
    metric = sa.Numeric(18, 6)

    if "shadow_candidates" not in tables:
        op.create_table(
            "shadow_candidates",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
            sa.Column(
                "user_id",
                sa.Uuid(as_uuid=True),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("candidate_ref", sa.String(64), nullable=False, server_default=""),
            sa.Column("source", sa.String(32), nullable=False, server_default="PAPER"),
            sa.Column("underlying_name", sa.String(64), nullable=False),
            sa.Column("strategy_code", sa.String(64), nullable=False),
            sa.Column("market_regime", sa.String(32), nullable=False, server_default="UNKNOWN"),
            sa.Column("direction", sa.String(16), nullable=False, server_default="NEUTRAL"),
            sa.Column("decision", sa.String(32), nullable=False),
            sa.Column("executed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("veto_reasons", json_type, nullable=False, server_default=sa.text("'[]'")),
            sa.Column("entry_rule_failures", json_type, nullable=False, server_default=sa.text("'[]'")),
            sa.Column("quality_score", metric, nullable=True),
            sa.Column("expected_value_inr", money, nullable=True),
            sa.Column("prob_of_profit_pct", metric, nullable=True),
            sa.Column("max_loss_per_lot_inr", money, nullable=True),
            sa.Column("max_profit_per_lot_inr", money, nullable=True),
            sa.Column("reward_to_risk", metric, nullable=True),
            sa.Column("suggested_lots", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("capital_inr", money, nullable=True),
            sa.Column("risk_pct", metric, nullable=True),
            sa.Column("spot_price", money, nullable=True),
            sa.Column("features", json_type, nullable=False, server_default=sa.text("'{}'")),
            sa.Column("legs", json_type, nullable=False, server_default=sa.text("'[]'")),
            sa.Column("stop_loss_price", money, nullable=True),
            sa.Column("target_price", money, nullable=True),
            sa.Column("holding_mode", sa.String(16), nullable=False, server_default="INTRADAY"),
            sa.Column("entry_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("status", sa.String(32), nullable=False, server_default="OPEN"),
            sa.Column("exit_reason", sa.String(64), nullable=True),
            sa.Column("exit_ts", sa.DateTime(timezone=True), nullable=True),
            sa.Column("gross_pnl_inr", money, nullable=True),
            sa.Column("charges_inr", money, nullable=True),
            sa.Column("slippage_inr", money, nullable=True),
            sa.Column("net_pnl_inr", money, nullable=True),
            sa.Column("r_multiple", metric, nullable=True),
            sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("settlement_marks", json_type, nullable=False, server_default=sa.text("'{}'")),
            sa.Column("mark_path", json_type, nullable=False, server_default=sa.text("'[]'")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_shadow_strategy_status", "shadow_candidates", ["strategy_code", "status"])
        op.create_index("ix_shadow_decision_status", "shadow_candidates", ["decision", "status"])
        op.create_index("ix_shadow_entry_ts", "shadow_candidates", ["entry_ts"])
        op.create_index("ix_shadow_user_entry", "shadow_candidates", ["user_id", "entry_ts"])
        op.create_index("ix_shadow_candidate_ref", "shadow_candidates", ["candidate_ref"])

    if "shadow_calibrator_states" not in tables:
        op.create_table(
            "shadow_calibrator_states",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("method", sa.String(32), nullable=False),
            sa.Column("params", json_type, nullable=False, server_default=sa.text("'{}'")),
            sa.Column("feature_names", json_type, nullable=False, server_default=sa.text("'[]'")),
            sa.Column("n_train", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("n_holdout", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("brier", metric, nullable=True),
            sa.Column("base_rate_brier", metric, nullable=True),
            sa.Column("brier_skill", metric, nullable=True),
            sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("trained_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_shadow_calibrator_active", "shadow_calibrator_states", ["active", "trained_at"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "shadow_calibrator_states" in tables:
        op.drop_table("shadow_calibrator_states")
    if "shadow_candidates" in tables:
        op.drop_table("shadow_candidates")
