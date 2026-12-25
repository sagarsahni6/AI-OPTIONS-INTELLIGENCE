from __future__ import annotations

import asyncio
import threading
import time
import uuid
from decimal import Decimal
from typing import Any

from SmartApi.smartWebSocketV2 import SmartWebSocketV2
from sqlalchemy import select

from app.brokers.angel_one.client import AngelOneAdapter
from app.brokers.angel_one.websocket import (
    DuplicateTickFilter,
    TickCandleAggregator,
    normalize_smartapi_tick,
)
from app.brokers.base import BrokerCandle
from app.core.cache import shared_cache
from app.core.config import get_settings
from app.core.locks import (
    acquire_sqlite_write_lock,
    release_lease,
    renew_lease,
    try_acquire_lease,
)
from app.core.logging import get_logger
from app.core.time_utils import IST, to_utc, utc_now
from app.database.session import get_session_factory
from app.indicators.engine import aggregate_candles, compute_order_flow_imbalance
from app.market_data.ingestion.service import MarketDataService
from app.market_data.tick_store import AsyncTickBatchWriter, build_token_id_map, enforce_ws_token_budget
from app.models.market import Instrument
from app.websocket.hub import ws_hub

logger = get_logger(__name__)

_BROADCAST_MIN_INTERVAL_S = 0.35

_EXCHANGE_TO_SWS_TYPE: dict[str, int] = {
    "NSE": SmartWebSocketV2.NSE_CM,
    "NFO": SmartWebSocketV2.NSE_FO,
    "BSE": SmartWebSocketV2.BSE_CM,
    "BFO": SmartWebSocketV2.BSE_FO,
}


