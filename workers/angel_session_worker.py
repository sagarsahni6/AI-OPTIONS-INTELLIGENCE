"""Scheduled daily broker session lifecycle & scrip-master synchronization workers."""

from __future__ import annotations

import asyncio
from typing import Any

from app.audit.service import record_audit_log
from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.market_session import is_nse_trading_day, reload_holiday_calendar
from app.core.time_utils import to_ist, utc_now
from app.database.session import get_session_factory
from app.intel.service import reload_economic_calendar, sync_economic_events_calendar
from app.market_data.ingestion.service import MarketDataService

from workers.celery_app import celery_app

logger = get_logger(__name__)


async def _sync_scrip_master_daily() -> dict[str, Any]:
    reload_holiday_calendar()
    reload_economic_calendar()
    session_factory = get_session_factory()
    async with session_factory() as db:
        if get_settings().broker_adapter == "angel_one":
            await prime_broker_credentials_from_db(db)
        # H-20: fetch adapter after priming.
        broker = get_broker_adapter()
        svc = MarketDataService(broker)
        synced_count = await svc.sync_instruments(db)
        summary = dict(svc.last_sync_summary)
        cal_res = await sync_economic_events_calendar(db)
        await record_audit_log(
            db,
            action="SCRIP_MASTER_SYNCED",
            resource_type="instrument_master",
            actor_user_id=None,
            details={**summary, "economic_calendar": cal_res},
        )
        await db.commit()
    return {
        "status": "synced",
        "synced_count": synced_count,
        "deactivated_count": int(summary.get("deactivated_count", 0)),
        "lot_size_changes": summary.get("lot_size_changes", []),
        "economic_calendar": cal_res,
    }


async def _pre_open_angel_login() -> dict[str, Any]:
    today_ist = to_ist(utc_now()).date()
    if get_settings().environment != "test" and not is_nse_trading_day(today_ist):
        return {"status": "skipped_non_trading_day", "date_ist": today_ist.isoformat()}

    session_factory = get_session_factory()
    async with session_factory() as db:
        await prime_broker_credentials_from_db(db)
        # H-20: fetch adapter after priming.
        broker = get_broker_adapter()
        ok = False
        error_msg = ""
        try:
            ok = await broker.authenticate()
        except Exception as exc:  # noqa: BLE001 - worker loop must survive transient failures
            error_msg = str(exc)
            logger.warning("angel_pre_open_login_failed", error=error_msg)
        await record_audit_log(
            db,
            action="BROKER_PRE_OPEN_LOGIN",
            resource_type="broker_session",
            actor_user_id=None,
            details={
                "adapter": getattr(broker, "adapter_name", "unknown"),
                "authenticated": ok,
                "date_ist": today_ist.isoformat(),
                "error": error_msg,
            },
        )
        await db.commit()
    return {
        "status": "authenticated" if ok else "failed",
        "adapter": getattr(broker, "adapter_name", "unknown"),
        "date_ist": today_ist.isoformat(),
        "error": error_msg,
    }


async def _post_market_angel_logout() -> dict[str, Any]:
    today_ist = to_ist(utc_now()).date()
    broker = get_broker_adapter()
    ok = await broker.logout()
    session_factory = get_session_factory()
    async with session_factory() as db:
        await record_audit_log(
            db,
            action="BROKER_POST_MARKET_LOGOUT",
            resource_type="broker_session",
            actor_user_id=None,
            details={
                "adapter": getattr(broker, "adapter_name", "unknown"),
                "logged_out": ok,
                "date_ist": today_ist.isoformat(),
            },
        )
        await db.commit()
    return {
        "status": "logged_out" if ok else "error",
        "adapter": getattr(broker, "adapter_name", "unknown"),
        "date_ist": today_ist.isoformat(),
    }


@celery_app.task(name="workers.market.sync_scrip_master")
def sync_scrip_master_task() -> dict[str, Any]:
    return asyncio.run(_sync_scrip_master_daily())


@celery_app.task(name="workers.angel.pre_open_login")
def pre_open_angel_login_task() -> dict[str, Any]:
    return asyncio.run(_pre_open_angel_login())


@celery_app.task(name="workers.angel.post_market_logout")
def post_market_angel_logout_task() -> dict[str, Any]:
    return asyncio.run(_post_market_angel_logout())
