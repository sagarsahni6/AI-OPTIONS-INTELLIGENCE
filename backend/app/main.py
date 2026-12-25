from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import re
import secrets
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import select

from app.ai.providers.provider_client import close_shared_llm_clients
from app.analytics.service import AnalyticsService
from app.api.v1.router import api_v1_router
from app.brokers.angel_one.client import AngelOneAdapter
from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db, reset_broker_adapter
from app.core.config import TradingMode, apply_runtime_overrides, get_settings
from app.core.exceptions import AppError
from app.core.locks import (
    acquire_sqlite_write_lock,
    is_delivery_worker_active,
    is_worker_monitor_active,
    renew_lease,
    try_acquire_lease,
)
from app.core.logging import configure_logging, correlation_id_ctx, get_logger, user_id_ctx
from app.core.market_session import get_nse_market_status
from app.core.security import SlidingWindowRateLimiter
from app.core.time_utils import utc_now
from app.database.redis_client import close_redis, get_redis, invalidate_redis
from app.database.session import get_engine, get_session_factory
from app.equity_delivery.service import EquityDeliveryService
from app.execution.live_monitor import LivePositionMonitor
from app.execution.reconciler import reconcile_startup_state
from app.intel.service import sync_nse_fii_dii
from app.market_data.ingestion.service import MarketDataService
from app.market_data.ingestion.streamer import live_streamer
from app.market_data.recorder import is_nse_market_hours, record_market_history_snapshot
from app.models.equity_delivery import DeliveryPosition, DeliverySignal
from app.models.paper import PaperAccount, PaperPosition
from app.models.user import SystemSetting, User
from app.monitoring.metrics import http_request_duration_seconds, http_requests_total
from app.notifications.scanner import run_trade_suggestion_scan
from app.paper_trading.auto_trader import manage_open_auto_positions
from app.paper_trading.engine import PaperTradingEngine
from app.websocket.hub import publish_ws_event, should_relay_ws_message, ws_hub
from app.websocket.hub import router as ws_router

logger = get_logger(__name__)
_fallback_limiter = SlidingWindowRateLimiter(redis_client=None)
# M-21: per-process owner id for in-process loop leader leases.
_PROCESS_OWNER = f"backend:{uuid.uuid4().hex[:12]}"


async def _relay_redis_ws_events() -> None:
    """Forward market/execution broadcasts published on Redis Pub/Sub to active WebSocket clients."""
    redis = await get_redis()
    if redis is None:
        return
    pubsub = redis.pubsub()
    await pubsub.subscribe("ws:broadcast")
    try:
        while True:
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if msg and isinstance(msg.get("data"), (str, bytes)):
                try:
                    data = json.loads(msg["data"])
                    # M-27: skip messages this process originated (already
                    # delivered locally by hub.broadcast); deliver foreign
                    # ones locally without re-publishing.
                    if not should_relay_ws_message(data):
                        continue
                    await ws_hub.broadcast_local(
                        str(data["channel"]),
                        str(data["event_type"]),
                        dict(data.get("payload") or {}),
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.05)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await pubsub.unsubscribe("ws:broadcast")
            await pubsub.close()
        raise


