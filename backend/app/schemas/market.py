from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel


class IndexQuoteItem(BaseModel):
    exchange: str
    token: str
    trading_symbol: str
    underlying_name: str
    ltp: Decimal
    prev_close: Decimal | None
    change: Decimal
    change_pct: Decimal
    quote_ts_utc: datetime
    provenance: str
    is_fresh: bool


class InstrumentItem(BaseModel):
    id: str
    exchange: str
    token: str
    trading_symbol: str
    underlying_name: str
    instrument_type: str
    option_type: str | None
    expiry_date: date | None
    strike_price: Decimal | None
    lot_size: int
    tick_size: Decimal
    freeze_quantity: int | None
    is_eligible_fno: bool

    model_config = {"from_attributes": True}


class CandleItem(BaseModel):
    candle_ts_utc: datetime
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal
    volume: int
    open_interest: int | None = None
    provenance: str


class CandleSeriesResponse(BaseModel):
    trading_symbol: str
    underlying_name: str
    exchange: str
    has_more: bool = False
    token: str
    timeframe: str
    candles: list[CandleItem]


class SyncInstrumentsResponse(BaseModel):
    synced_count: int
    adapter: str


class OptionContractDetailResponse(BaseModel):
    instrument: InstrumentItem
    quote: dict[str, Any]
