from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from app.brokers.angel_one.websocket import (
    DuplicateTickFilter,
    NormalizedTick,
    TickCandleAggregator,
    normalize_smartapi_tick,
)
from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db
from app.core.config import get_settings
from app.core.locks import release_lease, renew_lease, try_acquire_lease
from app.core.logging import configure_logging, get_logger
from app.core.market_session import get_nse_market_status
from app.core.time_utils import to_ist, utc_now
from app.database.redis_client import get_redis
from app.database.session import get_session_factory
from app.market_data.ingestion.service import INDEX_SYMBOLS, MarketDataService
from app.market_data.tick_store import AsyncTickBatchWriter, enforce_ws_token_budget
from app.models.market import Instrument

logger = get_logger(__name__)
WS_BROADCAST_CHANNEL = "ws:broadcast"


async def _publish_ws_event(redis: Any, channel: str, event_type: str, payload: dict[str, Any]) -> None:
    if redis is None:
        return
    await redis.publish(
        WS_BROADCAST_CHANNEL,
        json.dumps(
            {
                "channel": channel,
                "event_type": event_type,
                "payload": payload,
                "origin": f"market-stream:{os.getpid()}",
            },
            default=str,
        ),
    )


async def _start_smartapi_ws_feed(
    broker: Any,
    token_pairs: list[tuple[int, str]],
    loop: asyncio.AbstractEventLoop,
    tick_queue: asyncio.Queue[NormalizedTick],
    stop_event: threading.Event,
) -> threading.Thread | None:
    """Connect SmartWebSocketV2 in a daemon thread and forward normalized ticks into asyncio."""
    feed_token = getattr(broker, "_feed_token", None)
    jwt_token = getattr(broker, "_jwt_token", None)
    settings = getattr(broker, "settings", get_settings())
    if not (feed_token and jwt_token and settings.angel_api_key and settings.angel_client_id):
        return None

    try:
        from SmartApi.smartWebSocketV2 import SmartWebSocketV2  # type: ignore[import-untyped]
    except Exception as exc:  # noqa: BLE001 - worker loop must survive transient failures
        logger.warning("smartapi_ws_library_unavailable", error=str(exc))
        return None

    def _run_ws() -> None:
        backoff = 1.0
        while not stop_event.is_set():
            try:
                sws = SmartWebSocketV2(jwt_token, settings.angel_api_key, settings.angel_client_id, feed_token)

                def _on_data(_wsapp: Any, message: Any) -> None:
                    if isinstance(message, dict) and message.get("token"):
                        norm = normalize_smartapi_tick(message)
                        loop.call_soon_threadsafe(tick_queue.put_nowait, norm)

                def _on_open(_wsapp: Any, ws_client: Any = sws) -> None:
                    by_ex: dict[int, list[str]] = {}
                    for ex_type, tok in token_pairs:
                        by_ex.setdefault(ex_type, []).append(tok)
                    token_list = [{"exchangeType": ex_type, "tokens": toks} for ex_type, toks in by_ex.items()]
                    ws_client.subscribe("aioi-stream", 3, token_list)  # mode=3 (SnapQuote with 5-level depth + OI)

                def _on_error(_wsapp: Any, error: Any) -> None:
                    logger.warning("smartapi_ws_error", error=str(error))

                sws.on_open = _on_open
                sws.on_data = _on_data
                sws.on_error = _on_error
                sws.connect()
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001 - worker loop must survive transient failures
                logger.warning("smartapi_ws_reconnect_wait", error=str(exc), backoff_s=backoff)
            if not stop_event.is_set():
                stop_event.wait(backoff)
                backoff = min(30.0, backoff * 2.0)

    thread = threading.Thread(target=_run_ws, name="smartapi-ws-feed", daemon=True)
    thread.start()
    return thread


