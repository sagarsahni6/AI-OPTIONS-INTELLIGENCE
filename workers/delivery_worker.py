"""Celery CNC (equity delivery) monitor.

H-20: under Docker the in-process delivery monitor is disabled, so CNC
positions previously had no monitor at all. This task runs the same
EquityDeliveryService monitor on a 10s beat.
"""

from __future__ import annotations

import asyncio
import uuid

from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db
from app.core.config import get_settings
from app.core.locks import mark_delivery_worker_active, try_acquire_lease
from app.core.market_session import get_nse_market_status
from app.database.session import get_session_factory
from app.equity_delivery.service import EquityDeliveryService
from app.models.user import User
from sqlalchemy import select

from workers.celery_app import celery_app


async def _monitor_all_delivery_positions() -> dict[str, int]:
    owner = f"celery-delivery-monitor:{uuid.uuid4().hex[:8]}"
    if not await try_acquire_lease("task:delivery-monitor", owner, ttl_seconds=120):
        return {"checked": 0, "closed": 0, "skipped": 1}
    await mark_delivery_worker_active(owner, ttl_seconds=120)
    mkt = get_nse_market_status()
    if get_settings().environment != "test" and not mkt.monitors_active:
        return {"checked": 0, "closed": 0}
    session_factory = get_session_factory()
    checked = 0
    closed = 0
    async with session_factory() as db:
        users = (await db.scalars(select(User).where(User.is_active.is_(True)))).all()
        for user in users:
            await mark_delivery_worker_active(owner, ttl_seconds=120)
            await try_acquire_lease("task:delivery-monitor", owner, ttl_seconds=120)
            await prime_broker_credentials_from_db(db, user_id=user.id)
            svc = EquityDeliveryService(get_broker_adapter())
            res = await svc.monitor_open_positions(db, user_id=user.id)
            checked += int(res.get("checked") or 0)
            closed += len(res.get("closed") or [])
    return {"checked": checked, "closed": closed}


@celery_app.task(name="workers.delivery.monitor_positions")
def monitor_delivery_positions_task() -> dict[str, int]:
    return asyncio.run(_monitor_all_delivery_positions())
