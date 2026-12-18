from __future__ import annotations

import asyncio

from sqlalchemy import select

from app.brokers.factory import get_broker_adapter
from app.core.config import get_settings
from app.core.locks import mark_worker_monitor_active
from app.core.market_session import get_nse_market_status
from app.database.session import get_session_factory
from app.execution.live_monitor import LivePositionMonitor
from app.models.user import User
from workers.celery_app import celery_app


async def _monitor_all_live_positions() -> dict[str, int]:
    await mark_worker_monitor_active("celery-live-monitor", ttl_seconds=30)
    mkt = get_nse_market_status()
    if get_settings().environment != "test" and not mkt.monitors_active:
        return {"checked_positions": 0, "exited_orders": 0}
    monitor = LivePositionMonitor(get_broker_adapter())
    session_factory = get_session_factory()
    checked = 0
    exited = 0
    async with session_factory() as db:
        users = (await db.scalars(select(User).where(User.is_active.is_(True)))).all()
        for user in users:
            res = await monitor.monitor_user_positions(db, user_id=user.id)
            checked += int(res["checked_positions"])
            exited += len(res["exited"])
    return {"checked_positions": checked, "exited_orders": exited}


@celery_app.task(name="workers.live.monitor_positions")
def monitor_live_positions_task() -> dict[str, int]:
    return asyncio.run(_monitor_all_live_positions())
