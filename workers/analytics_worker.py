from __future__ import annotations

import asyncio
from typing import Any

from app.analytics.service import AnalyticsService
from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.core.market_session import get_nse_market_status
from app.database.session import get_session_factory

from workers.celery_app import celery_app

logger = get_logger(__name__)


async def _refresh_analytics_cycle(instruments: list[str], timeframe: str) -> dict[str, Any]:
    mkt = get_nse_market_status()
    if get_settings().environment != "test" and not mkt.streaming_active:
        return {"refreshed": [], "skipped": "MARKET_CLOSED", "state": mkt.state}
    configure_logging()
    session_factory = get_session_factory()
    refreshed: list[dict[str, str]] = []

    async with session_factory() as db:
        # H-20: prime vault credentials before authenticating.
        await prime_broker_credentials_from_db(db)
        broker = get_broker_adapter()
        await broker.authenticate()
        svc = AnalyticsService(broker)
        for sym in instruments:
            try:
                regime, _ = await svc.get_market_regime(db, sym, timeframe=timeframe)
                await svc.get_enriched_option_chain(db, sym)
                refreshed.append({"symbol": sym, "regime": regime.regime, "bias": regime.bias})
            except Exception as exc:  # noqa: BLE001 - worker loop must survive transient failures
                logger.warning("analytics_worker_symbol_failed", symbol=sym, error=str(exc))

    return {"refreshed": refreshed}


@celery_app.task(name="workers.analytics.refresh_snapshots")
def refresh_analytics_snapshots_task(
    instruments: list[str] | None = None,
    timeframe: str = "5m",
) -> dict[str, Any]:
    targets = instruments or ["NIFTY", "BANKNIFTY", "FINNIFTY"]
    return asyncio.run(_refresh_analytics_cycle(targets, timeframe))
