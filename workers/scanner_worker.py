from __future__ import annotations

import asyncio
from typing import Any

from app.ai.orchestration.pipeline import MultiAgentOrchestrator
from app.brokers.factory import get_broker_adapter
from app.database.session import get_session_factory
from workers.celery_app import celery_app


async def _run_scanner_cycle(instruments: list[str], timeframe: str) -> list[dict[str, Any]]:
    orch = MultiAgentOrchestrator(broker=get_broker_adapter())
    session_factory = get_session_factory()
    results: list[dict[str, Any]] = []
    async with session_factory() as db:
        for sym in instruments:
            results.append(await orch.analyze_instrument(db, underlying=sym, timeframe=timeframe, force=False))
    return results


@celery_app.task(name="workers.scanner.scan_watchlist", queue="scanner")
def scan_watchlist_task(
    instruments: list[str] | None = None,
    timeframe: str = "5m",
) -> list[dict[str, Any]]:
    targets = instruments or ["NIFTY", "BANKNIFTY", "FINNIFTY"]
    return asyncio.run(_run_scanner_cycle(targets, timeframe))