async def _inprocess_quotes_loop() -> None:
    """Broadcast live indices, watchlist equities, and active option chain updates over WebSocket."""
    session_factory = get_session_factory()
    loop_count = 0
    was_paused = False
    while True:
        try:
            mkt_status = get_nse_market_status()
            broker = get_broker_adapter()
            if not mkt_status.streaming_active:
                if isinstance(broker, AngelOneAdapter):
                    await live_streamer.pause_for_market_closed()
                if not was_paused:
                    was_paused = True
                    logger.info("inprocess_quotes_paused_market_closed", state=mkt_status.state)
                await asyncio.sleep(10.0)
                continue
            if was_paused:
                was_paused = False
                logger.info("inprocess_quotes_resumed", state=mkt_status.state)

            loop_count += 1
            broker = get_broker_adapter()
            if get_settings().inprocess_ws_streamer_enabled and isinstance(broker, AngelOneAdapter):
                await live_streamer.ensure_running(broker)
                # E10: keep near-ATM option contracts subscribed for tick bars.
                if loop_count % 150 == 1:
                    await live_streamer.refresh_option_subscriptions()

            # M-21: only the lease holder broadcasts quotes (multi-process safe).
            if not await try_acquire_lease("loop:quotes", _PROCESS_OWNER, ttl_seconds=5):
                await asyncio.sleep(2.0)
                continue

            need_quotes = ws_hub.has_subscribers("market:quotes")
            need_options = ws_hub.has_subscribers("market:options")
            # Even with 0 WS subscribers, refresh indices every 2nd tick (4s) to keep live freshness heartbeat warm
            if need_quotes or need_options or (loop_count % 2 == 0):
                async with session_factory() as db:
                    mkt = MarketDataService(broker)
                    if need_quotes or (loop_count % 2 == 0):
                        indices = await mkt.get_indices_quotes(db)
                        if need_quotes:
                            for q in indices:
                                await ws_hub.broadcast("market:quotes", "INDEX_QUOTE", q)

                    if need_quotes and (loop_count % 5 == 1):
                        from app.notifications.scanner import is_scan_in_progress

                        watchlist_items = await mkt.get_watchlist(db)
                        for item in watchlist_items:
                            if item.get("instrument_type") != "INDEX":
                                await ws_hub.broadcast("market:quotes", "QUOTE_UPDATE", item)
                        # Emit /market priority stocks (RELIANCE, TCS) and Equity Delivery symbols in
                        # one batched broker call instead of N sequential /quote/ calls on 0.9 req/s.
                        w_syms = {str(w.get("underlying_name", "")).upper() for w in watchlist_items}
                        del_syms = list(
                            (
                                await db.scalars(
                                    select(DeliveryPosition.symbol).where(DeliveryPosition.status == "OPEN")
                                )
                            ).all()
                        )
                        sig_syms = list(
                            (
                                await db.scalars(
                                    select(DeliverySignal.symbol).where(DeliverySignal.status == "PENDING").limit(15)
                                )
                            ).all()
                        )
                        extra_syms = [
                            s
                            for s in dict.fromkeys(["RELIANCE", "TCS", *del_syms, *sig_syms])
                            if s.upper() not in w_syms
                        ]
                        if extra_syms and not is_scan_in_progress():
                            with contextlib.suppress(Exception):
                                extra_quotes = await mkt.get_quotes_for_symbols(db, extra_syms)
                                for p_sym, pq in extra_quotes.items():
                                    await ws_hub.broadcast(
                                        "market:quotes",
                                        "QUOTE_UPDATE",
                                        {
                                            "trading_symbol": p_sym,
                                            "underlying_name": p_sym,
                                            "ltp": str(pq["ltp"]),
                                            "prev_close": (
                                                str(pq["prev_close"]) if pq.get("prev_close") is not None else None
                                            ),
                                            "quote_ts_utc": pq["quote_ts_utc"].isoformat(),
                                            "provenance": pq["provenance"],
                                        },
                                    )

                    if need_options and (loop_count % 5 == 1):
                        from app.notifications.scanner import is_scan_in_progress

                        if not is_scan_in_progress():
                            analytics = AnalyticsService(broker)
                            for underlying, exp_str in ws_hub.get_subscribed_option_targets()[:2]:
                                exp_dt: date | None = None
                                if exp_str:
                                    with contextlib.suppress(ValueError):
                                        exp_dt = date.fromisoformat(exp_str)
                                with contextlib.suppress(Exception):
                                    chain = await analytics.get_enriched_option_chain(
                                        db, underlying, expiry_date=exp_dt, include_term_structure=False
                                    )
                                    await ws_hub.broadcast("market:options", "OPTION_CHAIN_UPDATE", chain)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("inprocess_quotes_loop_error", error=str(exc))
        await asyncio.sleep(2.0)


