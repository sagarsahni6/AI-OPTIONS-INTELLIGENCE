from __future__ import annotations

import asyncio

from sqlalchemy import select

from app.brokers.factory import get_broker_adapter
from app.core.config import get_settings
from app.core.locks import mark_worker_monitor_active
from app.core.market_session import get_nse_market_status
from app.database.session import get_session_factory
from app.models.user import User
from app.paper_trading.engine import PaperTradingEngine
from workers.celery_app import celery_app


async def _monitor_all_paper_accounts() -> int:
    await mark_worker_monitor_active("celery-paper-monitor", ttl_seconds=30)
    mkt = get_nse_market_status()
    if get_settings().environment != "test" and not mkt.monitors_active:
        return 0
    engine = PaperTradingEngine(get_broker_adapter())
    session_factory = get_session_factory()
    closed_total = 0
    async with session_factory() as db:
        users = (await db.scalars(select(User).where(User.is_active.is_(True)))).all()
        for user in users:
            actions = await engine.monitor_open_positions(db, user_id=user.id)
            closed_total += len(actions)
    return closed_total


@celery_app.task(name="workers.paper.monitor_positions")
def monitor_paper_positions_task() -> dict[str, int]:
    closed = asyncio.run(_monitor_all_paper_accounts())
    return {"closed_positions": closed}
