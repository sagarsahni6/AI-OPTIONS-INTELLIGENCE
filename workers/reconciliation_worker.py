from __future__ import annotations

import asyncio

from sqlalchemy import select

from app.brokers.factory import get_broker_adapter
from app.core.logging import configure_logging, get_logger
from app.database.session import get_session_factory
from app.execution.reconciler import reconcile_orders_and_trades
from app.models.user import User

logger = get_logger(__name__)


async def run_reconciliation_loop(poll_interval_seconds: float = 5.0) -> None:
    configure_logging()
    broker = get_broker_adapter()
    session_factory = get_session_factory()

    while True:
        try:
            async with session_factory() as db:
                users = (await db.scalars(select(User).where(User.is_active.is_(True)))).all()
                for user in users:
                    res = await reconcile_orders_and_trades(db, broker=broker, user_id=user.id)
                    if res["checked"] > 0:
                        logger.info("order_reconciliation_cycle", user_id=str(user.id), **res)
        except Exception as exc:
            logger.warning("reconciliation_worker_error", error=str(exc))
        await asyncio.sleep(poll_interval_seconds)


if __name__ == "__main__":
    asyncio.run(run_reconciliation_loop())
