from __future__ import annotations

import asyncio
from typing import Any

from app.ai.orchestration.pipeline import MultiAgentOrchestrator
from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db
from app.database.session import get_session_factory

from workers.celery_app import celery_app


async def _run_analysis_task(instrument: str, timeframe: str) -> dict[str, Any]:
    session_factory = get_session_factory()
    async with session_factory() as db:
        # H-20: prime vault credentials before building the orchestrator.
        await prime_broker_credentials_from_db(db)
        orch = MultiAgentOrchestrator(broker=get_broker_adapter())
        return await orch.analyze_instrument(db, underlying=instrument, timeframe=timeframe, force=False)


@celery_app.task(name="workers.ai.analyze_instrument", queue="ai")
def analyze_instrument_task(instrument: str = "NIFTY", timeframe: str = "5m") -> dict[str, Any]:
    return asyncio.run(_run_analysis_task(instrument, timeframe))


async def _run_performance_review_task() -> dict[str, Any]:
    session_factory = get_session_factory()
    async with session_factory() as db:
        await prime_broker_credentials_from_db(db)
        orch = MultiAgentOrchestrator(broker=get_broker_adapter())
        return await orch.run_performance_review(db)


@celery_app.task(name="workers.ai.performance_review", queue="ai")
def performance_review_task() -> dict[str, Any]:
    return asyncio.run(_run_performance_review_task())
