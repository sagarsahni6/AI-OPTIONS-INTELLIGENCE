"""History-recorder hardening: quote-quality columns, build observability,
recording-gap ledger, uniqueness guards, Timescale compression/retention.

Covers recorder audit E1 (IV/bid-ask honesty columns), E3 (build timestamps
+ recording_gaps), E5 (unique constraints with pre-dedupe) and E7 (storage
lifecycle policies on PostgreSQL/Timescale; no-ops on SQLite).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261219_0018"
down_revision = "20261219_0017"
branch_labels = None
depends_on = None


def _columns(insp: sa.Inspector, table: str) -> set[str]:
    return {c["name"] for c in insp.get_columns(table)}


def _constraints(insp: sa.Inspector, table: str) -> set[str]:
    names = {c["name"] for c in insp.get_unique_constraints(table)}
    names |= {ix["name"] for ix in insp.get_indexes(table) if ix.get("unique")}
    return {n for n in names if n}


def _dedupe(bind: sa.Connection, table: str, key_cols: list[str]) -> None:
    """Delete duplicate rows keeping the earliest id per key (E5 pre-step)."""
    cols = ", ".join(key_cols)
    if bind.dialect.name == "postgresql":
        bind.execute(
            sa.text(
                f"DELETE FROM {table} a USING {table} b "  # noqa: S608 — hardcoded identifiers
                f"WHERE a.ctid > b.ctid AND "
                + " AND ".join(f"a.{c} = b.{c}" for c in key_cols)
            )
        )
    else:
        bind.execute(
            sa.text(
                f"DELETE FROM {table} WHERE rowid NOT IN "  # noqa: S608 — hardcoded identifiers
                f"(SELECT MIN(rowid) FROM {table} GROUP BY {cols})"
            )
        )


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    # --- E1/E3: new columns -------------------------------------------------
    if "option_contract_history" in tables:
        cols = _columns(insp, "option_contract_history")
        with op.batch_alter_table("option_contract_history") as batch:
            if "bid_qty" not in cols:
                batch.add_column(sa.Column("bid_qty", sa.BigInteger(), nullable=True))
            if "ask_qty" not in cols:
                batch.add_column(sa.Column("ask_qty", sa.BigInteger(), nullable=True))
            if "quote_ts_utc" not in cols:
                batch.add_column(sa.Column("quote_ts_utc", sa.DateTime(timezone=True), nullable=True))
            if "quote_age_ms" not in cols:
                batch.add_column(sa.Column("quote_age_ms", sa.BigInteger(), nullable=True))
            if "has_two_sided_quote" not in cols:
                batch.add_column(
                    sa.Column("has_two_sided_quote", sa.Boolean(), nullable=False, server_default=sa.text("false"))
                )
            if "volume_delta" not in cols:
                batch.add_column(sa.Column("volume_delta", sa.BigInteger(), nullable=True))
            if "provenance" not in cols:
                batch.add_column(sa.Column("provenance", sa.String(16), nullable=False, server_default="LIVE"))

    if "option_chain_snapshots" in tables:
        cols = _columns(insp, "option_chain_snapshots")
        with op.batch_alter_table("option_chain_snapshots") as batch:
            for name in ("build_started_ts", "build_finished_ts", "quotes_min_ts", "quotes_max_ts"):
                if name not in cols:
                    batch.add_column(sa.Column(name, sa.DateTime(timezone=True), nullable=True))

    # --- E3: recording-gap ledger -------------------------------------------
    if "recording_gaps" not in tables:
        op.create_table(
            "recording_gaps",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("underlying_name", sa.String(64), nullable=False),
            sa.Column("gap_start_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("gap_end_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("missing_minutes", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("reason", sa.String(64), nullable=False, server_default="MISSED_CYCLE"),
            sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("underlying_name", "gap_start_ts", name="uq_recording_gaps_underlying_start"),
        )
        op.create_index("ix_recording_gaps_underlying_ts", "recording_gaps", ["underlying_name", "gap_start_ts"])

    # --- E5: uniqueness guards (dedupe first so creation cannot fail) -------
    if "option_chain_snapshots" in tables and "uq_opt_chain_underlying_exp_ts" not in _constraints(
        insp, "option_chain_snapshots"
    ):
        _dedupe(bind, "option_chain_snapshots", ["underlying_name", "expiry_date", "snapshot_ts"])
        with op.batch_alter_table("option_chain_snapshots") as batch:
            batch.create_unique_constraint(
                "uq_opt_chain_underlying_exp_ts", ["underlying_name", "expiry_date", "snapshot_ts"]
            )

    if "option_contract_history" in tables and "uq_opt_history_contract_bar" not in _constraints(
        insp, "option_contract_history"
    ):
        _dedupe(
            bind,
            "option_contract_history",
            ["underlying_name", "expiry_date", "strike_price", "option_type", "timeframe", "bar_ts"],
        )
        with op.batch_alter_table("option_contract_history") as batch:
            batch.create_unique_constraint(
                "uq_opt_history_contract_bar",
                ["underlying_name", "expiry_date", "strike_price", "option_type", "timeframe", "bar_ts"],
            )

    if "greeks_snapshots" in tables and "uq_greeks_inst_ts" not in _constraints(insp, "greeks_snapshots"):
        _dedupe(bind, "greeks_snapshots", ["instrument_id", "snapshot_ts"])
        with op.batch_alter_table("greeks_snapshots") as batch:
            batch.create_unique_constraint("uq_greeks_inst_ts", ["instrument_id", "snapshot_ts"])

    # --- E7: Timescale storage lifecycle (PostgreSQL only, best-effort) -----
    if is_pg:
        has_timescale = bind.execute(
            sa.text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
        ).scalar()
        if has_timescale:
            for table, segment in (
                ("option_chain_snapshots", "underlying_name"),
                ("option_contract_history", "underlying_name"),
                ("greeks_snapshots", "instrument_id"),
            ):
                if table not in tables:
                    continue
                try:
                    bind.execute(
                        sa.text(
                            f"ALTER TABLE {table} SET (timescaledb.compress, "
                            f"timescaledb.compress_segmentby = '{segment}')"
                        )
                    )
                    bind.execute(
                        sa.text(
                            f"SELECT add_compression_policy('{table}', INTERVAL '7 days', if_not_exists => TRUE)"
                        )
                    )
                except Exception:
                    # Compression is an optimisation; never fail the migration.
                    bind.rollback()
            # Raw ticks/quotes already carry 90-day retention from 0001; add
            # the same guard for the derived market_quotes hypertable if absent.
            if "market_quotes" in tables:
                try:
                    bind.execute(
                        sa.text(
                            "SELECT add_retention_policy('market_quotes', INTERVAL '90 days', if_not_exists => TRUE)"
                        )
                    )
                except Exception:
                    bind.rollback()


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "greeks_snapshots" in tables and "uq_greeks_inst_ts" in _constraints(insp, "greeks_snapshots"):
        with op.batch_alter_table("greeks_snapshots") as batch:
            batch.drop_constraint("uq_greeks_inst_ts", type_="unique")

    if "option_contract_history" in tables:
        if "uq_opt_history_contract_bar" in _constraints(insp, "option_contract_history"):
            with op.batch_alter_table("option_contract_history") as batch:
                batch.drop_constraint("uq_opt_history_contract_bar", type_="unique")
        cols = _columns(insp, "option_contract_history")
        with op.batch_alter_table("option_contract_history") as batch:
            for name in (
                "bid_qty",
                "ask_qty",
                "quote_ts_utc",
                "quote_age_ms",
                "has_two_sided_quote",
                "volume_delta",
                "provenance",
            ):
                if name in cols:
                    batch.drop_column(name)

    if "option_chain_snapshots" in tables:
        if "uq_opt_chain_underlying_exp_ts" in _constraints(insp, "option_chain_snapshots"):
            with op.batch_alter_table("option_chain_snapshots") as batch:
                batch.drop_constraint("uq_opt_chain_underlying_exp_ts", type_="unique")
        cols = _columns(insp, "option_chain_snapshots")
        with op.batch_alter_table("option_chain_snapshots") as batch:
            for name in ("build_started_ts", "build_finished_ts", "quotes_min_ts", "quotes_max_ts"):
                if name in cols:
                    batch.drop_column(name)

    if "recording_gaps" in tables:
        op.drop_index("ix_recording_gaps_underlying_ts", table_name="recording_gaps")
        op.drop_table("recording_gaps")
