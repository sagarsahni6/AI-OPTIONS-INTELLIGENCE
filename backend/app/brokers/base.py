from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field

from app.core.config import DataProvenance


class InstrumentSpec(BaseModel):
    exchange: str
    token: str
    trading_symbol: str
    underlying_name: str
    instrument_type: str
    option_type: str | None = None
    expiry_date: date | None = None
    strike_price: Decimal | None = None
    lot_size: int = Field(ge=1)
    tick_size: Decimal = Field(gt=Decimal("0"))
    freeze_quantity: int | None = None
    is_eligible_fno: bool = True
    raw_spec: dict[str, Any] = Field(default_factory=dict)


class DepthLevel(BaseModel):
    price: Decimal
    quantity: int
    orders: int = 1


class BrokerQuote(BaseModel):
    exchange: str
    token: str
    trading_symbol: str
    ltp: Decimal
    open_price: Decimal | None = None
    high_price: Decimal | None = None
    low_price: Decimal | None = None
    prev_close: Decimal | None = None
    bid_price: Decimal | None = None
    ask_price: Decimal | None = None
    bid_qty: int | None = None
    ask_qty: int | None = None
    volume: int = 0
    open_interest: int | None = None
    quote_ts_utc: datetime
    provenance: DataProvenance = DataProvenance.DELAYED
    bids: list[DepthLevel] = Field(default_factory=list)
    asks: list[DepthLevel] = Field(default_factory=list)


class BrokerCandle(BaseModel):
    candle_ts_utc: datetime
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal
    volume: int = 0
    open_interest: int | None = None
    provenance: DataProvenance = DataProvenance.DELAYED


class BrokerFunds(BaseModel):
    available_cash_inr: Decimal
    collateral_inr: Decimal = Decimal("0.00")
    utilized_margin_inr: Decimal = Decimal("0.00")
    net_available_inr: Decimal
    provenance: DataProvenance = DataProvenance.ESTIMATED


class MarginLegRequest(BaseModel):
    exchange: str = "NFO"
    token: str
    trading_symbol: str
    side: str  # BUY or SELL
    quantity: int = Field(ge=1)
    price: Decimal = Field(ge=Decimal("0"))
    product_type: str = "INTRADAY"
    underlying_name: str | None = None
    option_type: str | None = None
    expiry_date: date | None = None
    strike_price: Decimal | None = None
    spot_price: Decimal | None = None


class MarginEstimate(BaseModel):
    total_margin_inr: Decimal
    span_margin_inr: Decimal = Decimal("0.00")
    exposure_margin_inr: Decimal = Decimal("0.00")
    is_estimated: bool = True
    provenance: DataProvenance = DataProvenance.ESTIMATED


class BrokerOrderRequest(BaseModel):
    exchange: str = "NFO"
    trading_symbol: str
    symbol_token: str
    side: str  # BUY or SELL
    order_type: str  # MARKET, LIMIT, STOPLOSS_LIMIT, STOPLOSS_MARKET
    product_type: str = "INTRADAY"
    variety: str = "NORMAL"
    duration: str = "DAY"
    quantity: int = Field(ge=1)
    price: Decimal = Decimal("0.00")
    trigger_price: Decimal = Decimal("0.00")
    order_tag: str
    idempotency_key: str


class BrokerOrderResult(BaseModel):
    accepted: bool
    uncertain: bool = False
    broker_order_id: str | None = None
    status: str
    message: str = ""
    raw_response: dict[str, Any] = Field(default_factory=dict)


class BrokerOrderStatusItem(BaseModel):
    broker_order_id: str
    trading_symbol: str
    symbol_token: str
    side: str
    order_type: str
    quantity: int
    filled_quantity: int
    average_price: Decimal | None = None
    status: str
    order_tag: str | None = None
    updated_at_utc: datetime
    raw_payload: dict[str, Any] = Field(default_factory=dict)


class BrokerTradeItem(BaseModel):
    broker_trade_id: str
    broker_order_id: str
    trading_symbol: str
    side: str
    quantity: int
    fill_price: Decimal
    executed_at_utc: datetime


class BrokerPositionItem(BaseModel):
    exchange: str
    trading_symbol: str
    symbol_token: str
    product_type: str
    net_quantity: int
    buy_avg_price: Decimal
    sell_avg_price: Decimal
    ltp: Decimal
    realized_pnl_inr: Decimal
    unrealized_pnl_inr: Decimal


class BrokerOptionGreekItem(BaseModel):
    trading_symbol: str | None = None
    strike_price: Decimal
    option_type: str
    delta: Decimal | None = None
    gamma: Decimal | None = None
    theta: Decimal | None = None
    vega: Decimal | None = None
    implied_volatility: Decimal | None = None
    trade_volume: int | None = None


class BrokerChargeEstimate(BaseModel):
    total_charges_inr: Decimal
    brokerage_inr: Decimal
    stt_inr: Decimal
    exchange_txn_inr: Decimal
    sebi_fee_inr: Decimal
    stamp_duty_inr: Decimal
    gst_inr: Decimal
    is_estimated: bool = True


class BrokerAdapter(ABC):
    """Unified broker abstraction isolating Angel One specifics from core domain engines."""

    adapter_name: str = "base"

    @abstractmethod
    async def authenticate(self) -> bool: ...

    @abstractmethod
    async def refresh_session(self) -> bool: ...

    async def logout(self) -> bool:
        """Terminate active broker session if supported."""
        return True

    def get_session_state(self) -> dict[str, Any]:
        """Return safe non-secret broker session metadata."""
        return {
            "authenticated": False,
            "session_date_ist": None,
            "valid_for_today": False,
        }

    @abstractmethod
    async def get_profile(self) -> dict[str, Any]: ...

    @abstractmethod
    async def get_instruments(self) -> list[InstrumentSpec]: ...

    @abstractmethod
    async def get_quote(self, exchange: str, token: str, trading_symbol: str) -> BrokerQuote: ...

    @abstractmethod
    async def get_historical_candles(
        self,
        exchange: str,
        token: str,
        timeframe: str,
        from_dt_utc: datetime,
        to_dt_utc: datetime,
    ) -> list[BrokerCandle]: ...

    @abstractmethod
    async def subscribe_market_data(self, tokens: list[tuple[str, str]]) -> None: ...

    @abstractmethod
    async def unsubscribe_market_data(self, tokens: list[tuple[str, str]]) -> None: ...

    @abstractmethod
    async def get_funds(self) -> BrokerFunds: ...

    @abstractmethod
    async def get_margin(self, legs: list[MarginLegRequest]) -> MarginEstimate: ...

    @abstractmethod
    async def get_option_greeks(self, underlying_name: str, expiry_date: date) -> list[BrokerOptionGreekItem]: ...

    @abstractmethod
    async def estimate_charges(self, order: BrokerOrderRequest) -> BrokerChargeEstimate: ...

    @abstractmethod
    async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult: ...

    @abstractmethod
    async def modify_order(self, broker_order_id: str, order: BrokerOrderRequest) -> BrokerOrderResult: ...

    @abstractmethod
    async def cancel_order(self, broker_order_id: str, variety: str = "NORMAL") -> BrokerOrderResult: ...

    @abstractmethod
    async def get_order_book(self) -> list[BrokerOrderStatusItem]: ...

    @abstractmethod
    async def get_order_status(self, broker_order_id: str) -> BrokerOrderStatusItem | None: ...

    @abstractmethod
    async def get_trade_book(self) -> list[BrokerTradeItem]: ...

    @abstractmethod
    async def get_positions(self) -> list[BrokerPositionItem]: ...
