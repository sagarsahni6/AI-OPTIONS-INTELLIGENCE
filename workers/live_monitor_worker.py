from __future__ import annotations

import asyncio
import uuid

from sqlalchemy import select

from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db
from app.core.config import get_settings
from app.core.locks import mark_worker_monitor_active, try_acquire_lease
from app.core.market_session import get_nse_market_status
from app.database.session import get_session_factory
from app.execution.live_monitor import LivePositionMonitor
from app.models.user import User
from workers.celery_app import celery_app


async def _monitor_all_live_positions() -> dict[str, int]:
    # M-21: one execution at a time across worker slots/processes.
    owner = f"celery-live-monitor:{uuid.uuid4().hex[:8]}"
    if not await try_acquire_lease("task:live-monitor", owner, ttl_seconds=120):
        return {"checked_positions": 0, "exited_orders": 0, "skipped": 1}
    await mark_worker_monitor_active(owner, ttl_seconds=120)
    mkt = get_nse_market_status()
    if get_settings().environment != "test" and not mkt.monitors_active:
        return {"checked_positions": 0, "exited_orders": 0}
    session_factory = get_session_factory()
    checked = 0
    exited = 0
    async with session_factory() as db:
        users = (await db.scalars(select(User).where(User.is_active.is_(True)))).all()
        for user in users:
            # M-21: renew heartbeat/lease during long cycles.
            await mark_worker_monitor_active(owner, ttl_seconds=120)
            await try_acquire_lease("task:live-monitor", owner, ttl_seconds=120)
            # H-20: prime this user's vault credentials before monitoring.
            await prime_broker_credentials_from_db(db, user_id=user.id)
            monitor = LivePositionMonitor(get_broker_adapter())
            res = await monitor.monitor_user_positions(db, user_id=user.id)
            checked += int(res["checked_positions"])
            exited += len(res["exited"])
    return {"checked_positions": checked, "exited_orders": exited}


@celery_app.task(name="workers.live.monitor_positions")
def monitor_live_positions_task() -> dict[str, int]:
    return asyncio.run(_monitor_all_live_positions())
