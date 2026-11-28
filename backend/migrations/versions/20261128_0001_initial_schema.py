"""Initial AI Options Intelligence schema with TimescaleDB hypertables.

Revision ID: 20261128_0001
Revises:
Create Date: 2026-11-28
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

from app.database.base import Base
import app.models  # noqa: F401

revision = "20261128_0001"
down_revision = None
branch_labels = None
depends_on = None

HYPERTABLES = [
    ("market_ticks", "tick_ts", "7 days"),
    ("market_candles", "candle_ts", "30 days"),
    ("market_quotes", "quote_ts", "14 days"),
    ("option_chain_snapshots", "snapshot_ts", "30 days"),
    ("option_contract_history", "bar_ts", "90 days"),
    ("indicator_snapshots", "snapshot_ts", "30 days"),
    ("greeks_snapshots", "snapshot_ts", "30 days"),
]


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;"))

    Base.metadata.create_all(bind=bind)

    if bind.dialect.name == "postgresql":
        for table_name, time_col, chunk_interval in HYPERTABLES:
            bind.execute(
                text(
                    f"SELECT create_hypertable('{table_name}', '{time_col}', "
                    f"chunk_time_interval => INTERVAL '{chunk_interval}', if_not_exists => TRUE);"
                )
            )
        # Retention policies for high-volume tick/quote telemetry
        bind.execute(
            text(
                "SELECT add_retention_policy('market_ticks', INTERVAL '90 days', if_not_exists => TRUE);"
            )
        )
        bind.execute(
            text(
                "SELECT add_retention_policy('market_quotes', INTERVAL '90 days', if_not_exists => TRUE);"
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind)
