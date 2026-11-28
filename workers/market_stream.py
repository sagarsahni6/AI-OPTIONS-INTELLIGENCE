from __future__ import annotations

import asyncio
import json

from app.brokers.factory import get_broker_adapter
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.database.redis_client import get_redis
from app.database.session import get_session_factory
from app.market_data.ingestion.service import INDEX_SYMBOLS, MarketDataService

logger = get_logger(__name__)


async def run_market_stream_loop(poll_interval_seconds: float = 2.0) -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    broker = get_broker_adapter(settings)
    await broker.authenticate()
    svc = MarketDataService(broker)
    session_factory = get_session_factory()

    async with session_factory() as db:
        synced = await svc.ensure_instruments_synced(db)
        logger.info("market_stream_instruments_ready", count=synced, adapter=broker.adapter_name)

    redis = await get_redis()
    while True:
        try:
            async with session_factory() as db:
                indices = await svc.get_indices_quotes(db)
                if redis is not None:
                    for item in indices:
                        payload = json.dumps(item, default=str)
                        await redis.set(f"quote:{item['token']}", payload, ex=60)
                        await redis.xadd(
                            "market:ticks",
                            {"token": item["token"], "symbol": item["underlying_name"], "data": payload},
                            maxlen=5000,
                        )
        except Exception as exc:
            logger.warning("market_stream_poll_error", error=str(exc))
        await asyncio.sleep(poll_interval_seconds)


if __name__ == "__main__":
    logger.info("starting_market_stream_worker", indices=list(INDEX_SYMBOLS))
    asyncio.run(run_market_stream_loop())
