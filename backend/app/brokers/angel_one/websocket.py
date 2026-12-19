from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from app.brokers.base import BrokerCandle, DepthLevel
from app.core.config import DataProvenance
from app.core.time_utils import IST, UTC, to_ist

EXCHANGE_TYPE_MAP = {
    1: "NSE",
    2: "NFO",
    3: "BSE",
    4: "BFO",
    5: "MCX",
}


@dataclass(slots=True)
class NormalizedTick:
    exchange: str
    token: str
    ltp: Decimal
    volume: int | None
    open_interest: int | None
    bid_price: Decimal | None
    ask_price: Decimal | None
    # None when the tick carried no parseable exchange timestamp: such a
    # tick cannot be ordered or bucketed honestly and is dropped by the
    # dedup filter / aggregator instead of being stamped "now" (H1).
    exchange_ts_utc: datetime | None
    sequence_no: int | None
    bid_qty: int | None = None
    ask_qty: int | None = None
    prev_close: Decimal | None = None
    open_price: Decimal | None = None
    high_price: Decimal | None = None
    low_price: Decimal | None = None
    bids: list[DepthLevel] = field(default_factory=list)
    asks: list[DepthLevel] = field(default_factory=list)


class DuplicateTickFilter:
    """Rejects duplicate/out-of-order SmartWebSocketV2 ticks per token."""

    def __init__(self) -> None:
        self._last_seen: dict[str, tuple[datetime, Decimal, int | None]] = {}

    def accept(self, tick: NormalizedTick) -> bool:
        if tick.exchange_ts_utc is None:
            return False  # unorderable tick: no exchange timestamp (H1)
        prev = self._last_seen.get(tick.token)
        if prev is not None:
            prev_ts, prev_ltp, prev_vol = prev
            if tick.exchange_ts_utc < prev_ts:
                return False
            if tick.exchange_ts_utc == prev_ts and tick.ltp == prev_ltp and tick.volume == prev_vol:
                return False
        self._last_seen[tick.token] = (tick.exchange_ts_utc, tick.ltp, tick.volume)
        return True


def _parse_depth_levels(raw_levels: Any) -> list[DepthLevel]:
    if not isinstance(raw_levels, list):
        return []
    out: list[DepthLevel] = []
    for lvl in raw_levels[:5]:
        if not isinstance(lvl, dict):
            continue
        raw_px = lvl.get("price")
        raw_qty = lvl.get("quantity")
        raw_flag = lvl.get("flag")
        if raw_px is None or raw_flag == 65535:
            continue
        px = Decimal(str(raw_px)) / Decimal("100")
        qty = int(raw_qty) if raw_qty is not None else 0
        if px <= Decimal("0") or qty < 0:
            continue
        orders = int(lvl.get("no of orders") or lvl.get("orders") or 1)
        out.append(DepthLevel(price=px, quantity=qty, orders=max(1, orders)))
    return out


def _paise_decimal(raw_val: Any) -> Decimal | None:
    if raw_val is None:
        return None
    try:
        val = Decimal(str(raw_val)) / Decimal("100")
        return val if val > Decimal("0") else None
    except Exception:
        return None


def normalize_smartapi_tick(raw: dict[str, Any]) -> NormalizedTick:
    """Convert SmartWebSocketV2 tick message (paise-scaled integers) to NormalizedTick."""
    exchange_type = int(raw.get("exchange_type", 2))
    exchange = EXCHANGE_TYPE_MAP.get(exchange_type, "NFO")
    token = str(raw.get("token", ""))
    # SmartWebSocketV2 reports prices in paise (1/100th of INR)
    ltp = Decimal(str(raw.get("last_traded_price", 0))) / Decimal("100")

    bids = _parse_depth_levels(raw.get("best_5_buy_data"))
    asks = _parse_depth_levels(raw.get("best_5_sell_data"))
    bid_price = bids[0].price if bids else None
    ask_price = asks[0].price if asks else None
    bid_qty = bids[0].quantity if bids else None
    ask_qty = asks[0].quantity if asks else None

    exch_ts_ms = raw.get("exchange_timestamp")
    ts_utc: datetime | None = None
    if exch_ts_ms:
        try:
            ts_utc = datetime.fromtimestamp(int(exch_ts_ms) / 1000.0, tz=UTC)
        except (OverflowError, OSError, ValueError):
            ts_utc = None
    return NormalizedTick(
        exchange=exchange,
        token=token,
        ltp=ltp,
        volume=int(raw["volume_trade_for_the_day"]) if raw.get("volume_trade_for_the_day") is not None else None,
        open_interest=int(raw["open_interest"]) if raw.get("open_interest") is not None else None,
        bid_price=bid_price,
        ask_price=ask_price,
        exchange_ts_utc=ts_utc,
        sequence_no=int(raw["sequence_number"]) if raw.get("sequence_number") is not None else None,
        bid_qty=bid_qty,
        ask_qty=ask_qty,
        prev_close=_paise_decimal(raw.get("closed_price")),
        open_price=_paise_decimal(raw.get("open_price_of_the_day")),
        high_price=_paise_decimal(raw.get("high_price_of_the_day")),
        low_price=_paise_decimal(raw.get("low_price_of_the_day")),
        bids=bids,
        asks=asks,
    )


