from __future__ import annotations

import asyncio
from typing import Any

from app.core.config import get_settings
from app.core.locks import try_acquire_lease
from app.core.market_session import get_nse_market_status
from app.notifications.scanner import DEFAULT_SCAN_WATCHLIST, run_trade_suggestion_scan

from workers.celery_app import celery_app


async def _run_scanner_cycle(instruments: list[str], timeframe: str) -> list[dict[str, Any]]:
    # M-21: overlapping beat executions must not double-scan.
    if not await try_acquire_lease("task:scanner", "celery-scanner", ttl_seconds=280):
        return []
    mkt = get_nse_market_status()
    if get_settings().environment != "test" and not mkt.scanner_active:
        return []
    out = await run_trade_suggestion_scan(instruments=instruments, timeframe=timeframe, force=False)
    return list(out.get("results") or [])


@celery_app.task(name="workers.scanner.scan_watchlist", queue="scanner")
def scan_watchlist_task(
    instruments: list[str] | None = None,
    timeframe: str = "5m",
) -> list[dict[str, Any]]:
    targets = instruments or list(DEFAULT_SCAN_WATCHLIST)
    return asyncio.run(_run_scanner_cycle(targets, timeframe))