class AngelOneLiveStreamer:
    """In-process SmartWebSocketV2 tick consumer pushing live quotes to cache and UI clients."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._sws: SmartWebSocketV2 | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._dedup = DuplicateTickFilter()
        self._candles = TickCandleAggregator(timeframe_minutes=1)
        self._token_meta: dict[str, dict[str, str]] = {}
        self._subscribed_tokens: set[str] = set()
        self._last_broadcast_mono: dict[str, float] = {}
        self._last_cache_write_mono: dict[str, float] = {}
        self._last_global_ts_write_mono: float = 0.0
        self._position_triggers: dict[str, tuple[Decimal | None, Decimal | None]] = {}
        self._breach_event: asyncio.Event | None = None
        self._last_start_attempt_mono: float = 0.0
        self._start_lock = asyncio.Lock()
        self._connected = False
        self._disconnected_since_mono: float | None = None
        self._shutting_down = False
        self._ws_lease_key: str | None = None
        self._ws_lease_owner = f"inproc-ws-{uuid.uuid4().hex[:8]}"
        self._tick_writer = AsyncTickBatchWriter(
            max_batch_size=50,
            flush_interval_seconds=float(get_settings().tick_persist_flush_interval_seconds),
        )
        self._flush_lock: asyncio.Lock | None = None
        # E10: closed 1m tick bars for subscribed option contracts, drained
        # into OptionContractHistory by flush_pending_ticks.
        self._closed_option_bars: list[dict[str, Any]] = []
        self._last_option_refresh_mono: float = 0.0

    def get_breach_event(self) -> asyncio.Event:
        if self._breach_event is None:
            self._breach_event = asyncio.Event()
        return self._breach_event

    def set_position_triggers(self, triggers: dict[str, tuple[Decimal | None, Decimal | None]]) -> None:
        """Register active (sl_floor, tgt_ceil) thresholds per symbol_token for sub-second tick wakeups."""
        self._position_triggers = dict(triggers)

    def get_recent_candles(self, token: str, timeframe: str = "1m") -> list[BrokerCandle]:
        """Return live tick-aggregated candles for token in the requested timeframe."""
        bars_1m = self._candles.get_candles(token, include_forming=True)
        if not bars_1m or timeframe == "1m":
            return bars_1m
        if timeframe in {"3m", "5m", "15m", "30m", "60m"}:
            return aggregate_candles(bars_1m, timeframe)
        return []

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def ensure_running(self, broker: AngelOneAdapter) -> None:
        """Reconnect SmartWebSocketV2 if disconnected past restart cooldown."""
        if self._connected or self._shutting_down:
            if self._connected and self._ws_lease_key:
                await renew_lease(self._ws_lease_key, self._ws_lease_owner, ttl_seconds=60)
            return
        if self._thread is not None and self._thread.is_alive():
            # M-22: a live thread with a dead socket must not sit forever.
            # After a 30s grace period, tear it down and restart so fresh
            # tokens are captured (REST re-login rotates the feed token).
            now_mono = time.monotonic()
            if self._disconnected_since_mono is None:
                self._disconnected_since_mono = now_mono
                return
            if (now_mono - self._disconnected_since_mono) < 30.0:
                return
            if (now_mono - self._last_start_attempt_mono) < 30.0:
                return
            logger.warning("smartwebsocket_v2_restarting_dead_socket")
            await self.stop(shutdown=False)
            self._thread = None
            self._disconnected_since_mono = None
            await self.start(broker)
            return
        if (time.monotonic() - self._last_start_attempt_mono) < 30.0:
            return
        await self.start(broker)

    async def start(self, broker: AngelOneAdapter) -> None:
        async with self._start_lock:
            if self._connected or (self._thread is not None and self._thread.is_alive()):
                return
            self._last_start_attempt_mono = time.monotonic()
            await self._start_unlocked(broker)

    async def _start_unlocked(self, broker: AngelOneAdapter) -> None:
        settings = get_settings()
        if not all(
            [
                settings.angel_api_key.strip(),
                settings.angel_client_id.strip(),
                settings.angel_password.strip(),
                settings.angel_totp_secret.strip(),
            ]
        ):
            logger.info("angel_one_streamer_skipped_missing_creds")
            return

        client_id = settings.angel_client_id.strip()
        lease_key = f"ws:session_lock:{client_id}"
        acquired = await try_acquire_lease(lease_key, self._ws_lease_owner, ttl_seconds=60)
        if not acquired:
            logger.info("angel_one_streamer_skipped_session_lock_held", client_id=client_id)
            return
        self._ws_lease_key = lease_key

        self._loop = asyncio.get_running_loop()
        self._shutting_down = False
        self._stop_event.clear()

        try:
            async with get_session_factory()() as db:
                mkt = MarketDataService(broker)
                await mkt.ensure_instruments_synced(db)
                priority_rows = (
                    await db.scalars(
                        select(Instrument).where(
                            Instrument.underlying_name.in_(["NIFTY", "BANKNIFTY", "FINNIFTY", "RELIANCE", "TCS"]),
                            Instrument.instrument_type.in_(["INDEX", "EQ"]),
                            Instrument.is_active.is_(True),
                        )
                    )
                ).all()
                watchlist_rows = (
                    await db.scalars(
                        select(Instrument)
                        .where(
                            Instrument.instrument_type.in_(["INDEX", "EQ"]),
                            Instrument.is_eligible_fno.is_(True),
                            Instrument.is_active.is_(True),
                        )
                        .order_by(Instrument.instrument_type.desc(), Instrument.underlying_name)
                        .limit(25)
                    )
                ).all()

                from app.models.equity_delivery import DeliveryPosition, DeliverySignal
                from app.models.paper import PaperPosition

                paper_syms = list(
                    (await db.scalars(select(PaperPosition.trading_symbol).where(PaperPosition.status == "OPEN"))).all()
                )
                delivery_syms = list(
                    (
                        await db.scalars(
                            select(DeliveryPosition.trading_symbol).where(DeliveryPosition.status == "OPEN")
                        )
                    ).all()
                )
                signal_syms = list(
                    (
                        await db.scalars(
                            select(DeliverySignal.trading_symbol).where(DeliverySignal.status == "PENDING").limit(20)
                        )
                    ).all()
                )
                active_syms = {s.upper() for s in [*paper_syms, *delivery_syms, *signal_syms] if s}
                active_rows = (
                    (
                        await db.scalars(
                            select(Instrument).where(
                                Instrument.trading_symbol.in_(active_syms),
                                Instrument.is_active.is_(True),
                            )
                        )
                    ).all()
                    if active_syms
                    else []
                )

                seen_tok: set[str] = set()
                merged_rows: list[Instrument] = []
                for r in [*priority_rows, *watchlist_rows, *active_rows]:
                    if r.token not in seen_tok:
                        seen_tok.add(r.token)
                        merged_rows.append(r)
                admitted_rows, dropped = enforce_ws_token_budget(
                    merged_rows,
                    max_tokens=settings.ws_max_tokens_per_session,
                )
                if dropped > 0:
                    logger.warning("streamer_token_budget_truncated", dropped=dropped)
                self._token_meta = {
                    r.token: {
                        "id": str(r.id),
                        "exchange": r.exchange,
                        "token": r.token,
                        "trading_symbol": r.trading_symbol,
                        "underlying_name": r.underlying_name,
                        "instrument_type": r.instrument_type,
                        "option_type": r.option_type or "",
                        "strike_price": str(r.strike_price) if r.strike_price is not None else "",
                        "expiry_date": r.expiry_date.isoformat() if r.expiry_date else "",
                    }
                    for r in admitted_rows
                }

            if not self._token_meta:
                logger.warning("angel_one_streamer_no_tokens")
                await release_lease(lease_key, self._ws_lease_owner)
                self._ws_lease_key = None
                return

            await broker._ensure_authenticated()
            if not broker._jwt_token or not broker._feed_token:
                logger.warning("angel_one_streamer_missing_session_tokens")
                await release_lease(lease_key, self._ws_lease_owner)
                self._ws_lease_key = None
                return

            grouped: dict[int, list[str]] = {}
            for tok, meta in self._token_meta.items():
                ex_type = _EXCHANGE_TO_SWS_TYPE.get(meta["exchange"].upper())
                if ex_type is not None:
                    grouped.setdefault(ex_type, []).append(tok)
            token_list: list[dict[str, Any]] = [
                {"exchangeType": ex_t, "tokens": toks} for ex_t, toks in grouped.items() if toks
            ]
            if not token_list:
                await release_lease(lease_key, self._ws_lease_owner)
                self._ws_lease_key = None
                return

            sws = SmartWebSocketV2(
                broker._jwt_token,
                settings.angel_api_key.strip(),
                client_id,
                broker._feed_token,
                max_retry_attempt=3,
                retry_strategy=0,
                retry_delay=5,
            )

            def on_open(_wsapp: Any) -> None:
                self._connected = True
                self._disconnected_since_mono = None
                current_grouped: dict[int, list[str]] = {}
                all_tokens: list[str] = []
                for tok, meta in list(self._token_meta.items()):
                    ex_type = _EXCHANGE_TO_SWS_TYPE.get(meta["exchange"].upper())
                    if ex_type is not None:
                        current_grouped.setdefault(ex_type, []).append(tok)
                        all_tokens.append(tok)
                logger.info("smartwebsocket_v2_connected", token_count=len(all_tokens))
                for ex_t, toks in current_grouped.items():
                    for i in range(0, len(toks), 100):
                        batch = toks[i : i + 100]
                        sws.subscribe(
                            f"aioi_init_{ex_t}_{i}",
                            SmartWebSocketV2.SNAP_QUOTE,
                            [{"exchangeType": ex_t, "tokens": batch}],
                        )
                self._subscribed_tokens.update(all_tokens)

            def on_data(_wsapp: Any, raw_msg: dict[str, Any]) -> None:
                if self._stop_event.is_set() or not isinstance(raw_msg, dict):
                    return
                try:
                    tick = normalize_smartapi_tick(raw_msg)
                except Exception:
                    return
                if tick.ltp <= Decimal("0") or not self._dedup.accept(tick):
                    return

                closed_candle = self._candles.ingest(tick)
                if closed_candle is not None:
                    meta = self._token_meta.get(tick.token) or {}
                    if meta.get("instrument_type") in ("OPTIDX", "OPTSTK") and meta.get("strike_price"):
                        try:
                            from datetime import date as _date

                            self._closed_option_bars.append(
                                {
                                    "instrument_id": uuid.UUID(meta["id"]),
                                    "underlying_name": meta["underlying_name"],
                                    "expiry_date": _date.fromisoformat(meta["expiry_date"]),
                                    "strike_price": Decimal(meta["strike_price"]),
                                    "option_type": meta["option_type"],
                                    "bar_ts": closed_candle.candle_ts_utc,
                                    "open_price": closed_candle.open_price,
                                    "high_price": closed_candle.high_price,
                                    "low_price": closed_candle.low_price,
                                    "close_price": closed_candle.close_price,
                                    "bid_price": tick.bid_price,
                                    "ask_price": tick.ask_price,
                                    "bid_qty": tick.bid_qty,
                                    "ask_qty": tick.ask_qty,
                                    "quote_ts_utc": tick.exchange_ts_utc,
                                    "cumulative_volume": int(tick.volume or 0),
                                    "volume_delta": int(closed_candle.volume or 0),
                                    "open_interest": int(tick.open_interest or 0),
                                    "provenance": "LIVE",
                                }
                            )
                        except Exception:
                            pass
                now_mono = time.monotonic()
                prev_mono = self._last_broadcast_mono.get(tick.token, 0.0)
                should_broadcast = (now_mono - prev_mono) >= _BROADCAST_MIN_INTERVAL_S
                if should_broadcast:
                    self._last_broadcast_mono[tick.token] = now_mono

                if self._loop and not self._loop.is_closed():
                    self._loop.call_soon_threadsafe(self._schedule_tick, tick, should_broadcast)

            def on_error(_wsapp: Any, error: Any) -> None:
                self._connected = False
                self._disconnected_since_mono = time.monotonic()
                logger.warning("smartwebsocket_v2_error", error=str(error))

            def on_close(_wsapp: Any) -> None:
                self._connected = False
                self._disconnected_since_mono = time.monotonic()
                logger.info("smartwebsocket_v2_closed")

            sws.on_open = on_open
            sws.on_data = on_data
            sws.on_error = on_error
            sws.on_close = on_close
            self._sws = sws

            self._thread = threading.Thread(target=self._run_sws, name="smartwebsocket-v2", daemon=True)
            self._thread.start()
        except Exception:
            await release_lease(lease_key, self._ws_lease_owner)
            self._ws_lease_key = None
            raise

    def _schedule_tick(self, tick: Any, should_broadcast: bool) -> None:
        asyncio.create_task(self._process_tick(tick, should_broadcast))

    def _run_sws(self) -> None:
        if self._sws is None:
            return
        try:
            self._sws.connect()
        except Exception as exc:
            self._connected = False
            self._disconnected_since_mono = time.monotonic()
            logger.warning("smartwebsocket_v2_thread_exited", error=str(exc))

    async def _process_tick(self, tick: Any, should_broadcast: bool) -> None:
        meta = self._token_meta.get(tick.token)
        if not meta or getattr(tick, "exchange_ts_utc", None) is None:
            return  # timestamp-less ticks are dropped upstream by dedup (H1); never cache them as fresh
        now_utc = utc_now()
        settings = get_settings()
        q_ts = to_utc(tick.exchange_ts_utc)
        age_ms = max(0, int((now_utc - q_ts).total_seconds() * 1000))
        is_fresh = age_ms <= settings.market_data_stale_ms

        spread_pct: str | None = None
        if tick.bid_price is not None and tick.ask_price is not None and tick.ask_price >= tick.bid_price:
            mid = (tick.bid_price + tick.ask_price) / Decimal("2")
            if mid > Decimal("0"):
                pct = (((tick.ask_price - tick.bid_price) / mid) * Decimal("100")).quantize(Decimal("0.0001"))
                spread_pct = str(pct)

        bids_json = [{"price": str(b.price), "quantity": b.quantity, "orders": b.orders} for b in tick.bids]
        asks_json = [{"price": str(a.price), "quantity": a.quantity, "orders": a.orders} for a in tick.asks]
        ts_iso = q_ts.isoformat()

        cache_payload = {
            "exchange": meta["exchange"],
            "ltp": str(tick.ltp),
            "prev_close": str(tick.prev_close) if tick.prev_close is not None else None,
            "open_price": str(tick.open_price) if tick.open_price is not None else None,
            "high_price": str(tick.high_price) if tick.high_price is not None else None,
            "low_price": str(tick.low_price) if tick.low_price is not None else None,
            "bid_price": str(tick.bid_price) if tick.bid_price is not None else None,
            "ask_price": str(tick.ask_price) if tick.ask_price is not None else None,
            "bid_qty": tick.bid_qty,
            "ask_qty": tick.ask_qty,
            "volume": int(tick.volume or 0),
            "open_interest": tick.open_interest,
            "quote_ts_utc": ts_iso,
            "provenance": "LIVE" if is_fresh else "STALE",
            "bids": bids_json,
            "asks": asks_json,
        }
        now_mono = time.monotonic()
        last_cache_w = self._last_cache_write_mono.get(tick.token, 0.0)
        trig = self._position_triggers.get(tick.token)
        breached = False
        if trig is not None:
            low_trig, high_trig = trig
            if (low_trig is not None and tick.ltp <= low_trig) or (high_trig is not None and tick.ltp >= high_trig):
                breached = True
                if self._breach_event is not None:
                    self._breach_event.set()

        if breached or (now_mono - last_cache_w) >= 0.25:
            self._last_cache_write_mono[tick.token] = now_mono
            await shared_cache.set_json(f"quote:{tick.token}", cache_payload, ttl_seconds=6)
        if (now_mono - self._last_global_ts_write_mono) >= 1.0:
            self._last_global_ts_write_mono = now_mono
            await shared_cache.set_json(
                "market:latest_quote_ts",
                {"ts_utc": ts_iso, "ts_ist": q_ts.astimezone(IST).isoformat()},
                ttl_seconds=30,
            )

        self._tick_writer.enqueue(tick)
        if self._tick_writer.should_flush():
            await self.flush_pending_ticks()

        if not should_broadcast or not ws_hub.has_subscribers("market:quotes"):
            return

        change = (
            (tick.ltp - tick.prev_close)
            if tick.prev_close is not None and tick.prev_close > Decimal("0")
            else Decimal("0.00")
        )
        change_pct = (
            ((change / tick.prev_close) * Decimal("100")).quantize(Decimal("0.01"))
            if tick.prev_close is not None and tick.prev_close > Decimal("0")
            else Decimal("0.00")
        )
        order_flow = compute_order_flow_imbalance(tick.bids, tick.asks)
        event_type = "INDEX_QUOTE" if meta["instrument_type"] == "INDEX" else "QUOTE_UPDATE"
        await ws_hub.broadcast(
            "market:quotes",
            event_type,
            {
                "exchange": meta["exchange"],
                "token": tick.token,
                "trading_symbol": meta["trading_symbol"],
                "underlying_name": meta["underlying_name"],
                "instrument_type": meta["instrument_type"],
                "ltp": str(tick.ltp),
                "prev_close": str(tick.prev_close) if tick.prev_close is not None else None,
                "change": str(change),
                "change_pct": str(change_pct),
                "bid_price": str(tick.bid_price) if tick.bid_price is not None else None,
                "ask_price": str(tick.ask_price) if tick.ask_price is not None else None,
                "spread_pct": spread_pct,
                "volume": int(tick.volume or 0),
                "open_interest": tick.open_interest,
                "order_flow": order_flow,
                "quote_ts_utc": ts_iso,
                "quote_ts_ist": q_ts.astimezone(IST).isoformat(),
                "provenance": "LIVE" if is_fresh else "STALE",
                "is_fresh": is_fresh,
            },
        )

    async def flush_pending_ticks(self, db: Any | None = None) -> int:
        """Flush buffered SmartWebSocketV2 ticks into MarketTick hypertable."""
        if self._tick_writer.pending_count() == 0 and not self._closed_option_bars:
            return 0
        if self._flush_lock is None:
            self._flush_lock = asyncio.Lock()
        async with self._flush_lock:
            id_map = build_token_id_map(self._token_meta)
            closed_bars = self._closed_option_bars
            self._closed_option_bars = []

            async def _flush_all(session: Any) -> int:
                inserted = 0
                async with acquire_sqlite_write_lock(session):
                    for attempt in range(2):
                        inserted = await self._tick_writer.flush(
                            session, inst_id_by_token=id_map, provenance="LIVE"
                        )
                        if inserted > 0 or self._tick_writer.pending_count() == 0:
                            break
                        if attempt == 0:
                            await asyncio.sleep(0.06)
                if closed_bars:
                    from app.market_data.recorder import record_tick_contract_bars

                    await record_tick_contract_bars(session, bars=closed_bars)
                return inserted

            if db is not None:
                return await _flush_all(db)
            async with get_session_factory()() as session:
                return await _flush_all(session)

    async def ensure_instruments_subscribed(self, instruments: list[Instrument]) -> None:
        """Dynamically subscribe open paper/delivery/signal instruments to SmartWebSocketV2."""
        if not instruments:
            return
        candidates = [
            inst
            for inst in instruments
            if inst.token and inst.token not in self._token_meta
        ]
        admitted_new, _ = enforce_ws_token_budget(
            candidates,
            existing_count=len(self._token_meta),
            max_tokens=get_settings().ws_max_tokens_per_session,
        )
        new_grouped: dict[int, list[str]] = {}
        new_tokens: list[str] = []
        for inst in admitted_new:
            self._token_meta[inst.token] = {
                "id": str(inst.id),
                "exchange": inst.exchange,
                "token": inst.token,
                "trading_symbol": inst.trading_symbol,
                "underlying_name": inst.underlying_name,
                "instrument_type": inst.instrument_type,
                "option_type": inst.option_type or "",
                "strike_price": str(inst.strike_price) if inst.strike_price is not None else "",
                "expiry_date": inst.expiry_date.isoformat() if inst.expiry_date else "",
            }
            if inst.token in self._subscribed_tokens:
                continue
            ex_type = _EXCHANGE_TO_SWS_TYPE.get(inst.exchange.upper())
            if ex_type is not None:
                new_grouped.setdefault(ex_type, []).append(inst.token)
                new_tokens.append(inst.token)

        if not new_grouped or not self._connected or self._sws is None:
            return
        try:
            for ex_t, toks in new_grouped.items():
                for i in range(0, len(toks), 100):
                    batch = toks[i : i + 100]
                    self._sws.subscribe(
                        f"aioi_dyn_{ex_t}_{i}",
                        SmartWebSocketV2.SNAP_QUOTE,
                        [{"exchangeType": ex_t, "tokens": batch}],
                    )
            self._subscribed_tokens.update(new_tokens)
            logger.info(
                "smartwebsocket_v2_dynamic_subscribed",
                new_tokens=len(new_tokens),
            )
        except Exception as exc:
            logger.warning("smartwebsocket_v2_dynamic_sub_failed", error=str(exc))

    async def refresh_option_subscriptions(self) -> None:
        """Subscribe near-ATM option contracts for tick-bar capture (E10).

        Desired set = ATM ± ``recorder_tick_option_radius`` strikes (CE+PE)
        for the nearest expiry of each tracked underlying, anchored on the
        latest recorded chain snapshot spot. Called periodically from the
        market-stream loop so the set follows ATM drift; token budget is
        enforced inside ensure_instruments_subscribed.
        """
        settings = get_settings()
        radius = int(settings.recorder_tick_option_radius)
        if radius <= 0 or not self._connected:
            return
        now_mono = time.monotonic()
        if (now_mono - self._last_option_refresh_mono) < 120:
            return
        self._last_option_refresh_mono = now_mono
        try:
            from app.market_data.recorder import resolve_tracked_underlyings
            from app.models.market import OptionChainSnapshot

            async with get_session_factory()() as db:
                underlyings = await resolve_tracked_underlyings(db)
                desired: list[Instrument] = []
                for u_name in underlyings:
                    snap = await db.scalar(
                        select(OptionChainSnapshot)
                        .where(OptionChainSnapshot.underlying_name == u_name)
                        .order_by(OptionChainSnapshot.snapshot_ts.desc())
                        .limit(1)
                    )
                    if snap is None:
                        continue
                    contracts = (
                        await db.scalars(
                            select(Instrument).where(
                                Instrument.underlying_name == u_name,
                                Instrument.expiry_date == snap.expiry_date,
                                Instrument.instrument_type.in_(["OPTIDX", "OPTSTK"]),
                                Instrument.is_active.is_(True),
                            )
                        )
                    ).all()
                    strikes = sorted({c.strike_price for c in contracts if c.strike_price is not None})
                    if not strikes:
                        continue
                    atm = min(strikes, key=lambda s: abs(s - snap.spot_price))
                    atm_idx = strikes.index(atm)
                    keep = set(strikes[max(0, atm_idx - radius) : atm_idx + radius + 1])
                    desired.extend(c for c in contracts if c.strike_price in keep)
                if desired:
                    await self.ensure_instruments_subscribed(desired)
        except Exception as exc:
            logger.warning("option_subscription_refresh_failed", error=str(exc))

    async def pause_for_market_closed(self) -> None:
        """Disconnect SmartWebSocketV2 while market is closed while allowing future session reopen."""
        was_active = self._connected or self._sws is not None
        await self.stop(shutdown=False)
        if was_active:
            logger.info("smartwebsocket_v2_paused_market_closed")

    async def stop(self, *, shutdown: bool = True) -> None:
        if shutdown:
            self._shutting_down = True
        self._stop_event.set()
        self._connected = False
        try:
            await self.flush_pending_ticks()
        except Exception:
            pass
        self._subscribed_tokens.clear()
        if self._sws is not None:
            try:
                self._sws.close_connection()
            except Exception as exc:
                logger.debug("smartwebsocket_v2_close_ignored", error=str(exc))
            self._sws = None
        if self._ws_lease_key:
            await release_lease(self._ws_lease_key, self._ws_lease_owner)
            self._ws_lease_key = None


live_streamer = AngelOneLiveStreamer()
