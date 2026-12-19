"""Zerodha Kite Connect v3 adapter implementing BrokerAdapter behind shared SEBI OPS rate limits."""

from __future__ import annotations

import asyncio
import csv
import io
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import httpx

from app.backtesting.charges import calculate_option_trade_charges
from app.brokers.angel_one.margin import compute_expiry_day_elm_inr
from app.brokers.angel_one.rate_limiter import (
    SharedRedisTokenBucket,
    acquire_exchange_ops,
    record_exchange_ops_and_check_alert,
)
from app.brokers.base import (
    BrokerAdapter,
    BrokerCandle,
    BrokerChargeEstimate,
    BrokerFunds,
    BrokerOptionGreekItem,
    BrokerOrderRequest,
    BrokerOrderResult,
    BrokerOrderStatusItem,
    BrokerPositionItem,
    BrokerQuote,
    BrokerTradeItem,
    DepthLevel,
    InstrumentSpec,
    MarginEstimate,
    MarginLegRequest,
    normalize_broker_order_status,
)
from app.core.config import DataProvenance, Settings, get_settings
from app.core.exceptions import BrokerError
from app.core.logging import get_logger
from app.core.time_utils import IST, to_ist, to_utc, utc_now

logger = get_logger(__name__)

_TIMEFRAME_TO_KITE: dict[str, str] = {
    "1m": "minute",
    "3m": "3minute",
    "5m": "5minute",
    "15m": "15minute",
    "30m": "30minute",
    "60m": "60minute",
    "1D": "day",
}