class TickCandleAggregator:
    """Aggregates live NormalizedTicks into NSE-session-aligned OHLCV candles in memory."""

    def __init__(self, timeframe_minutes: int = 1) -> None:
        self.timeframe_minutes = max(1, timeframe_minutes)
        self._active: dict[str, dict[str, Any]] = {}
        self._completed: dict[str, list[BrokerCandle]] = {}

    def _bucket_start_utc(self, ts_utc: datetime) -> datetime:
        dt_ist = to_ist(ts_utc)
        session_open = datetime.combine(dt_ist.date(), time(9, 15), tzinfo=IST)
        if dt_ist < session_open:
            bucket_ist = dt_ist.replace(second=0, microsecond=0)
        else:
            mins = int((dt_ist - session_open).total_seconds() // 60)
            bucket_idx = mins // self.timeframe_minutes
            bucket_ist = session_open + timedelta(minutes=bucket_idx * self.timeframe_minutes)
        return bucket_ist.astimezone(UTC)

    def ingest(self, tick: NormalizedTick) -> BrokerCandle | None:
        """Update active bar with tick; returns newly closed BrokerCandle when a bar rolls over."""
        if tick.ltp <= Decimal("0") or tick.exchange_ts_utc is None:
            return None
        bucket = self._bucket_start_utc(tick.exchange_ts_utc)
        cur = self._active.get(tick.token)
        closed_candle: BrokerCandle | None = None

        if cur is not None and cur["bucket_ts"] < bucket:
            closed_candle = BrokerCandle(
                candle_ts_utc=cur["bucket_ts"],
                open_price=cur["open"],
                high_price=cur["high"],
                low_price=cur["low"],
                close_price=cur["close"],
                volume=max(0, cur["vol_end"] - cur["vol_start"]),
                open_interest=cur["oi"],
                provenance=DataProvenance.LIVE,
            )
            hist = self._completed.setdefault(tick.token, [])
            hist.append(closed_candle)
            if len(hist) > 500:
                del hist[:-500]
            cur = None

        vol_now = tick.volume or 0
        if cur is None:
            self._active[tick.token] = {
                "bucket_ts": bucket,
                "open": tick.ltp,
                "high": tick.ltp,
                "low": tick.ltp,
                "close": tick.ltp,
                "vol_start": vol_now,
                "vol_end": vol_now,
                "oi": tick.open_interest,
            }
        else:
            cur["high"] = max(cur["high"], tick.ltp)
            cur["low"] = min(cur["low"], tick.ltp)
            cur["close"] = tick.ltp
            if vol_now >= cur["vol_end"]:
                cur["vol_end"] = vol_now
            if tick.open_interest is not None:
                cur["oi"] = tick.open_interest

        return closed_candle

    def get_candles(self, token: str, *, include_forming: bool = True) -> list[BrokerCandle]:
        bars = list(self._completed.get(token, []))
        cur = self._active.get(token)
        if include_forming and cur is not None:
            bars.append(
                BrokerCandle(
                    candle_ts_utc=cur["bucket_ts"],
                    open_price=cur["open"],
                    high_price=cur["high"],
                    low_price=cur["low"],
                    close_price=cur["close"],
                    volume=max(0, cur["vol_end"] - cur["vol_start"]),
                    open_interest=cur["oi"],
                    provenance=DataProvenance.LIVE,
                )
            )
        return bars