async def run_market_stream_loop(poll_interval_seconds: float = 2.0) -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    session_factory = get_session_factory()
    # H-20: prime vault credentials before first use (env-only otherwise).
    async with session_factory() as _prime_db:
        await prime_broker_credentials_from_db(_prime_db)
    broker = get_broker_adapter()
    await broker.authenticate()
    auth_date_ist = to_ist(utc_now()).date()
    svc = MarketDataService(broker)
    redis = await get_redis()

    dedup = DuplicateTickFilter()
    candle_agg_1m = TickCandleAggregator(timeframe_minutes=1)
    tick_writer = AsyncTickBatchWriter(
        max_batch_size=50,
        flush_interval_seconds=float(settings.tick_persist_flush_interval_seconds),
    )
    inst_id_by_token: dict[str, uuid.UUID] = {}
    loop = asyncio.get_running_loop()
    tick_queue: asyncio.Queue[NormalizedTick] = asyncio.Queue(maxsize=4096)
    stop_event = threading.Event()
    ws_thread: threading.Thread | None = None
    ws_lease_key = f"ws:session_lock:{settings.angel_client_id.strip()}"
    ws_lease_owner = f"worker-ws-{uuid.uuid4().hex[:8]}"
    holds_ws_lease = False

    async with session_factory() as db:
        synced = await svc.ensure_instruments_synced(db)
        indices = await svc.get_indices_quotes(db)
        raw_pairs: list[tuple[int, str]] = [(1, item["token"]) for item in indices]
        active_rows = (
            await db.scalars(
                select(Instrument)
                .where(Instrument.is_active.is_(True), Instrument.instrument_type.in_(["INDEX", "EQ", "OPTIDX"]))
                .limit(settings.ws_max_tokens_per_session)
            )
        ).all()
        seen_tokens = {tok for _, tok in raw_pairs}
        for row in active_rows:
            inst_id_by_token[row.token] = row.id
            if row.token not in seen_tokens:
                ex_code = {"NSE": 1, "NFO": 2, "BSE": 3, "BFO": 4}.get(row.exchange.upper(), 2)
                raw_pairs.append((ex_code, row.token))
                seen_tokens.add(row.token)
        token_pairs, dropped = enforce_ws_token_budget(raw_pairs, max_tokens=settings.ws_max_tokens_per_session)
        logger.info(
            "market_stream_instruments_ready",
            count=synced,
            ws_tokens=len(token_pairs),
            dropped=dropped,
            adapter=broker.adapter_name,
        )

    if broker.adapter_name == "angel_one" and token_pairs and get_nse_market_status().streaming_active:
        holds_ws_lease = await try_acquire_lease(ws_lease_key, ws_lease_owner, ttl_seconds=60)
        if holds_ws_lease:
            ws_thread = await _start_smartapi_ws_feed(broker, token_pairs, loop, tick_queue, stop_event)
        else:
            logger.info("worker_ws_skipped_session_lock_held", client_id=settings.angel_client_id.strip())

    async def _drain_live_ticks() -> None:
        while True:
            tick = await tick_queue.get()
            if not dedup.accept(tick):
                continue
            closed_bar = candle_agg_1m.ingest(tick)
            tick_writer.enqueue(tick)
            if tick_writer.should_flush():
                try:
                    async with session_factory() as flush_db:
                        await tick_writer.flush(flush_db, inst_id_by_token=inst_id_by_token, provenance="LIVE")
                except Exception as exc:  # noqa: BLE001 - worker loop must survive transient failures
                    logger.warning("worker_tick_persist_error", error=str(exc))
            tick_payload = {
                "exchange": tick.exchange,
                "token": tick.token,
                "ltp": str(tick.ltp),
                "bid_price": str(tick.bid_price) if tick.bid_price is not None else None,
                "ask_price": str(tick.ask_price) if tick.ask_price is not None else None,
                "volume": tick.volume,
                "open_interest": tick.open_interest,
                "quote_ts_utc": tick.exchange_ts_utc.isoformat(),
                "provenance": "LIVE",
            }
            if redis is not None:
                raw_json = json.dumps(tick_payload)
                await redis.set(f"quote:{tick.token}", raw_json, ex=60)
                await redis.xadd("market:ticks", {"token": tick.token, "data": raw_json}, maxlen=5000)
                await _publish_ws_event(redis, "market:quotes", "TICK_UPDATE", tick_payload)
                if closed_bar is not None:
                    await _publish_ws_event(
                        redis,
                        "market:quotes",
                        "CANDLE_CLOSED",
                        {
                            "token": tick.token,
                            "timeframe": "1m",
                            "candle_ts_utc": closed_bar.candle_ts_utc.isoformat(),
                            "open": str(closed_bar.open_price),
                            "high": str(closed_bar.high_price),
                            "low": str(closed_bar.low_price),
                            "close": str(closed_bar.close_price),
                            "volume": closed_bar.volume,
                        },
                    )

    drain_task = asyncio.create_task(_drain_live_ticks())
    try:
        while True:
            try:
                # H-20: IST day rollover -> re-prime, re-authenticate, and
                # restart the WS feed so it captures fresh tokens.
                today_ist = to_ist(utc_now()).date()
                if today_ist != auth_date_ist:
                    logger.info("market_stream_day_rollover_reauth", date_ist=today_ist.isoformat())
                    async with session_factory() as _prime_db:
                        await prime_broker_credentials_from_db(_prime_db)
                    broker = get_broker_adapter()
                    svc = MarketDataService(broker)
                    await broker.authenticate()
                    auth_date_ist = today_ist
                    if ws_thread is not None:
                        stop_event.set()
                        ws_thread = None
                    if holds_ws_lease:
                        await release_lease(ws_lease_key, ws_lease_owner)
                        holds_ws_lease = False
                if not get_nse_market_status().streaming_active:
                    if ws_thread is not None:
                        stop_event.set()
                        ws_thread = None
                    if holds_ws_lease:
                        await release_lease(ws_lease_key, ws_lease_owner)
                        holds_ws_lease = False
                    if tick_writer.pending_count() > 0:
                        async with session_factory() as flush_db:
                            await tick_writer.flush(flush_db, inst_id_by_token=inst_id_by_token, provenance="LIVE")
                    await asyncio.sleep(max(poll_interval_seconds, 10.0))
                    continue
                if broker.adapter_name == "angel_one" and token_pairs and ws_thread is None:
                    holds_ws_lease = await try_acquire_lease(ws_lease_key, ws_lease_owner, ttl_seconds=60)
                    if holds_ws_lease:
                        stop_event.clear()
                        ws_thread = await _start_smartapi_ws_feed(broker, token_pairs, loop, tick_queue, stop_event)
                elif ws_thread is not None and holds_ws_lease:
                    await renew_lease(ws_lease_key, ws_lease_owner, ttl_seconds=60)

                async with session_factory() as db:
                    indices = await svc.get_indices_quotes(db)
                    for item in indices:
                        if ws_thread is None:
                            norm = NormalizedTick(
                                exchange=item["exchange"],
                                token=item["token"],
                                ltp=Decimal(str(item["ltp"])),
                                volume=None,
                                open_interest=None,
                                bid_price=None,
                                ask_price=None,
                                exchange_ts_utc=item["quote_ts_utc"] or utc_now(),
                                sequence_no=None,
                            )
                            candle_agg_1m.ingest(norm)
                        if redis is not None:
                            payload = json.dumps(item, default=str)
                            await redis.set(f"quote:{item['token']}", payload, ex=60)
                            await redis.xadd(
                                "market:ticks",
                                {"token": item["token"], "symbol": item["underlying_name"], "data": payload},
                                maxlen=5000,
                            )
                            await _publish_ws_event(redis, "market:quotes", "INDEX_QUOTE", item)

                    # Also broadcast active NIFTY option chain summary for live subscribers
                    chain = await svc.get_option_chain_raw(db, "NIFTY")
                    if redis is not None:
                        await _publish_ws_event(
                            redis,
                            "market:options",
                            "CHAIN_PULSE",
                            {
                                "underlying_name": chain["underlying_name"],
                                "spot_price": str(chain["spot_price"]),
                                "atm_strike": str(chain["atm_strike"]),
                                "pcr_oi": str(chain["pcr_oi"]) if chain.get("pcr_oi") else None,
                                "provenance": chain["provenance"],
                            },
                        )
            except Exception as exc:  # noqa: BLE001 - worker loop must survive transient failures
                logger.warning("market_stream_poll_error", error=str(exc))
            await asyncio.sleep(poll_interval_seconds)
    finally:
        stop_event.set()
        if holds_ws_lease:
            await release_lease(ws_lease_key, ws_lease_owner)
        drain_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await drain_task


if __name__ == "__main__":
    logger.info("starting_market_stream_worker", indices=list(INDEX_SYMBOLS))
    asyncio.run(run_market_stream_loop())
