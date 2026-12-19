from __future__ import annotations

import asyncio

from sqlalchemy import select

from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db
from app.core.logging import configure_logging, get_logger
from app.database.session import get_session_factory
from app.execution.reconciler import (
    reconcile_broker_positions,
    reconcile_orders_and_trades,
    reconcile_startup_state,
)
from app.models.user import User

logger = get_logger(__name__)


async def run_reconciliation_loop(poll_interval_seconds: float = 5.0) -> None:
    configure_logging()
    broker = get_broker_adapter()
    session_factory = get_session_factory()

    try:
        async with session_factory() as db:
            startup_res = await reconcile_startup_state(db, broker=broker)
            logger.info("startup_reconciliation_complete", **startup_res)
    except Exception as exc:  # noqa: BLE001 - worker loop must survive transient failures
        logger.warning("startup_reconciliation_error", error=str(exc))

    cycle = 0
    while True:
        try:
            async with session_factory() as db:
                users = (await db.scalars(select(User).where(User.is_active.is_(True)))).all()
                run_pos_reconcile = cycle % 12 == 0
                for user in users:
                    # H-20: re-prime + re-fetch the adapter per user/cycle
                    # so credential rotations and day rollovers take effect.
                    await prime_broker_credentials_from_db(db, user_id=user.id)
                    broker = get_broker_adapter()
                    res = await reconcile_orders_and_trades(db, broker=broker, user_id=user.id)
                    if res["checked"] > 0:
                        logger.info("order_reconciliation_cycle", user_id=str(user.id), **res)
                    if run_pos_reconcile:
                        pres = await reconcile_broker_positions(db, broker=broker, user_id=user.id)
                        if (
                            pres["qty_mismatches"] > 0
                            or pres["missing_at_broker"] > 0
                            or pres["adopted"] > 0
                        ):
                            logger.warning("position_reconciliation_drift", user_id=str(user.id), **pres)
        except Exception as exc:  # noqa: BLE001 - worker loop must survive transient failures
            logger.warning("reconciliation_worker_error", error=str(exc))
        cycle += 1
        await asyncio.sleep(poll_interval_seconds)


if __name__ == "__main__":
    asyncio.run(run_reconciliation_loop())
