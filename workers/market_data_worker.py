"""Market-data scheduled workers: 1-minute option chain capture and nightly candle backfill."""

from __future__ import annotations

import asyncio
from typing import Any

from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db
from app.core.config import get_settings
from app.core.market_session import get_nse_market_status
from app.database.session import get_session_factory
from app.market_data.backfill import (
    backfill_contract_history_gaps,
    backfill_historical_candles,
)
from app.market_data.recorder import is_nse_market_hours, record_market_history_snapshot
from app.market_data.storage_lifecycle import archive_old_chain_payloads

from workers.celery_app import celery_app


async def _record_1m_option_chain_task() -> dict[str, Any]:
    mkt = get_nse_market_status()
    if get_settings().environment != "test" and not (is_nse_market_hours() and mkt.monitors_active):
        return {"status": "skipped_market_closed", "contracts_saved": 0}
    session_factory = get_session_factory()
    async with session_factory() as db:
        if get_settings().broker_adapter == "angel_one":
            await prime_broker_credentials_from_db(db)
        # H-20: fetch the adapter AFTER priming so it carries vault creds.
        broker = get_broker_adapter()
        return await record_market_history_snapshot(db, broker, timeframe="1m")


@celery_app.task(name="workers.market.record_1m_option_chain")
def record_1m_option_chain_task() -> dict[str, Any]:
    return asyncio.run(_record_1m_option_chain_task())


async def _nightly_backfill_task() -> dict[str, Any]:
    session_factory = get_session_factory()
    async with session_factory() as db:
        if get_settings().broker_adapter == "angel_one":
            await prime_broker_credentials_from_db(db)
        # H-20: fetch the adapter AFTER priming so it carries vault creds.
        broker = get_broker_adapter()
        return await backfill_historical_candles(db, broker, timeframes=("1D", "5m"), lookback_days=30)


@celery_app.task(name="workers.market.nightly_backfill")
def nightly_backfill_task() -> dict[str, Any]:
    return asyncio.run(_nightly_backfill_task())


async def _contract_gap_backfill_task() -> dict[str, Any]:
    session_factory = get_session_factory()
    async with session_factory() as db:
        if get_settings().broker_adapter == "angel_one":
            await prime_broker_credentials_from_db(db)
        # H-20: fetch the adapter AFTER priming so it carries vault creds.
        broker = get_broker_adapter()
        return await backfill_contract_history_gaps(db, broker)


@celery_app.task(name="workers.market.contract_gap_backfill")
def contract_gap_backfill_task() -> dict[str, Any]:
    return asyncio.run(_contract_gap_backfill_task())


async def _recorder_archive_task() -> dict[str, Any]:
    session_factory = get_session_factory()
    async with session_factory() as db:
        return await archive_old_chain_payloads(db)


@celery_app.task(name="workers.market.recorder_archive")
def recorder_archive_task() -> dict[str, Any]:
    return asyncio.run(_recorder_archive_task())