async def _inprocess_position_monitor_loop() -> None:
    """Monitor paper/live SL, target, trailing SL, and emit real-time MTM position updates."""
    session_factory = get_session_factory()
    was_paused = False
    breach_event = live_streamer.get_breach_event()
    while True:
        try:
            settings = get_settings()
            if not settings.inprocess_monitors_enabled or await is_worker_monitor_active():
                await asyncio.sleep(10.0)
                continue
            mkt_status = get_nse_market_status()
            if not mkt_status.monitors_active:
                if not was_paused:
                    was_paused = True
                    logger.info("inprocess_monitor_paused_market_closed", state=mkt_status.state)
                await asyncio.sleep(10.0)
                continue
            if was_paused:
                was_paused = False
                logger.info("inprocess_monitor_resumed", state=mkt_status.state)

            # M-21: one backend process runs the monitor cycle at a time.
            if not await try_acquire_lease("loop:monitor", _PROCESS_OWNER, ttl_seconds=30):
                await asyncio.sleep(5.0)
                continue

            broker = get_broker_adapter()
            async with session_factory() as db:
                paper_eng = PaperTradingEngine(broker)
                delivery_svc = EquityDeliveryService(broker)
                live_mon = (
                    LivePositionMonitor(broker) if settings.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED else None
                )
                user_ids = list((await db.scalars(select(User.id).where(User.is_active.is_(True)))).all())
                active_triggers: dict[str, tuple[Any, Any]] = {}
                per_user_events: list[tuple[uuid.UUID, dict[str, Any]]] = []
                for uid in user_ids:
                    # M-21: keep the monitor leader lease alive across long cycles.
                    await renew_lease("loop:monitor", _PROCESS_OWNER, ttl_seconds=30)
                    u_paper_closed: list[dict[str, Any]] = []
                    u_live_closed: list[dict[str, Any]] = []
                    u_live_checked = 0
                    u_has_positions = False
                    u_paper_mtm: list[dict[str, Any]] = []
                    u_delivery_mtm: list[dict[str, Any]] = []

                    p_res = await paper_eng.monitor_open_positions(db, user_id=uid)
                    u_paper_closed.extend(p_res)
                    auto_closed = await manage_open_auto_positions(
                        db, broker=broker, user_id=uid, trigger_source="MONITOR"
                    )
                    u_paper_closed.extend(auto_closed)
                    if live_mon is not None:
                        res = await live_mon.monitor_user_positions(db, user_id=uid)
                        u_live_closed.extend(list(res.get("exited") or []))
                        u_live_checked += int(res.get("checked_positions") or 0)
                    # H-20: the Celery delivery monitor owns CNC monitoring
                    # when its heartbeat is live; avoid double-monitoring.
                    if await is_delivery_worker_active():
                        del_mon: dict[str, Any] = {"checked": 0, "closed": [], "mtm_updates": []}
                    else:
                        del_mon = await delivery_svc.monitor_open_positions(db, user_id=uid)
                    closed_rows = del_mon.get("closed")
                    if isinstance(closed_rows, list):
                        u_live_closed.extend(closed_rows)
                    mtm_rows = del_mon.get("mtm_updates")
                    if isinstance(mtm_rows, list):
                        u_delivery_mtm.extend(mtm_rows)
                    if del_mon.get("checked"):
                        u_has_positions = True
                    # Collect live PaperPosition MTM snapshots so UI updates instantly via WS
                    acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == uid))
                    if acc is not None:
                        open_paper_rows = (
                            await db.scalars(
                                select(PaperPosition).where(
                                    PaperPosition.paper_account_id == acc.id,
                                    PaperPosition.status == "OPEN",
                                )
                            )
                        ).all()
                        if open_paper_rows:
                            u_has_positions = True
                            for op in open_paper_rows:
                                if op.symbol_token and (op.stop_loss_price or op.target_price):
                                    is_buy = str(op.side).upper() == "BUY"
                                    active_triggers[op.symbol_token] = (
                                        op.stop_loss_price if is_buy else op.target_price,
                                        op.target_price if is_buy else op.stop_loss_price,
                                    )
                                u_paper_mtm.append(
                                    {
                                        "id": str(op.id),
                                        "trading_symbol": op.trading_symbol,
                                        "current_price": str(op.current_price),
                                        "unrealized_pnl_inr": str(op.unrealized_pnl_inr),
                                    }
                                )
                    open_del_rows = (
                        await db.scalars(
                            select(DeliveryPosition).where(
                                DeliveryPosition.user_id == uid,
                                DeliveryPosition.status == "OPEN",
                            )
                        )
                    ).all()
                    for dp in open_del_rows:
                        if dp.symbol_token:
                            active_triggers[dp.symbol_token] = (dp.trailing_sl, dp.target_2)

                    if u_paper_closed or u_live_closed or u_has_positions or u_live_checked > 0:
                        per_user_events.append(
                            (
                                uid,
                                {
                                    "paper_closed": u_paper_closed,
                                    "live_closed": u_live_closed,
                                    "paper_mtm": u_paper_mtm,
                                    "delivery_mtm": u_delivery_mtm,
                                    "mtm_refresh": True,
                                },
                            )
                        )
                live_streamer.set_position_triggers(active_triggers)
                async with acquire_sqlite_write_lock(db):
                    await db.commit()
                for uid, payload in per_user_events:
                    await publish_ws_event(
                        f"user:{uid}:positions",
                        "POSITIONS_MONITORED",
                        payload,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("inprocess_monitor_loop_error", error=str(exc))
        breach_event.clear()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(breach_event.wait(), timeout=2.0)


async def _inprocess_opportunity_scanner_loop() -> None:
    """Periodically scan watchlist for trade suggestions and emit real-time notifications."""
    await asyncio.sleep(15)
    last_state: str | None = None
    was_paused = False
    while True:
        try:
            mkt_status = get_nse_market_status()
            if mkt_status.state != last_state:
                last_state = mkt_status.state
                await ws_hub.broadcast("system:health", "MARKET_SESSION_CHANGED", mkt_status.to_dict())
            if not mkt_status.scanner_active:
                if not was_paused:
                    was_paused = True
                    logger.info("inprocess_scanner_paused_market_closed", state=mkt_status.state)
                await asyncio.sleep(15.0)
                continue
            if was_paused:
                was_paused = False
                logger.info("inprocess_scanner_resumed", state=mkt_status.state)

            # M-21: only the lease holder scans (multi-process safe).
            if not await try_acquire_lease("loop:scanner", _PROCESS_OWNER, ttl_seconds=200):
                await asyncio.sleep(180)
                continue
            out = await run_trade_suggestion_scan(timeframe="5m", force=False)
            await ws_hub.broadcast(
                "ai:status",
                "SCAN_COMPLETED",
                {
                    "scanned_count": len(out.get("scanned_instruments") or []),
                    "notifications_emitted": int(out.get("notifications_emitted") or 0),
                },
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("inprocess_scanner_loop_error", error=str(exc))
        await asyncio.sleep(180)


async def _inprocess_history_recorder_loop() -> None:
    """Capture 1m option-chain snapshots, Greeks history & volatility stats during NSE hours.

    Cycles are aligned to wall-clock minute boundaries (E3): the loop sleeps
    until the next boundary instead of sleeping a fixed interval after the
    build, so build latency no longer drifts the cadence and skips minutes.
    Each cycle also runs the recorder stall check (E8).
    """
    from app.market_data.recorder import check_recorder_stall, seconds_until_next_minute_boundary

    await asyncio.sleep(20)
    session_factory = get_session_factory()
    while True:
        try:
            if is_nse_market_hours() and get_nse_market_status().monitors_active:
                broker = get_broker_adapter()
                async with session_factory() as db:
                    await record_market_history_snapshot(db, broker, timeframe="1m")
                async with session_factory() as db:
                    await check_recorder_stall(db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("inprocess_history_recorder_error", error=str(exc))
        interval = max(15, int(get_settings().option_chain_record_interval_seconds))
        if interval == 60:
            await asyncio.sleep(seconds_until_next_minute_boundary())
        else:
            await asyncio.sleep(interval)


async def _inprocess_fii_dii_sync_loop() -> None:
    """Automatically pull official NSE FII/DII flows on startup and hourly thereafter.

    Also keeps the macro event calendar and expiry markers synced (startup
    + daily) so a fresh install has event protection without manual calls,
    and surfaces a stale-feed warning when sync health degrades.
    """
    from app.core.time_utils import to_ist, utc_now
    from app.intel.service import (
        get_fii_dii_sync_health,
        sync_economic_events_calendar,
        sync_nse_expiry_calendar,
    )

    await asyncio.sleep(5)
    session_factory = get_session_factory()
    last_calendar_sync_date: date | None = None
    while True:
        try:
            # M-21: only the lease holder syncs FII/DII + calendars.
            if not await try_acquire_lease("loop:fii", _PROCESS_OWNER, ttl_seconds=3500):
                await asyncio.sleep(3600)
                continue
            async with session_factory() as db:
                out = await sync_nse_fii_dii(db, overwrite_manual=False)
                if out.get("synced"):
                    logger.info(
                        "nse_fii_dii_auto_synced",
                        trade_date=out.get("trade_date"),
                        net_bias=out.get("net_bias"),
                        updated=out.get("updated"),
                        participant_oi_persisted=out.get("participant_oi_persisted"),
                    )
                health = get_fii_dii_sync_health()
                if int(health.get("consecutive_sync_failures") or 0) >= 3:
                    logger.warning(
                        "nse_fii_dii_sync_stale_alert",
                        consecutive_failures=health.get("consecutive_sync_failures"),
                        last_success=health.get("last_sync_success_at"),
                    )
                today_ist = to_ist(utc_now()).date()
                if last_calendar_sync_date != today_ist:
                    cal = await sync_economic_events_calendar(db)
                    exp = await sync_nse_expiry_calendar(db)
                    last_calendar_sync_date = today_ist
                    logger.info(
                        "intel_calendars_auto_synced",
                        calendar_added=cal.get("added"),
                        calendar_updated=cal.get("updated"),
                        generated_entries=cal.get("generated_entries"),
                        earnings_entries=cal.get("earnings_entries"),
                        expiries_added=exp.get("synced_expiries_added"),
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("inprocess_fii_dii_sync_error", error=str(exc))
        await asyncio.sleep(3600)


async def _inprocess_next_candle_loop() -> None:
    """Next-candle prediction cycle + nightly history-depth extension.

    Research telemetry only: predictions are generated/scored on candle
    boundaries during market hours and never feed execution.  The paced
    5m/15m backfill extension runs once per IST evening (~20:00) so
    training history accumulates without bursting Angel rate limits.
    """
    from datetime import time as _time

    from app.core.time_utils import to_ist, utc_now
    from app.market_data.backfill import extend_intraday_history_depth
    from app.market_data.next_candle import run_next_candle_cycle

    await asyncio.sleep(25)
    session_factory = get_session_factory()
    last_extension_date: date | None = None
    while True:
        try:
            if await try_acquire_lease("loop:next_candle", _PROCESS_OWNER, ttl_seconds=55):
                async with session_factory() as db:
                    await run_next_candle_cycle(db, get_broker_adapter())
            now_ist = to_ist(utc_now())
            if now_ist.time() >= _time(20, 0) and last_extension_date != now_ist.date():
                if await try_acquire_lease("loop:history_extension", _PROCESS_OWNER, ttl_seconds=3500):
                    last_extension_date = now_ist.date()
                    async with session_factory() as db:
                        out = await extend_intraday_history_depth(db, get_broker_adapter())
                    logger.info("history_extension_completed", total_inserted=out.get("total_inserted"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("inprocess_next_candle_loop_error", error=str(exc))
        await asyncio.sleep(30)


async def _inprocess_notification_alerts_loop() -> None:
    """Outbox dispatcher + approval sweeper + health/digest alert scheduler.

    Cadence: deliveries every ~2s, approval sweep every ~5s, health checks
    every ~60s, clock-based heartbeat/digest checks every ~30s. Every step
    is fail-soft — alerting must never take down the trading process.
    """
    from datetime import time as _time

    from app.core.market_session import is_nse_trading_day
    from app.core.time_utils import IST
    from app.notifications.digest import send_eod_digest, send_session_heartbeat, sweep_approvals
    from app.notifications.dispatcher import deliver_due, repeat_unacknowledged_criticals
    from app.notifications.health import (
        check_broker_health,
        check_margin_warnings,
        check_recorder_stall,
        check_settlement_backlog,
    )

    await asyncio.sleep(10)
    session_factory = get_session_factory()
    tick = 0
    while True:
        tick += 1
        try:
            # M-21: one process runs the notification tick at a time
            # (delivery rows are additionally CAS-claimed in the dispatcher).
            if not await try_acquire_lease("loop:notifications", _PROCESS_OWNER, ttl_seconds=8):
                await asyncio.sleep(2.0)
                continue
            async with session_factory() as db:
                await deliver_due(db)
                if tick % 3 == 0:  # ~6s
                    await sweep_approvals(db)
                    await repeat_unacknowledged_criticals(db)
                if tick % 30 == 0:  # ~60s
                    await check_broker_health(db)
                    await check_recorder_stall(db)
                    await check_settlement_backlog(db)
                    await check_margin_warnings(db)
                if tick % 15 == 0:  # ~30s clock checks
                    now_ist = utc_now().astimezone(IST)
                    if is_nse_trading_day(now_ist.date()):
                        if _time(9, 0) <= now_ist.time() < _time(9, 10):
                            await send_session_heartbeat(db)
                        if _time(15, 45) <= now_ist.time() < _time(16, 0):
                            await send_eod_digest(db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("inprocess_notification_alerts_error", error=str(exc))
        await asyncio.sleep(2.0)


async def _inprocess_predictor_loop() -> None:
    """Tomorrow Market Predictor: evening (~16:00 IST) + morning (~08:45 IST).

    Market-calendar aware via ``app.predictor.calendar`` (holidays and
    weekends target the next trading day). The evening run also settles
    scoring for closed sessions. Forecasts are informational only —
    display + Telegram, never wired into the scanner or risk engine.
    Idempotent per (target_date, kind), so repeat ticks are cheap no-ops
    and a late-starting process still produces the evening forecast.
    """
    from app.core.time_utils import IST
    from app.predictor.calendar import scheduler_kind_due
    from app.predictor.service import PredictorError, run_forecast

    await asyncio.sleep(25)
    session_factory = get_session_factory()
    while True:
        try:
            kind = scheduler_kind_due(utc_now().astimezone(IST))
            if kind is not None and await try_acquire_lease(
                "loop:predictor", _PROCESS_OWNER, ttl_seconds=55
            ):
                async with session_factory() as db:
                    try:
                        row = await run_forecast(db, kind=kind)
                        logger.info(
                            "inprocess_predictor_tick",
                            kind=kind,
                            target_date=row.target_date.isoformat(),
                        )
                    except PredictorError as exc:
                        # e.g. no recorded reference close yet — retry next tick.
                        logger.warning("inprocess_predictor_not_ready", kind=kind, error=str(exc))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("inprocess_predictor_error", error=str(exc))
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    logger.info(
        "application_starting",
        app_name=settings.app_name,
        environment=settings.environment,
        trading_mode=settings.trading_mode.value,
        live_execution_enabled=settings.live_execution_enabled,
    )
    get_engine()
    if settings.environment != "test":
        with contextlib.suppress(Exception):
            async with get_session_factory()() as db:
                await prime_broker_credentials_from_db(db)
                saved_mode = await db.scalar(
                    select(SystemSetting).where(SystemSetting.setting_key == "runtime_execution_mode")
                )
                if saved_mode and isinstance(saved_mode.setting_value, dict):
                    mode_val = saved_mode.setting_value
                    if mode_val.get("live_execution_enabled"):
                        logger.warning(
                            "persisted_live_execution_not_restored",
                            detail=(
                                "A persisted runtime_execution_mode row had live_execution_enabled=true. "
                                "Live execution is never re-armed at startup; re-enable it explicitly "
                                "through the password-confirmed mode switch after restart."
                            ),
                        )
                    try:
                        apply_runtime_overrides(
                            trading_mode=TradingMode(str(mode_val["trading_mode"]))
                            if mode_val.get("trading_mode")
                            else None,
                            broker_adapter=mode_val.get("broker_adapter"),
                            # Startup re-validation: live stays locked until an
                            # operator re-enables it with password confirmation.
                            live_execution_enabled=False,
                        )
                        reset_broker_adapter()
                    except Exception as exc:
                        logger.warning("persisted_mode_restore_failed", error=str(exc))
                saved_adv = await db.scalar(
                    select(SystemSetting).where(SystemSetting.setting_key == "advanced_integrations")
                )
                if saved_adv and isinstance(saved_adv.setting_value, dict):
                    adv_val = saved_adv.setting_value
                    apply_runtime_overrides(
                        telegram_enabled=adv_val.get("telegram_enabled"),
                        telegram_chat_id=adv_val.get("telegram_chat_id"),
                        smart_limit_chase_enabled=adv_val.get("smart_limit_chase_enabled"),
                        adaptive_learning_enabled=adv_val.get("adaptive_learning_enabled"),
                    )
                from app.notifications.secrets_store import restore_telegram_secrets

                await restore_telegram_secrets(db)
                saved_mkt = await db.scalar(
                    select(SystemSetting).where(SystemSetting.setting_key == "market_session_controls")
                )
                if saved_mkt and isinstance(saved_mkt.setting_value, dict):
                    mkt_val = saved_mkt.setting_value
                    raw_hols = mkt_val.get("custom_holidays") or []
                    apply_runtime_overrides(
                        after_hours_testing_override=bool(mkt_val.get("after_hours_testing_override", False)),
                        nse_custom_holidays=",".join(str(x) for x in raw_hols) if isinstance(raw_hols, list) else "",
                    )

                # L-16: LIVE mode at startup must re-pass the compliance
                # gate (modulo the startup live_execution lock, which an
                # operator re-arms via the password-confirmed mode switch). If no
                # active user passes, drop to PAPER with a CRITICAL event.
                if get_settings().trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED:
                    from app.audit.service import record_audit_log
                    from app.compliance.service import evaluate_live_compliance_gate
                    from app.models.risk import RiskEvent

                    live_ready = False
                    gate_blockers: list[str] = []
                    active_users = (await db.scalars(select(User).where(User.is_active.is_(True)))).all()
                    for _u in active_users:
                        _ok, _blockers, _rows = await evaluate_live_compliance_gate(db, _u.id)
                        _real_blockers = [b for b in _blockers if "LIVE_EXECUTION_ENABLED" not in b]
                        if not _real_blockers:
                            live_ready = True
                            break
                        gate_blockers = _real_blockers
                    if not live_ready:
                        apply_runtime_overrides(
                            trading_mode=TradingMode.PAPER,
                            live_execution_enabled=False,
                        )
                        reset_broker_adapter()
                        logger.critical(
                            "live_mode_dropped_at_startup",
                            blockers=gate_blockers,
                            detail="Startup compliance re-validation failed; mode dropped to PAPER",
                        )
                        db.add(
                            RiskEvent(
                                user_id=None,
                                event_type="LIVE_MODE_DROPPED_AT_STARTUP",
                                severity="CRITICAL",
                                message=(
                                    "LIVE mode dropped to PAPER at startup: compliance "
                                    f"re-validation failed ({'; '.join(gate_blockers) or 'no active user passes'})"
                                ),
                                metadata_payload={"blockers": gate_blockers},
                            )
                        )
                        await record_audit_log(
                            db,
                            action="LIVE_MODE_DROPPED_AT_STARTUP",
                            resource_type="system",
                            actor_user_id=None,
                            details={"blockers": gate_blockers},
                        )
                        async with acquire_sqlite_write_lock(db):
                            await db.commit()

    redis = await get_redis()
    bg_tasks: list[asyncio.Task[None]] = []
    if settings.environment != "test":
        active_broker = get_broker_adapter()
        try:
            async with get_session_factory()() as db:
                await reconcile_startup_state(db, broker=active_broker)
        except Exception as exc:
            logger.warning("startup_reconciliation_failed", error=str(exc))

        if (
            settings.inprocess_ws_streamer_enabled
            and isinstance(active_broker, AngelOneAdapter)
            and get_nse_market_status().streaming_active
        ):
            with contextlib.suppress(Exception):
                await live_streamer.start(active_broker)
        if redis is not None:
            bg_tasks.append(asyncio.create_task(_relay_redis_ws_events()))
        bg_tasks.append(asyncio.create_task(_inprocess_quotes_loop()))
        if settings.inprocess_monitors_enabled:
            bg_tasks.append(asyncio.create_task(_inprocess_position_monitor_loop()))
        if settings.inprocess_scanner_enabled:
            bg_tasks.append(asyncio.create_task(_inprocess_opportunity_scanner_loop()))
        bg_tasks.append(asyncio.create_task(_inprocess_history_recorder_loop()))
        bg_tasks.append(asyncio.create_task(_inprocess_fii_dii_sync_loop()))
        bg_tasks.append(asyncio.create_task(_inprocess_notification_alerts_loop()))
        bg_tasks.append(asyncio.create_task(_inprocess_next_candle_loop()))
        if settings.inprocess_predictor_enabled:
            bg_tasks.append(asyncio.create_task(_inprocess_predictor_loop()))
        # Register the Telegram webhook (with secret token) when configured so
        # inline buttons work without manual Bot API calls.
        with contextlib.suppress(Exception):
            from app.notifications.service import telegram_configured
            from app.notifications.telegram import TelegramNotificationChannel

            if telegram_configured() and (get_settings().telegram_webhook_url or "").strip():
                reg = await TelegramNotificationChannel().register_webhook()
                logger.info("telegram_webhook_registration", ok=reg.ok, error=reg.error)
            elif get_settings().telegram_enabled and not telegram_configured():
                logger.warning(
                    "telegram_enabled_but_unconfigured",
                    detail="telegram_enabled is true but bot token/chat id are missing; alerts will not be delivered",
                )
    yield
    # L-14: stop background loops first so nothing uses the broker/Redis
    # while they are being torn down; close Redis last.
    for t in bg_tasks:
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t
    await live_streamer.stop()
    if settings.environment != "test":
        active_broker = get_broker_adapter()
        with contextlib.suppress(Exception):
            await active_broker.logout()
        aclose_fn = getattr(active_broker, "aclose", None)
        if aclose_fn is not None:
            with contextlib.suppress(Exception):
                await aclose_fn()
    await close_shared_llm_clients()
    await close_redis()
    logger.info("application_stopped")


_METRIC_ID_SEGMENT = re.compile(r"^(?:[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}|[0-9a-fA-F]{16,}|\d+)$")


def _normalize_metric_path(path: str) -> str:
    """Collapse ID-like path segments so metric label cardinality stays bounded."""
    return "/".join("{id}" if _METRIC_ID_SEGMENT.match(seg) else seg for seg in path.split("/"))


def _metrics_authorized(request: Request, settings: Any) -> bool:
    """Gate /metrics: bearer token when configured, else direct private scrapes only.

    Prometheus scrapes backend:8000 directly on the internal Docker network,
    so a direct (no X-Forwarded-For) private/loopback source is allowed. Any
    request arriving through the public proxy carries X-Forwarded-For and is
    rejected; set METRICS_ACCESS_TOKEN to require a token everywhere instead.
    """
    token = (settings.metrics_access_token or "").strip()
    if token:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            presented = auth[7:].strip()
        else:
            presented = request.headers.get("x-metrics-token", "")
        return bool(presented) and secrets.compare_digest(presented, token)
    if settings.environment == "test":
        return True
    if request.headers.get("x-forwarded-for"):
        return False
    host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback


def create_app() -> FastAPI:
    settings = get_settings()
    docs_enabled = (
        settings.api_docs_enabled
        if settings.api_docs_enabled is not None
        else settings.environment not in {"staging", "production"}
    )
    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def security_observability_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        corr_id = request.headers.get("X-Correlation-ID") or str(uuid.uuid4())
        corr_token = correlation_id_ctx.set(corr_id)
        user_token = user_id_ctx.set(None)
        started = time.perf_counter()

        # Rate limiting (skip CORS preflights; restrict strict bucket to credential endpoints)
        is_auth_path = request.url.path.startswith("/api/v1/auth/")
        is_sensitive_auth = request.url.path in {
            "/api/v1/auth/login",
            "/api/v1/auth/refresh",
            "/api/v1/auth/bootstrap",
        } or bool(request.headers.get("x-confirm-password"))
        is_health_probe = request.url.path in {
            "/api/v1/system/health",
            "/api/v1/system/healthz",
            "/api/v1/system/readiness",
            "/health",
            "/ready",
        }
        if request.method != "OPTIONS" and settings.environment != "test" and not is_health_probe:
            client_ip = request.client.host if request.client else "unknown"
            limit = settings.auth_rate_limit_per_minute if is_sensitive_auth else settings.rate_limit_per_minute
            redis = await get_redis()
            limiter = SlidingWindowRateLimiter(redis_client=redis) if redis else _fallback_limiter
            try:
                allowed = await limiter.is_allowed(f"{client_ip}:{is_sensitive_auth}", limit=limit)
            except Exception:
                invalidate_redis()
                allowed = await _fallback_limiter.is_allowed(f"{client_ip}:{is_sensitive_auth}", limit=limit)
            if not allowed:
                correlation_id_ctx.reset(corr_token)
                user_id_ctx.reset(user_token)
                return JSONResponse(
                    status_code=429,
                    content={
                        "error": {
                            "code": "RATE_LIMITED",
                            "message": "Too many requests",
                            "correlation_id": corr_id,
                        }
                    },
                    headers={"X-Correlation-ID": corr_id},
                )

        try:
            response = await call_next(request)
        except Exception as exc:
            logger.exception("middleware_unhandled_exception", error_type=type(exc).__name__)
            response = JSONResponse(
                status_code=500,
                content={
                    "error": {
                        "code": "INTERNAL_SERVER_ERROR",
                        "message": "An unexpected internal error occurred.",
                        "correlation_id": corr_id,
                    }
                },
            )
        finally:
            elapsed = time.perf_counter() - started
            correlation_id_ctx.reset(corr_token)
            user_id_ctx.reset(user_token)

        response.headers["X-Correlation-ID"] = corr_id
        if not request.url.path.startswith(("/docs", "/redoc")):
            response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        if is_auth_path:
            response.headers["Cache-Control"] = "no-store"
        if settings.environment == "production":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        route = request.scope.get("route")
        path_label = getattr(route, "path", None) or _normalize_metric_path(request.url.path)
        http_requests_total.labels(request.method, path_label, str(response.status_code)).inc()
        http_request_duration_seconds.labels(request.method, path_label).observe(elapsed)
        return response

    # Register CORSMiddleware AFTER http middleware so CORS headers apply outermost even on 429/500 responses.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Correlation-ID", "X-CSRF-Token", "X-Confirm-Password"],
    )

    @app.exception_handler(AppError)
    async def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                    "correlation_id": correlation_id_ctx.get(),
                }
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled_exception", error_type=type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_SERVER_ERROR",
                    "message": "An unexpected internal error occurred.",
                    "correlation_id": correlation_id_ctx.get(),
                }
            },
        )

    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request) -> Response:
        if not _metrics_authorized(request, settings):
            return JSONResponse(
                status_code=403,
                content={"error": {"code": "METRICS_FORBIDDEN", "message": "Metrics are internal only"}},
            )
        return PlainTextResponse(generate_latest().decode("utf-8"), media_type=CONTENT_TYPE_LATEST)

    app.include_router(api_v1_router)
    app.include_router(ws_router)
    return app


app = create_app()
