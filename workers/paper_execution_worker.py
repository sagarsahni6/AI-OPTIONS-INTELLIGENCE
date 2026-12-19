from __future__ import annotations

import asyncio
import uuid

from sqlalchemy import select

from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db
from app.core.config import get_settings
from app.core.locks import mark_worker_monitor_active, try_acquire_lease
from app.core.market_session import get_nse_market_status
from app.database.session import get_session_factory
from app.models.user import User
from app.paper_trading.engine import PaperTradingEngine
from workers.celery_app import celery_app


async def _monitor_all_paper_accounts() -> int:
    # M-21: one execution at a time across worker slots/processes.
    owner = f"celery-paper-monitor:{uuid.uuid4().hex[:8]}"
    if not await try_acquire_lease("task:paper-monitor", owner, ttl_seconds=120):
        return 0
    await mark_worker_monitor_active(owner, ttl_seconds=120)
    mkt = get_nse_market_status()
    if get_settings().environment != "test" and not mkt.monitors_active:
        return 0
    session_factory = get_session_factory()
    closed_total = 0
    async with session_factory() as db:
        users = (await db.scalars(select(User).where(User.is_active.is_(True)))).all()
        for user in users:
            await mark_worker_monitor_active(owner, ttl_seconds=120)
            await try_acquire_lease("task:paper-monitor", owner, ttl_seconds=120)
            # H-20: prime vault credentials so paper quotes use live data.
            await prime_broker_credentials_from_db(db, user_id=user.id)
            engine = PaperTradingEngine(get_broker_adapter())
            actions = await engine.monitor_open_positions(db, user_id=user.id)
            closed_total += len(actions)
    return closed_total


@celery_app.task(name="workers.paper.monitor_positions")
def monitor_paper_positions_task() -> dict[str, int]:
    closed = asyncio.run(_monitor_all_paper_accounts())
    return {"closed_positions": closed}
