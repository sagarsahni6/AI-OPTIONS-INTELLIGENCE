"""Equity Delivery advanced upgrade: trade plans, factor ledger, journal state.

Adds:
- ``delivery_trade_plans`` (trigger-based plans, Layer 3)
- ``delivery_factor_outcomes`` (factor precision ledger, Layer 2)
- universe/RS/regime/actionable context columns on ``delivery_signals``
- ladder/journal columns on ``delivery_positions`` (R unit, T2 state,
  sessions held, MAE/MFE, realized R, plan link, charges)

All additions are nullable or defaulted; legacy rows keep working and are
labelled WATCH_ONLY / UNAVAILABLE rather than backfilled with invented data.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261220_0022"
down_revision = "20261219_0021"
branch_labels = None
depends_on = None

JSONBType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _columns(bind, table: str) -> set[str]:
    insp = sa.inspect(bind)
    if table not in set(insp.get_table_names()):
        return set()
    return {col["name"] for col in insp.get_columns(table)}


def _tables(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def upgrade() -> None:
    bind = op.get_bind()
    tables = _tables(bind)

    if "delivery_trade_plans" not in tables:
        op.create_table(
            "delivery_trade_plans",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column(
                "signal_id",
                sa.Uuid(),
                sa.ForeignKey("delivery_signals.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("symbol", sa.String(32), nullable=False),
            sa.Column("sector", sa.String(64), nullable=False, server_default="General"),
            sa.Column("horizon", sa.String(16), nullable=False, server_default="SWING"),
            sa.Column("setup_type", sa.String(16), nullable=False, server_default="BREAKOUT"),
            sa.Column("universe_tier", sa.String(16), nullable=False, server_default="WATCH_ONLY"),
            sa.Column("status", sa.String(16), nullable=False, server_default="WAITING"),
            sa.Column("trigger_price", sa.Numeric(18, 4), nullable=False),
            sa.Column("entry_zone_low", sa.Numeric(18, 4), nullable=False),
            sa.Column("entry_zone_high", sa.Numeric(18, 4), nullable=False),
            sa.Column("no_chase_price", sa.Numeric(18, 4), nullable=False),
            sa.Column("stop_loss", sa.Numeric(18, 4), nullable=False),
            sa.Column("target_1", sa.Numeric(18, 4), nullable=False),
            sa.Column("target_2", sa.Numeric(18, 4), nullable=False),
            sa.Column("suggested_qty", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("risk_inr", sa.Numeric(18, 4), nullable=False, server_default="0"),
            sa.Column("r_unit", sa.Numeric(18, 4), nullable=False, server_default="0"),
            sa.Column("atr_14", sa.Numeric(18, 4), nullable=False, server_default="0"),
            sa.Column("rs_rank_pct", sa.Numeric(18, 6), nullable=True),
            sa.Column("regime_state", sa.String(16), nullable=False, server_default="UNAVAILABLE"),
            sa.Column("accumulation_flag", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("actionable", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("veto_reasons", JSONBType, nullable=False, server_default="[]"),
            sa.Column("valid_until", sa.Date(), nullable=True),
            sa.Column("sessions_waiting", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_session_date", sa.String(10), nullable=True),
            sa.Column(
                "position_id",
                sa.Uuid(),
                sa.ForeignKey("delivery_positions.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("status_reason", sa.Text(), nullable=False, server_default=""),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_delivery_trade_plans_user_status", "delivery_trade_plans", ["user_id", "status"])
        op.create_index("ix_delivery_trade_plans_symbol", "delivery_trade_plans", ["symbol"])

    if "delivery_factor_outcomes" not in tables:
        op.create_table(
            "delivery_factor_outcomes",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column(
                "position_id",
                sa.Uuid(),
                sa.ForeignKey("delivery_positions.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("symbol", sa.String(32), nullable=False),
            sa.Column("factor_name", sa.String(32), nullable=False),
            sa.Column("factor_score", sa.Numeric(18, 6), nullable=False),
            sa.Column("bucket", sa.String(16), nullable=False, server_default="MID"),
            sa.Column("r_multiple", sa.Numeric(18, 6), nullable=False),
            sa.Column("won", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("regime_state", sa.String(16), nullable=False, server_default=""),
            sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_delivery_factor_outcomes_user_factor",
            "delivery_factor_outcomes",
            ["user_id", "factor_name"],
        )
        op.create_index("ix_delivery_factor_outcomes_symbol", "delivery_factor_outcomes", ["symbol"])

    sig_cols = _columns(bind, "delivery_signals")
    if sig_cols:
        if "universe_tier" not in sig_cols:
            op.add_column(
                "delivery_signals",
                sa.Column("universe_tier", sa.String(16), nullable=False, server_default="WATCH_ONLY"),
            )
        if "rs_rank_pct" not in sig_cols:
            op.add_column("delivery_signals", sa.Column("rs_rank_pct", sa.Numeric(18, 6), nullable=True))
        if "regime_state" not in sig_cols:
            op.add_column(
                "delivery_signals",
                sa.Column("regime_state", sa.String(16), nullable=False, server_default="UNAVAILABLE"),
            )
        if "accumulation_flag" not in sig_cols:
            op.add_column(
                "delivery_signals",
                sa.Column("accumulation_flag", sa.Boolean(), nullable=False, server_default=sa.false()),
            )
        if "actionable" not in sig_cols:
            op.add_column(
                "delivery_signals",
                sa.Column("actionable", sa.Boolean(), nullable=False, server_default=sa.false()),
            )
        if "veto_reasons" not in sig_cols:
            op.add_column(
                "delivery_signals",
                sa.Column("veto_reasons", JSONBType, nullable=False, server_default="[]"),
            )
        if "plan_id" not in sig_cols:
            # Batch mode: SQLite cannot ADD COLUMN with a FK constraint
            # after a batch-mode downgrade recreated the table.
            with op.batch_alter_table("delivery_signals") as batch_op:
                batch_op.add_column(
                    sa.Column(
                        "plan_id",
                        sa.Uuid(),
                        sa.ForeignKey("delivery_trade_plans.id", ondelete="SET NULL"),
                        nullable=True,
                    ),
                )

    pos_cols = _columns(bind, "delivery_positions")
    if pos_cols:
        additions = [
            (
                "plan_id",
                sa.Column(
                    "plan_id", sa.Uuid(), sa.ForeignKey("delivery_trade_plans.id", ondelete="SET NULL"), nullable=True
                ),
            ),
            ("setup_type", sa.Column("setup_type", sa.String(16), nullable=False, server_default="")),
            ("r_unit", sa.Column("r_unit", sa.Numeric(18, 4), nullable=False, server_default="0")),
            ("t2_booked", sa.Column("t2_booked", sa.Boolean(), nullable=False, server_default=sa.false())),
            ("sessions_held", sa.Column("sessions_held", sa.Integer(), nullable=False, server_default="0")),
            ("last_session_date", sa.Column("last_session_date", sa.String(10), nullable=True)),
            ("mae_pct", sa.Column("mae_pct", sa.Numeric(18, 6), nullable=False, server_default="0")),
            ("mfe_pct", sa.Column("mfe_pct", sa.Numeric(18, 6), nullable=False, server_default="0")),
            ("realized_r", sa.Column("realized_r", sa.Numeric(18, 6), nullable=True)),
            ("plan_entry_price", sa.Column("plan_entry_price", sa.Numeric(18, 4), nullable=True)),
            (
                "add_on_of_id",
                sa.Column(
                    "add_on_of_id",
                    sa.Uuid(),
                    sa.ForeignKey("delivery_positions.id", ondelete="SET NULL"),
                    nullable=True,
                ),
            ),
            (
                "total_charges_inr",
                sa.Column("total_charges_inr", sa.Numeric(18, 4), nullable=False, server_default="0"),
            ),
        ]
        for name, col in additions:
            if name not in pos_cols:
                if col.foreign_keys:
                    # Batch mode: SQLite cannot ADD COLUMN with a FK
                    # constraint after a batch-mode downgrade recreated
                    # the table (downgrade -> upgrade round-trip).
                    with op.batch_alter_table("delivery_positions") as batch_op:
                        batch_op.add_column(col)
                else:
                    op.add_column("delivery_positions", col)


def downgrade() -> None:
    bind = op.get_bind()
    pos_cols = _columns(bind, "delivery_positions")
    # Batch mode: SQLite cannot DROP COLUMN on FK-bearing columns.
    with op.batch_alter_table("delivery_positions") as batch_op:
        for name in (
            "total_charges_inr",
            "add_on_of_id",
            "plan_entry_price",
            "realized_r",
            "mfe_pct",
            "mae_pct",
            "last_session_date",
            "sessions_held",
            "t2_booked",
            "r_unit",
            "setup_type",
            "plan_id",
        ):
            if name in pos_cols:
                batch_op.drop_column(name)

    sig_cols = _columns(bind, "delivery_signals")
    sig_drops = (
        "plan_id",
        "veto_reasons",
        "actionable",
        "accumulation_flag",
        "regime_state",
        "rs_rank_pct",
        "universe_tier",
    )
    with op.batch_alter_table("delivery_signals") as batch_op:
        for name in sig_drops:
            if name in sig_cols:
                batch_op.drop_column(name)

    tables = _tables(bind)
    if "delivery_factor_outcomes" in tables:
        op.drop_table("delivery_factor_outcomes")
    if "delivery_trade_plans" in tables:
        op.drop_table("delivery_trade_plans")
