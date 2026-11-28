from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.core.time_utils import utc_now

EXCHANGE_TYPE_MAP = {
    1: "NSE",
    2: "NFO",
    3: "BSE",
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
    exchange_ts_utc: datetime
    sequence_no: int | None


class DuplicateTickFilter:
    """Rejects duplicate/out-of-order SmartWebSocketV2 ticks per token."""

    def __init__(self) -> None:
        self._last_seen: dict[str, tuple[datetime, Decimal, int | None]] = {}

    def accept(self, tick: NormalizedTick) -> bool:
        prev = self._last_seen.get(tick.token)
        if prev is not None:
            prev_ts, prev_ltp, prev_vol = prev
            if tick.exchange_ts_utc < prev_ts:
                return False
            if tick.exchange_ts_utc == prev_ts and tick.ltp == prev_ltp and tick.volume == prev_vol:
                return False
        self._last_seen[tick.token] = (tick.exchange_ts_utc, tick.ltp, tick.volume)
        return True


def normalize_smartapi_tick(raw: dict[str, Any]) -> NormalizedTick:
    """Convert SmartWebSocketV2 tick message (paise-scaled integers) to NormalizedTick."""
    exchange_type = int(raw.get("exchange_type", 2))
    exchange = EXCHANGE_TYPE_MAP.get(exchange_type, "NFO")
    token = str(raw.get("token", ""))
    # SmartWebSocketV2 reports prices in paise (1/100th of INR)
    ltp = Decimal(str(raw.get("last_traded_price", 0))) / Decimal("100")

    best_5_buy = raw.get("best_5_buy_data") or []
    best_5_sell = raw.get("best_5_sell_data") or []
    bid_price = Decimal(str(best_5_buy[0]["price"])) / Decimal("100") if best_5_buy else None
    ask_price = Decimal(str(best_5_sell[0]["price"])) / Decimal("100") if best_5_sell else None

    exch_ts_ms = raw.get("exchange_timestamp")
    ts_utc = datetime.fromtimestamp(int(exch_ts_ms) / 1000.0, tz=utc_now().tzinfo) if exch_ts_ms else utc_now()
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
    )