class ZerodhaKiteAdapter(BrokerAdapter):
    """Zerodha Kite Connect REST adapter for failover order routing and cross-broker quote checks."""

    adapter_name = "zerodha_kite"

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._transport = transport
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None
        self._session_date_ist: date | None = None
        # Credentials being configured does not prove the token is valid
        # today (Kite tokens expire daily); only authenticate() (profile
        # check) may stamp the session date (M-28).
        self._authenticated = bool(self.settings.zerodha_api_key and self.settings.zerodha_access_token)

        self._ops_cap = max(1, min(10, int(self.settings.angel_ops_limit_per_second)))
        self._read_limiter = SharedRedisTokenBucket("kite:read", rate_per_second=3.0, capacity=3)
        self._quote_limiter = SharedRedisTokenBucket("kite:quote", rate_per_second=1.0, capacity=1)
        self._order_limiters: dict[str, SharedRedisTokenBucket] = {}

    def _get_http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._http_client is None or self._http_client.is_closed or self._http_loop is not loop:
            self._http_client = httpx.AsyncClient(
                base_url=self.settings.zerodha_base_url or "https://api.kite.trade",
                timeout=20.0,
                transport=self._transport,
            )
            self._http_loop = loop
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
        self._http_client = None
        self._http_loop = None

    def _headers(self) -> dict[str, str]:
        api_key = self.settings.zerodha_api_key.strip()
        tok = self.settings.zerodha_access_token.strip()
        if not (api_key and tok):
            raise BrokerError(
                "Zerodha Kite API key and access token are required.",
                code="ZERODHA_CREDENTIALS_MISSING",
            )
        return {
            "X-Kite-Version": "3",
            "Authorization": f"token {api_key}:{tok}",
        }

    def _get_order_limiter(self, exchange: str) -> SharedRedisTokenBucket:
        exch = (exchange or "NFO").strip().upper() or "NFO"
        lim = self._order_limiters.get(exch)
        if lim is None:
            lim = SharedRedisTokenBucket(
                f"kite:ops:{exch}",
                rate_per_second=float(self._ops_cap),
                capacity=self._ops_cap,
            )
            self._order_limiters[exch] = lim
        return lim

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        json_body: Any = None,
        is_quote: bool = False,
        exchange_for_ops: str | None = None,
    ) -> Any:
        if exchange_for_ops:
            # M-23: shared per-exchange OPS bucket across brokers (the
            # per-broker kite bucket remains as a secondary limiter).
            await acquire_exchange_ops(exchange_for_ops, ops_limit=self._ops_cap)
            await self._get_order_limiter(exchange_for_ops).acquire()
            await record_exchange_ops_and_check_alert(
                exchange=exchange_for_ops,
                ops_limit=self._ops_cap,
                alert_threshold_pct=float(self.settings.angel_ops_alert_threshold_pct),
            )
        elif is_quote:
            await self._quote_limiter.acquire()
        else:
            await self._read_limiter.acquire()

        client = self._get_http_client()
        try:
            resp = await client.request(
                method,
                path,
                headers=self._headers(),
                params=params,
                data=data,
                json=json_body,
            )
        except httpx.HTTPError as exc:
            raise BrokerError(f"Zerodha Kite HTTP failure: {exc}", code="ZERODHA_HTTP_ERROR") from exc

        if resp.status_code >= 400:
            # 5xx/429 may occur after the broker processed the request:
            # classify via HTTP_<status> so order paths treat them as
            # uncertain (H-02). Do not embed raw response text (L-13).
            code = (
                f"HTTP_{resp.status_code}"
                if (resp.status_code >= 500 or resp.status_code == 429)
                else "ZERODHA_API_ERROR"
            )
            raise BrokerError(f"Zerodha Kite API error HTTP {resp.status_code}", code=code)
        content_type = resp.headers.get("content-type", "")
        if "text/csv" in content_type or path == "/instruments":
            return resp.text
        try:
            payload = resp.json()
        except ValueError as exc:
            raise BrokerError(
                f"Unexpected Zerodha Kite non-JSON response (HTTP {resp.status_code})",
                code="INVALID_BROKER_RESPONSE",
            ) from exc
        if isinstance(payload, dict) and payload.get("status") == "error":
            raise BrokerError(
                f"Zerodha Kite error: {payload.get('message') or payload}",
                code=str(payload.get("error_type") or "ZERODHA_API_ERROR"),
            )
        return payload.get("data") if isinstance(payload, dict) else payload

    async def authenticate(self) -> bool:
        await self._request("GET", "/user/profile")
        self._authenticated = True
        self._session_date_ist = utc_now().astimezone(IST).date()
        return True

    async def refresh_session(self) -> bool:
        return await self.authenticate()

    async def logout(self) -> bool:
        try:
            if self.settings.zerodha_api_key and self.settings.zerodha_access_token:
                await self._request(
                    "DELETE",
                    "/session/token",
                    params={
                        "api_key": self.settings.zerodha_api_key,
                        "access_token": self.settings.zerodha_access_token,
                    },
                )
        except Exception as exc:
            logger.warning("zerodha_logout_error", error=str(exc))
        self._authenticated = False
        self._session_date_ist = None
        return True

    def get_session_state(self) -> dict[str, Any]:
        today_ist = utc_now().astimezone(IST).date()
        valid_today = bool(self._authenticated and self._session_date_ist == today_ist)
        return {
            "authenticated": bool(self._authenticated),
            "session_date_ist": self._session_date_ist.isoformat() if self._session_date_ist else None,
            "valid_for_today": valid_today,
        }

    async def get_profile(self) -> dict[str, Any]:
        data = await self._request("GET", "/user/profile")
        return dict(data or {})

    async def get_instruments(self) -> list[InstrumentSpec]:
        csv_text = await self._request("GET", "/instruments")
        out: list[InstrumentSpec] = []
        reader = csv.DictReader(io.StringIO(str(csv_text or "")))
        for row in reader:
            exch = str(row.get("exchange") or "").strip().upper()
            if exch not in {"NSE", "NFO", "BSE", "BFO"}:
                continue
            tsym = str(row.get("tradingsymbol") or "").strip()
            tok = str(row.get("instrument_token") or "").strip()
            if not (tsym and tok):
                continue
            inst_type = str(row.get("instrument_type") or "EQ").strip().upper()
            opt_type = inst_type if inst_type in {"CE", "PE"} else None
            norm_type = (
                "OPTIDX"
                if opt_type and exch in {"NFO", "BFO"} and str(row.get("segment") or "").endswith("OPT")
                else ("OPTSTK" if opt_type else ("INDEX" if row.get("segment") == "INDICES" else inst_type))
            )
            raw_exp = str(row.get("expiry") or "").strip()
            exp_dt = date.fromisoformat(raw_exp[:10]) if raw_exp else None
            raw_strike = str(row.get("strike") or "").strip()
            strike_dec = Decimal(raw_strike) if raw_strike and Decimal(raw_strike) > Decimal("0") else None
            lot = max(1, int(float(row.get("lot_size") or 1)))
            tick = max(Decimal("0.01"), Decimal(str(row.get("tick_size") or "0.05")))
            underlying = str(row.get("name") or tsym.split("-")[0]).strip().upper()
            out.append(
                InstrumentSpec(
                    exchange=exch,
                    token=tok,
                    trading_symbol=tsym,
                    underlying_name=underlying,
                    instrument_type=norm_type,
                    option_type=opt_type,
                    expiry_date=exp_dt,
                    strike_price=strike_dec,
                    lot_size=lot,
                    tick_size=tick,
                    freeze_quantity=None,
                    is_eligible_fno=(exch in {"NFO", "BFO"}),
                    raw_spec=dict(row),
                )
            )
        return out

    async def get_quote(self, exchange: str, token: str, trading_symbol: str) -> BrokerQuote:
        key = f"{exchange.upper()}:{trading_symbol}"
        data = await self._request("GET", "/quote", params={"i": key}, is_quote=True)
        q_raw = (data or {}).get(key)
        if not isinstance(q_raw, dict):
            raise BrokerError(f"Zerodha quote missing for {key}", code="ZERODHA_QUOTE_MISSING")

        depth = q_raw.get("depth") or {}
        buys = [
            DepthLevel(
                price=Decimal(str(d["price"])),
                quantity=int(d.get("quantity") or 0),
                orders=int(d.get("orders") or 1),
            )
            for d in (depth.get("buy") or [])
            if Decimal(str(d.get("price") or 0)) > Decimal("0")
        ]
        sells = [
            DepthLevel(
                price=Decimal(str(d["price"])),
                quantity=int(d.get("quantity") or 0),
                orders=int(d.get("orders") or 1),
            )
            for d in (depth.get("sell") or [])
            if Decimal(str(d.get("price") or 0)) > Decimal("0")
        ]
        ohlc = q_raw.get("ohlc") or {}
        raw_ts = q_raw.get("timestamp") or q_raw.get("last_trade_time")
        ts_utc = to_utc(datetime.fromisoformat(str(raw_ts))) if raw_ts else utc_now()
        ltp = Decimal(str(q_raw.get("last_price") or "0.00"))
        if ltp <= Decimal("0"):
            raise BrokerError(f"Zerodha returned non-positive LTP for {key}", code="ZERODHA_INVALID_LTP")

        return BrokerQuote(
            exchange=exchange.upper(),
            token=str(q_raw.get("instrument_token") or token),
            trading_symbol=trading_symbol,
            ltp=ltp,
            open_price=Decimal(str(ohlc["open"])) if ohlc.get("open") is not None else None,
            high_price=Decimal(str(ohlc["high"])) if ohlc.get("high") is not None else None,
            low_price=Decimal(str(ohlc["low"])) if ohlc.get("low") is not None else None,
            prev_close=Decimal(str(ohlc["close"])) if ohlc.get("close") is not None else None,
            bid_price=buys[0].price if buys else None,
            ask_price=sells[0].price if sells else None,
            bid_qty=buys[0].quantity if buys else None,
            ask_qty=sells[0].quantity if sells else None,
            volume=int(q_raw.get("volume") or 0),
            open_interest=int(q_raw["oi"]) if q_raw.get("oi") is not None else None,
            quote_ts_utc=ts_utc,
            provenance=DataProvenance.LIVE,
            bids=buys,
            asks=sells,
        )

    async def get_historical_candles(
        self,
        exchange: str,
        token: str,
        timeframe: str,
        from_dt_utc: datetime,
        to_dt_utc: datetime,
    ) -> list[BrokerCandle]:
        del exchange
        interval = _TIMEFRAME_TO_KITE.get(timeframe)
        if interval is None:
            raise BrokerError(f"Unsupported timeframe for Zerodha Kite: {timeframe}", code="UNSUPPORTED_TIMEFRAME")
        data = await self._request(
            "GET",
            f"/instruments/historical/{token}/{interval}",
            params={
                "from": to_ist(from_dt_utc).strftime("%Y-%m-%d %H:%M:%S"),
                "to": to_ist(to_dt_utc).strftime("%Y-%m-%d %H:%M:%S"),
                "oi": 1,
            },
        )
        candles_raw = (data or {}).get("candles") or []
        out: list[BrokerCandle] = []
        for row in candles_raw:
            if not isinstance(row, (list, tuple)) or len(row) < 6:
                continue
            ts = to_utc(datetime.fromisoformat(str(row[0])))
            out.append(
                BrokerCandle(
                    candle_ts_utc=ts,
                    open_price=Decimal(str(row[1])),
                    high_price=Decimal(str(row[2])),
                    low_price=Decimal(str(row[3])),
                    close_price=Decimal(str(row[4])),
                    volume=int(row[5] or 0),
                    open_interest=int(row[6]) if len(row) >= 7 and row[6] is not None else None,
                    provenance=DataProvenance.LIVE,
                )
            )
        return out

    async def subscribe_market_data(self, tokens: list[tuple[str, str]]) -> None:
        del tokens

    async def unsubscribe_market_data(self, tokens: list[tuple[str, str]]) -> None:
        del tokens

    async def get_funds(self) -> BrokerFunds:
        data = await self._request("GET", "/user/margins")
        eq = (data or {}).get("equity") or {}
        avail = eq.get("available") or {}
        util = eq.get("utilised") or {}
        cash = Decimal(str(avail.get("cash") or avail.get("live_balance") or "0.00"))
        collateral = Decimal(str(avail.get("collateral") or "0.00"))
        utilized = Decimal(str(util.get("debits") or "0.00"))
        net_val = Decimal(str(eq.get("net") or (cash + collateral - utilized)))
        return BrokerFunds(
            available_cash_inr=cash.quantize(Decimal("0.01")),
            collateral_inr=collateral.quantize(Decimal("0.01")),
            utilized_margin_inr=utilized.quantize(Decimal("0.01")),
            net_available_inr=net_val.quantize(Decimal("0.01")),
            provenance=DataProvenance.LIVE,
        )

    async def get_margin(self, legs: list[MarginLegRequest]) -> MarginEstimate:
        today_ist = utc_now().astimezone(IST).date()
        body = [
            {
                "exchange": leg.exchange,
                "tradingsymbol": leg.trading_symbol,
                "transaction_type": leg.side.upper(),
                "variety": "regular",
                "product": (
                    "CNC"
                    if leg.product_type.upper() in {"DELIVERY", "CNC"}
                    else ("NRML" if leg.product_type.upper() == "CARRYFORWARD" else "MIS")
                ),
                "order_type": "LIMIT",
                "quantity": leg.quantity,
                "price": float(leg.price),
            }
            for leg in legs
        ]
        try:
            data = await self._request("POST", "/margins/orders", json_body=body)
            total = Decimal("0.00")
            span = Decimal("0.00")
            exposure = Decimal("0.00")
            for row in (data or []):
                total += Decimal(str(row.get("total") or "0.00"))
                span += Decimal(str(row.get("span") or "0.00"))
                exposure += Decimal(str(row.get("exposure") or "0.00"))
            elm = compute_expiry_day_elm_inr(legs, today_ist=today_ist)
            return MarginEstimate(
                total_margin_inr=(total + elm).quantize(Decimal("0.01")),
                span_margin_inr=span.quantize(Decimal("0.01")),
                exposure_margin_inr=(exposure + elm).quantize(Decimal("0.01")),
                is_estimated=False,
                provenance=DataProvenance.LIVE,
            )
        except BrokerError:
            raise

    async def get_option_greeks(self, underlying_name: str, expiry_date: date) -> list[BrokerOptionGreekItem]:
        del underlying_name, expiry_date
        return []

    async def estimate_charges(self, order: BrokerOrderRequest) -> BrokerChargeEstimate:
        bd = calculate_option_trade_charges(
            side=order.side,
            price=order.price,
            quantity=order.quantity,
        )
        return BrokerChargeEstimate(
            total_charges_inr=bd.total_charges_inr,
            brokerage_inr=bd.brokerage_inr,
            stt_inr=bd.stt_inr,
            exchange_txn_inr=bd.exchange_txn_inr,
            sebi_fee_inr=bd.sebi_fee_inr,
            stamp_duty_inr=bd.stamp_duty_inr,
            gst_inr=bd.gst_inr,
            is_estimated=True,
        )

    @staticmethod
    def _is_uncertain_error(exc: BrokerError) -> bool:
        code = str(getattr(exc, "code", "") or "").upper()
        if code.startswith("HTTP_") or code in {"ZERODHA_HTTP_ERROR", "INVALID_BROKER_RESPONSE", "BROKER_ERROR"}:
            return True
        return False

    async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
        otype = order.order_type.strip().upper()
        dur = order.duration.strip().upper()
        is_protective_sl = order.variety.strip().upper() == "STOPLOSS" and otype in {
            "STOPLOSS_MARKET",
            "STOPLOSS_LIMIT",
        }
        if (
            otype == "MARKET"
            or (otype == "STOPLOSS_MARKET" and not is_protective_sl)
            or dur == "IOC"
            or order.product_type.strip().upper() == "IOC"
        ):
            raise BrokerError(
                f"Algo {otype}/{dur} orders are forbidden; use LIMIT/SL with DAY validity.",
                code="ALGO_ORDER_TYPE_FORBIDDEN",
            )
        kite_type = "SL-M" if otype == "STOPLOSS_MARKET" else ("SL" if otype in {"STOPLOSS_LIMIT", "SL"} else "LIMIT")
        kite_product = "CNC" if order.product_type.upper() in {"DELIVERY", "CNC"} else (
            "NRML" if order.product_type.upper() == "CARRYFORWARD" else "MIS"
        )
        variety = "regular"
        try:
            data = await self._request(
                "POST",
                f"/orders/{variety}",
                data={
                    "exchange": order.exchange,
                    "tradingsymbol": order.trading_symbol,
                    "transaction_type": order.side.upper(),
                    "quantity": order.quantity,
                    "product": kite_product,
                    "order_type": kite_type,
                    "price": str(order.price),
                    "trigger_price": str(order.trigger_price) if kite_type in {"SL", "SL-M"} else "0",
                    "validity": "DAY",
                    "tag": (order.order_tag or "AIOI")[:20],
                },
                exchange_for_ops=order.exchange,
            )
        except BrokerError as exc:
            if exc.code == "ALGO_ORDER_TYPE_FORBIDDEN":
                raise
            uncertain = self._is_uncertain_error(exc)
            return BrokerOrderResult(
                accepted=False,
                uncertain=uncertain,
                broker_order_id=None,
                status="UNCERTAIN" if uncertain else "REJECTED",
                message=exc.message,
            )
        oid = str((data or {}).get("order_id") or "")
        if not oid:
            return BrokerOrderResult(
                accepted=False,
                uncertain=True,
                broker_order_id=None,
                status="UNCERTAIN",
                message="Zerodha Kite returned no order_id; outcome unknown",
                raw_response=dict(data or {}),
            )
        return BrokerOrderResult(
            accepted=True,
            uncertain=False,
            broker_order_id=oid,
            status="SUBMITTED",
            message="Order accepted by Zerodha Kite",
            raw_response=dict(data or {}),
        )

    async def modify_order(self, broker_order_id: str, order: BrokerOrderRequest) -> BrokerOrderResult:
        kite_type = (
            "SL-M"
            if order.order_type.upper() == "STOPLOSS_MARKET"
            else ("SL" if order.order_type.upper() in {"STOPLOSS_LIMIT", "SL"} else "LIMIT")
        )
        try:
            data = await self._request(
                "PUT",
                f"/orders/regular/{broker_order_id}",
                data={
                    "order_type": kite_type,
                    "quantity": order.quantity,
                    "price": str(order.price),
                    "trigger_price": str(order.trigger_price) if kite_type in {"SL", "SL-M"} else "0",
                    "validity": "DAY",
                },
                exchange_for_ops=order.exchange,
            )
        except BrokerError as exc:
            uncertain = self._is_uncertain_error(exc)
            return BrokerOrderResult(
                accepted=False,
                uncertain=uncertain,
                broker_order_id=broker_order_id,
                status="UNCERTAIN" if uncertain else "REJECTED",
                message=exc.message,
            )
        oid = str((data or {}).get("order_id") or broker_order_id)
        return BrokerOrderResult(
            accepted=True,
            uncertain=False,
            broker_order_id=oid,
            status="OPEN",
            message="Order modified on Zerodha Kite",
            raw_response=dict(data or {}),
        )

    async def cancel_order(self, broker_order_id: str, variety: str = "NORMAL") -> BrokerOrderResult:
        del variety
        try:
            data = await self._request(
                "DELETE",
                f"/orders/regular/{broker_order_id}",
                exchange_for_ops="NFO",
            )
        except BrokerError as exc:
            uncertain = self._is_uncertain_error(exc)
            return BrokerOrderResult(
                accepted=False,
                uncertain=uncertain,
                broker_order_id=broker_order_id,
                status="UNCERTAIN" if uncertain else "REJECTED",
                message=exc.message,
            )
        return BrokerOrderResult(
            accepted=True,
            uncertain=False,
            broker_order_id=str((data or {}).get("order_id") or broker_order_id),
            status="CANCEL_REQUESTED",
            message="Cancel submitted to Zerodha Kite",
            raw_response=dict(data or {}),
        )

    async def get_order_book(self) -> list[BrokerOrderStatusItem]:
        rows = await self._request("GET", "/orders")
        out: list[BrokerOrderStatusItem] = []
        for r in (rows or []):
            ts_raw = r.get("order_timestamp") or r.get("exchange_update_timestamp")
            ts = to_utc(datetime.fromisoformat(str(ts_raw))) if ts_raw else utc_now()
            out.append(
                BrokerOrderStatusItem(
                    broker_order_id=str(r.get("order_id") or ""),
                    trading_symbol=str(r.get("tradingsymbol") or ""),
                    symbol_token=str(r.get("instrument_token") or ""),
                    side=str(r.get("transaction_type") or ""),
                    order_type=str(r.get("order_type") or ""),
                    quantity=int(r.get("quantity") or 0),
                    filled_quantity=int(r.get("filled_quantity") or 0),
                    average_price=Decimal(str(r["average_price"])) if r.get("average_price") else None,
                    status=normalize_broker_order_status(
                        str(r.get("status") or "UNKNOWN"),
                        filled_quantity=int(r.get("filled_quantity") or 0),
                        quantity=int(r.get("quantity") or 0),
                    ),
                    order_tag=r.get("tag"),
                    updated_at_utc=ts,
                    raw_payload=dict(r),
                )
            )
        return out

    async def get_order_status(self, broker_order_id: str) -> BrokerOrderStatusItem | None:
        book = await self.get_order_book()
        return next((item for item in book if item.broker_order_id == broker_order_id), None)

    async def get_trade_book(self) -> list[BrokerTradeItem]:
        rows = await self._request("GET", "/trades")
        out: list[BrokerTradeItem] = []
        for r in (rows or []):
            ts_raw = r.get("fill_timestamp") or r.get("exchange_timestamp")
            ts = to_utc(datetime.fromisoformat(str(ts_raw))) if ts_raw else utc_now()
            out.append(
                BrokerTradeItem(
                    broker_trade_id=str(r.get("trade_id") or ""),
                    broker_order_id=str(r.get("order_id") or ""),
                    trading_symbol=str(r.get("tradingsymbol") or ""),
                    side=str(r.get("transaction_type") or ""),
                    quantity=int(r.get("quantity") or 0),
                    fill_price=Decimal(str(r.get("average_price") or r.get("price") or "0.00")),
                    executed_at_utc=ts,
                )
            )
        return out

    async def get_positions(self) -> list[BrokerPositionItem]:
        data = await self._request("GET", "/portfolio/positions")
        net_rows = (data or {}).get("net") or []
        out: list[BrokerPositionItem] = []
        for r in net_rows:
            out.append(
                BrokerPositionItem(
                    exchange=str(r.get("exchange") or "NFO"),
                    trading_symbol=str(r.get("tradingsymbol") or ""),
                    symbol_token=str(r.get("instrument_token") or ""),
                    product_type=(
                        "CARRYFORWARD"
                        if str(r.get("product") or "").upper() == "NRML"
                        else str(r.get("product") or "INTRADAY")
                    ),
                    net_quantity=int(r.get("quantity") or 0),
                    buy_avg_price=Decimal(str(r.get("buy_price") or "0.00")),
                    sell_avg_price=Decimal(str(r.get("sell_price") or "0.00")),
                    ltp=Decimal(str(r.get("last_price") or "0.00")),
                    realized_pnl_inr=Decimal(str(r.get("realised") or "0.00")),
                    unrealized_pnl_inr=Decimal(str(r.get("unrealised") or "0.00")),
                )
            )
        return out
