from __future__ import annotations

import asyncio
import threading
import time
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
from app.core.cache import shared_cache
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import IST, to_utc, utc_now
from app.database.session import get_session_factory
from app.indicators.engine import compute_order_flow_imbalance
from app.market_data.ingestion.service import MarketDataService
from app.models.market import Instrument
from app.websocket.hub import ws_hub

logger = get_logger(__name__)

_BROADCAST_MIN_INTERVAL_S = 0.35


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
        self._last_broadcast_mono: dict[str, float] = {}
        self._last_start_attempt_mono: float = 0.0
        self._start_lock = asyncio.Lock()
        self._connected = False
        self._shutting_down = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def ensure_running(self, broker: AngelOneAdapter) -> None:
        """Reconnect SmartWebSocketV2 if disconnected past restart cooldown."""
        if self._connected or self._shutting_down:
            return
        if self._thread is not None and self._thread.is_alive():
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

        self._loop = asyncio.get_running_loop()
        self._shutting_down = False
        self._stop_event.clear()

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
            seen_tok: set[str] = set()
            merged_rows: list[Instrument] = []
            for r in [*priority_rows, *watchlist_rows]:
                if r.token not in seen_tok:
                    seen_tok.add(r.token)
                    merged_rows.append(r)
            self._token_meta = {
                r.token: {
                    "exchange": r.exchange,
                    "token": r.token,
                    "trading_symbol": r.trading_symbol,
                    "underlying_name": r.underlying_name,
                    "instrument_type": r.instrument_type,
                }
                for r in merged_rows
            }

        if not self._token_meta:
            logger.warning("angel_one_streamer_no_tokens")
            return

        await broker._ensure_authenticated()
        if not broker._jwt_token or not broker._feed_token:
            logger.warning("angel_one_streamer_missing_session_tokens")
            return

        nse_tokens = [tok for tok, meta in self._token_meta.items() if meta["exchange"] == "NSE"]
        if not nse_tokens:
            return

        sws = SmartWebSocketV2(
            broker._jwt_token,
            settings.angel_api_key.strip(),
            settings.angel_client_id.strip(),
            broker._feed_token,
            max_retry_attempt=3,
            retry_strategy=0,
            retry_delay=5,
        )

        def on_open(_wsapp: Any) -> None:
            self._connected = True
            logger.info("smartwebsocket_v2_connected", token_count=len(nse_tokens))
            sws.subscribe(
                "aioi_watchlist",
                SmartWebSocketV2.SNAP_QUOTE,
                [{"exchangeType": SmartWebSocketV2.NSE_CM, "tokens": nse_tokens}],
            )

        def on_data(_wsapp: Any, raw_msg: dict[str, Any]) -> None:
            if self._stop_event.is_set() or not isinstance(raw_msg, dict):
                return
            try:
                tick = normalize_smartapi_tick(raw_msg)
            except Exception:
                return
            if tick.ltp <= Decimal("0") or not self._dedup.accept(tick):
                return

            self._candles.ingest(tick)
            now_mono = time.monotonic()
            prev_mono = self._last_broadcast_mono.get(tick.token, 0.0)
            should_broadcast = (now_mono - prev_mono) >= _BROADCAST_MIN_INTERVAL_S
            if should_broadcast:
                self._last_broadcast_mono[tick.token] = now_mono

            if self._loop and not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._schedule_tick, tick, should_broadcast)

        def on_error(_wsapp: Any, error: Any) -> None:
            self._connected = False
            logger.warning("smartwebsocket_v2_error", error=str(error))

        def on_close(_wsapp: Any) -> None:
            self._connected = False
            logger.info("smartwebsocket_v2_closed")

        sws.on_open = on_open
        sws.on_data = on_data
        sws.on_error = on_error
        sws.on_close = on_close
        self._sws = sws

        self._thread = threading.Thread(target=self._run_sws, name="smartwebsocket-v2", daemon=True)
        self._thread.start()

    def _schedule_tick(self, tick: Any, should_broadcast: bool) -> None:
        asyncio.create_task(self._process_tick(tick, should_broadcast))

    def _run_sws(self) -> None:
        if self._sws is None:
            return
        try:
            self._sws.connect()
        except Exception as exc:
            self._connected = False
            logger.warning("smartwebsocket_v2_thread_exited", error=str(exc))

    async def _process_tick(self, tick: Any, should_broadcast: bool) -> None:
        meta = self._token_meta.get(tick.token)
        if not meta:
            return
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
        await shared_cache.set_json(f"quote:{tick.token}", cache_payload, ttl_seconds=6)
        await shared_cache.set_json(
            "market:latest_quote_ts",
            {"ts_utc": ts_iso, "ts_ist": q_ts.astimezone(IST).isoformat()},
            ttl_seconds=30,
        )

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
        if self._sws is not None:
            try:
                self._sws.close_connection()
            except Exception:
                pass
            self._sws = None


live_streamer = AngelOneLiveStreamer()
