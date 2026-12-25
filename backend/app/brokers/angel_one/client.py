from __future__ import annotations

import asyncio
import time
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pyotp

from app.brokers.angel_one.instruments import parse_scrip_master_records
from app.brokers.angel_one.margin import compute_expiry_day_elm_inr
from app.brokers.angel_one.rate_limiter import (
    AsyncTokenBucketLimiter,
    SharedRedisTokenBucket,
    acquire_exchange_ops,
    record_exchange_ops_and_check_alert,
    set_shared_cooldown,
    shared_cooldown_remaining,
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
from app.core.time_utils import IST, UTC, to_ist, to_utc, utc_now

# Sentinel for "broker payload carried no parseable exchange timestamp".
# BrokerQuote.quote_ts_utc is a required datetime, so an unknown exchange
# time is represented by the epoch and STALE provenance — never by
# wall-clock now, which would fabricate a fresh quote (audit H1).
UNKNOWN_EXCHANGE_TS = datetime(1970, 1, 1, tzinfo=UTC)

logger = get_logger(__name__)

SMARTAPI_BASE_URL = "https://apiconnect.angelone.in"
TIMEFRAME_TO_SMARTAPI = {
    "1m": "ONE_MINUTE",
    "3m": "THREE_MINUTE",
    "5m": "FIVE_MINUTE",
    "15m": "FIFTEEN_MINUTE",
    "30m": "THIRTY_MINUTE",
    "60m": "ONE_HOUR",
    "1D": "ONE_DAY",
}


class AngelOneAdapter(BrokerAdapter):
    """Production Angel One SmartAPI REST adapter with strict rate limits and error classification."""

    adapter_name = "angel_one"

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._jwt_token: str | None = None
        self._refresh_token: str | None = None
        self._feed_token: str | None = None
        self._session_date_ist: date | None = None
        self._auth_lock = asyncio.Lock()
        self._hist_lock = asyncio.Lock()
        self._quote_lock = asyncio.Lock()

        self._hist_limiter = SharedRedisTokenBucket("angel:hist", rate_per_second=0.5, capacity=1)
        # SmartAPI /market/v1/quote/ enforces 1 req/sec; keep strictly below 1 req/s with capacity=1
        self._quote_limiter = SharedRedisTokenBucket("angel:quote", rate_per_second=0.9, capacity=1)
        self._read_limiter = SharedRedisTokenBucket("angel:read", rate_per_second=2.0, capacity=2)
        # Pacing across non-order REST endpoints prevents concurrent /quote + getCandleData bursts hitting 403 WAF,
        # while keeping dedicated per-endpoint buckets (_quote_limiter 0.9/s, _hist_limiter 0.5/s) strictly enforced.
        self._global_read_limiter = SharedRedisTokenBucket("angel:global_read", rate_per_second=2.5, capacity=2)
        self._ops_cap = max(1, min(10, int(self.settings.angel_ops_limit_per_second)))
        self._order_limiters: dict[str, SharedRedisTokenBucket] = {}
        self._order_limiter = self._get_order_limiter("NFO")
        self._cooldown_until: float = 0.0
        self._hist_cooldown_until: float = 0.0
        self._transport = transport
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None

    def _get_http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._http_client is None or self._http_client.is_closed or self._http_loop is not loop:
            self._http_client = httpx.AsyncClient(
                base_url=SMARTAPI_BASE_URL,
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

    def _get_order_limiter(self, exchange: str) -> SharedRedisTokenBucket:
        exch = (exchange or "NFO").strip().upper() or "NFO"
        limiter = self._order_limiters.get(exch)
        if limiter is None:
            limiter = SharedRedisTokenBucket(
                f"angel:order:{exch}",
                rate_per_second=float(self._ops_cap),
                capacity=self._ops_cap,
            )
            self._order_limiters[exch] = limiter
        return limiter

    def get_session_state(self) -> dict[str, Any]:
        today_ist = to_ist(utc_now()).date()
        return {
            "authenticated": bool(self._jwt_token),
            "session_date_ist": self._session_date_ist.isoformat() if self._session_date_ist else None,
            "today_ist": today_ist.isoformat(),
            "valid_for_today": bool(self._jwt_token and self._session_date_ist == today_ist),
        }

    async def _ensure_authenticated(self) -> None:
        today_ist = to_ist(utc_now()).date()
        if self._jwt_token and (
            self._session_date_ist == today_ist
            or (self._session_date_ist is None and self.settings.environment == "test")
        ):
            return
        async with self._auth_lock:
            today_ist = to_ist(utc_now()).date()
            if self._jwt_token and self._session_date_ist != today_ist:
                if self._session_date_ist is None and self.settings.environment == "test":
                    return
                logger.info(
                    "angel_session_rollover_reauth",
                    previous_session_date=self._session_date_ist.isoformat() if self._session_date_ist else None,
                    today_ist=today_ist.isoformat(),
                )
                self._jwt_token = None
                self._refresh_token = None
                self._feed_token = None
                self._session_date_ist = None
            if not self._jwt_token:
                await self.authenticate()

    def _headers(self) -> dict[str, str]:
        api_key = self.settings.angel_api_key.strip()
        static_ip = (self.settings.angel_static_ip or "127.0.0.1").strip()
        if not api_key:
            raise BrokerError("Angel One API key is not configured", code="BROKER_NOT_CONFIGURED")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ai-options-intelligence/0.2",
            "X-UserType": "USER",
            "X-SourceID": "WEB",
            "X-ClientLocalIP": static_ip,
            "X-ClientPublicIP": static_ip,
            "X-MACAddress": "00:00:00:00:00:00",
            "X-PrivateKey": api_key,
        }
        if self._jwt_token:
            headers["Authorization"] = f"Bearer {self._jwt_token}"
        return headers

    async def _refresh_session_single_flight(self, stale_token: str | None, *, full_reauth: bool = False) -> None:
        """M-22: coalesce concurrent 401/token-expiry refreshes.

        Only the first coroutine to take the auth lock rotates tokens;
        waiters that find a different (fresh) token simply retry.
        """
        async with self._auth_lock:
            if self._jwt_token and self._jwt_token != stale_token:
                return
            if full_reauth:
                await self.authenticate()
            else:
                await self.refresh_session()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        limiter: AsyncTokenBucketLimiter | SharedRedisTokenBucket,
        json_body: dict[str, Any] | None = None,
        retry_safe: bool = True,
        requires_auth: bool = True,
        is_order_op: bool = False,
        exchange: str | None = None,
    ) -> dict[str, Any]:
        if requires_auth:
            await self._ensure_authenticated()

        last_exc: Exception | None = None
        attempts = 3 if retry_safe else 1
        refreshed_auth = False
        is_hist_path = path.startswith("/rest/secure/angelbroking/historical/")
        for attempt in range(attempts):
            while True:
                active_cooldown = self._hist_cooldown_until if is_hist_path else self._cooldown_until
                cooldown_rem = active_cooldown - time.monotonic()
                if cooldown_rem <= 0:
                    break
                await asyncio.sleep(cooldown_rem)
            # M-23: honour cooldowns published by other processes.
            shared_rem = await shared_cooldown_remaining("angel:hist" if is_hist_path else "angel:global")
            if shared_rem > 0:
                await asyncio.sleep(min(shared_rem, 5.0))
            await limiter.acquire()
            if is_order_op:
                # M-23: blocking shared OPS bucket (all brokers, per exchange).
                await acquire_exchange_ops(
                    exchange or "NFO",
                    ops_limit=self.settings.angel_ops_limit_per_second,
                )
                await record_exchange_ops_and_check_alert(
                    exchange or "NFO",
                    ops_limit=self.settings.angel_ops_limit_per_second,
                    alert_threshold_pct=self.settings.angel_ops_alert_threshold_pct,
                )
            else:
                await self._global_read_limiter.acquire()
            while True:
                active_cooldown = self._hist_cooldown_until if is_hist_path else self._cooldown_until
                cooldown_rem = active_cooldown - time.monotonic()
                if cooldown_rem <= 0:
                    break
                await asyncio.sleep(cooldown_rem)
            token_before_request = self._jwt_token
            try:
                client = self._get_http_client()
                response = await client.request(method, path, headers=self._headers(), json=json_body)
                if response.status_code == 401 and requires_auth and retry_safe and not refreshed_auth:
                    refreshed_auth = True
                    await self._refresh_session_single_flight(token_before_request)
                    continue
                if response.status_code == 403:
                    lower_body = response.text[:160].lower()
                    logger.warning(
                        "smartapi_http_error",
                        status_code=403,
                        path=path,
                        attempt=attempt,
                        body_class=(
                            "token"
                            if any(tok in lower_body for tok in ("token", "jwt", "ag800"))
                            else "rate_limit"
                            if "exceeding access rate" in lower_body
                            else "other"
                        ),
                    )
                    if (
                        requires_auth
                        and retry_safe
                        and not refreshed_auth
                        and any(tok in lower_body for tok in ("token", "jwt", "ag800"))
                    ):
                        refreshed_auth = True
                        await self._refresh_session_single_flight(token_before_request)
                        continue
                    is_rate_limit_403 = "exceeding access rate" in lower_body
                    max_attempt_for_403 = 1 if (is_hist_path and is_rate_limit_403) else (attempts - 1)
                    if retry_safe and attempt < max_attempt_for_403:
                        wait_s = (1.5 if (is_hist_path and is_rate_limit_403) else 1.2) * (2**attempt)
                        if is_hist_path:
                            self._hist_cooldown_until = max(self._hist_cooldown_until, time.monotonic() + wait_s)
                        else:
                            self._cooldown_until = max(self._cooldown_until, time.monotonic() + wait_s)
                        await set_shared_cooldown("angel:hist" if is_hist_path else "angel:global", wait_s)
                        await asyncio.sleep(wait_s)
                        continue
                    if is_hist_path and is_rate_limit_403:
                        self._hist_cooldown_until = max(self._hist_cooldown_until, time.monotonic() + 3.0)
                    raise BrokerError(f"SmartAPI HTTP {response.status_code}", code="HTTP_403")
                if response.status_code in {429, 500, 502, 503, 504}:
                    if retry_safe and attempt < attempts - 1:
                        wait_s = (1.2 if response.status_code == 429 else 0.6) * (2**attempt)
                        if response.status_code == 429:
                            if is_hist_path:
                                self._hist_cooldown_until = max(self._hist_cooldown_until, time.monotonic() + wait_s)
                            else:
                                self._cooldown_until = max(self._cooldown_until, time.monotonic() + wait_s)
                            await set_shared_cooldown("angel:hist" if is_hist_path else "angel:global", wait_s)
                        await asyncio.sleep(wait_s)
                        continue
                    raise BrokerError(f"SmartAPI HTTP {response.status_code}", code=f"HTTP_{response.status_code}")
                try:
                    payload = response.json()
                except ValueError as exc:
                    last_exc = exc
                    if retry_safe and attempt < attempts - 1:
                        await asyncio.sleep(0.6 * (2**attempt))
                        continue
                    raise BrokerError(
                        f"Unexpected SmartAPI non-JSON response (HTTP {response.status_code})",
                        code="INVALID_BROKER_RESPONSE",
                    ) from exc
                if not isinstance(payload, dict):
                    raise BrokerError("Unexpected SmartAPI non-object response")
                if not payload.get("status", False):
                    err_code = str(payload.get("errorcode", "SMARTAPI_ERROR"))
                    err_msg = str(payload.get("message", "SmartAPI request failed"))
                    is_token_expired = err_code in {"AG8001", "AG8002", "AB1010"}
                    if is_token_expired and requires_auth and retry_safe and not refreshed_auth:
                        refreshed_auth = True
                        await self._refresh_session_single_flight(token_before_request, full_reauth=True)
                        continue
                    if err_code in {"AB1021", "AB1004"} and retry_safe and attempt < attempts - 1:
                        await asyncio.sleep(1.2 * (2**attempt))
                        continue
                    raise BrokerError(f"SmartAPI {err_code}: {err_msg}", code=err_code)
                return payload
            except BrokerError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if retry_safe and attempt < attempts - 1:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                raise BrokerError(f"SmartAPI transport failure: {type(exc).__name__}") from exc
        raise BrokerError(f"SmartAPI request exhausted retries: {last_exc}")

    async def authenticate(self) -> bool:
        api_key = self.settings.angel_api_key.strip()
        client_id = self.settings.angel_client_id.strip()
        password = self.settings.angel_password.strip()
        totp_secret = self.settings.angel_totp_secret.strip().replace(" ", "")

        if not all([api_key, client_id, password, totp_secret]):
            raise BrokerError(
                "Angel One credentials incomplete "
                "(ensure ANGEL_API_KEY, ANGEL_CLIENT_ID, ANGEL_PASSWORD, ANGEL_TOTP_SECRET are set)",
                code="BROKER_CREDS_MISSING",
            )

        totp_code = pyotp.TOTP(totp_secret).now()
        payload = await self._request(
            "POST",
            "/rest/auth/angelbroking/user/v1/loginByPassword",
            limiter=self._read_limiter,
            json_body={
                "clientcode": client_id,
                "password": password,
                "totp": totp_code,
            },
            retry_safe=False,
            requires_auth=False,
        )
        data = payload.get("data") or {}
        self._jwt_token = data.get("jwtToken")
        self._refresh_token = data.get("refreshToken")
        self._feed_token = data.get("feedToken")
        if self._jwt_token:
            self._session_date_ist = to_ist(utc_now()).date()
        return bool(self._jwt_token)

    async def refresh_session(self) -> bool:
        today_ist = to_ist(utc_now()).date()
        if not self._refresh_token or (self._session_date_ist is not None and self._session_date_ist != today_ist):
            self._jwt_token = None
            self._refresh_token = None
            self._feed_token = None
            self._session_date_ist = None
            return await self.authenticate()
        payload = await self._request(
            "POST",
            "/rest/auth/angelbroking/jwt/v1/generateTokens",
            limiter=self._read_limiter,
            json_body={"refreshToken": self._refresh_token},
            retry_safe=False,
            requires_auth=False,
        )
        data = payload.get("data") or {}
        self._jwt_token = data.get("jwtToken")
        self._refresh_token = data.get("refreshToken", self._refresh_token)
        self._feed_token = data.get("feedToken", self._feed_token)
        if self._jwt_token:
            self._session_date_ist = to_ist(utc_now()).date()
        return bool(self._jwt_token)

    async def logout(self) -> bool:
        async with self._auth_lock:
            had_token = bool(self._jwt_token)
            client_id = self.settings.angel_client_id.strip()
            try:
                if had_token and client_id and self.settings.angel_api_key.strip():
                    await self._request(
                        "POST",
                        "/rest/secure/angelbroking/user/v1/logout",
                        limiter=self._read_limiter,
                        json_body={"clientcode": client_id},
                        retry_safe=False,
                        requires_auth=False,
                    )
            except BrokerError as exc:
                logger.warning("angel_logout_remote_error", code=exc.code, message=exc.message)
            finally:
                self._jwt_token = None
                self._refresh_token = None
                self._feed_token = None
                self._session_date_ist = None
            return True

    async def get_profile(self) -> dict[str, Any]:
        payload = await self._request(
            "GET",
            "/rest/secure/angelbroking/user/v1/getProfile",
            limiter=self._read_limiter,
        )
        return dict(payload.get("data") or {})

    async def get_instruments(self) -> list[InstrumentSpec]:
        async with httpx.AsyncClient(timeout=90.0) as client:
            res = await client.get(self.settings.angel_scrip_master_url)
            res.raise_for_status()
            records = res.json()
        if not isinstance(records, list):
            raise BrokerError("Scrip master did not return JSON array")
        return parse_scrip_master_records(records)

    @staticmethod
    def _parse_exchange_timestamp(q: dict[str, Any]) -> datetime | None:
        """Parse SmartAPI exchange timestamp (IST string or epoch) into UTC.

        Returns ``None`` when no field parses — the caller marks the quote
        STALE with the epoch sentinel. Substituting wall-clock now here
        would fabricate freshness and defeat every staleness gate (H1).
        """
        for key in ("exchFeedTime", "exchTradeTime", "lastTradeTime", "exchange_timestamp"):
            raw = q.get(key)
            if raw is None or raw == "":
                continue
            if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.strip().isdigit()):
                try:
                    epoch = float(raw)
                    if epoch > 1e15:  # microseconds
                        epoch /= 1e6
                    elif epoch > 1e12:  # milliseconds
                        epoch /= 1000.0
                    if epoch <= 0:
                        continue
                    return datetime.fromtimestamp(epoch, tz=UTC)
                except (OverflowError, OSError, ValueError):
                    continue
            text = str(raw).strip()
            try:
                parsed = datetime.fromisoformat(text)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=IST)
                return to_utc(parsed)
            except ValueError:
                pass
            for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
                try:
                    return to_utc(datetime.strptime(text, fmt).replace(tzinfo=IST))
                except ValueError:
                    continue
        return None

    @classmethod
    def _parse_quote_item(cls, exchange: str, token: str, trading_symbol: str, q: dict[str, Any]) -> BrokerQuote:
        depth = q.get("depth") or {}
        buy_levels = depth.get("buy") or []
        sell_levels = depth.get("sell") or []
        bid_top = buy_levels[0] if buy_levels else {}
        sell_top = sell_levels[0] if sell_levels else {}
        bid_p = Decimal(str(bid_top["price"])) if bid_top.get("price") is not None else None
        ask_p = Decimal(str(sell_top["price"])) if sell_top.get("price") is not None else None
        bid_q = int(bid_top["quantity"]) if bid_top.get("quantity") is not None else None
        ask_q = int(sell_top["quantity"]) if sell_top.get("quantity") is not None else None
        bids = [
            DepthLevel(
                price=Decimal(str(lvl["price"])),
                quantity=int(lvl.get("quantity") or 0),
                orders=int(lvl.get("orders") or 1),
            )
            for lvl in buy_levels[:5]
            if isinstance(lvl, dict) and lvl.get("price") is not None
        ]
        asks = [
            DepthLevel(
                price=Decimal(str(lvl["price"])),
                quantity=int(lvl.get("quantity") or 0),
                orders=int(lvl.get("orders") or 1),
            )
            for lvl in sell_levels[:5]
            if isinstance(lvl, dict) and lvl.get("price") is not None
        ]

        exchange_ts = cls._parse_exchange_timestamp(q)
        return BrokerQuote(
            exchange=exchange,
            token=token,
            trading_symbol=trading_symbol,
            ltp=Decimal(str(q.get("ltp", "0"))),
            open_price=Decimal(str(q["open"])) if q.get("open") is not None else None,
            high_price=Decimal(str(q["high"])) if q.get("high") is not None else None,
            low_price=Decimal(str(q["low"])) if q.get("low") is not None else None,
            prev_close=Decimal(str(q["close"])) if q.get("close") is not None else None,
            bid_price=bid_p,
            ask_price=ask_p,
            bid_qty=bid_q,
            ask_qty=ask_q,
            volume=int(q.get("tradeVolume", 0) or 0),
            open_interest=int(q["opnInterest"]) if q.get("opnInterest") is not None else None,
            quote_ts_utc=exchange_ts if exchange_ts is not None else UNKNOWN_EXCHANGE_TS,
            provenance=DataProvenance.LIVE if exchange_ts is not None else DataProvenance.STALE,
            bids=bids,
            asks=asks,
        )

    async def get_quotes_batch(self, items: list[tuple[str, str, str]]) -> dict[tuple[str, str], BrokerQuote]:
        """Batch-fetch quotes via SmartAPI /quote/ (max 50 tokens per request)."""
        if not items:
            return {}
        sym_by_key = {(ex, tok): sym for ex, tok, sym in items}
        by_exchange: dict[str, list[str]] = {}
        for ex, tok, _ in items:
            by_exchange.setdefault(ex, []).append(tok)

        result: dict[tuple[str, str], BrokerQuote] = {}
        for ex, tokens in by_exchange.items():
            for i in range(0, len(tokens), 50):
                chunk = tokens[i : i + 50]
                async with self._quote_lock:
                    payload = await self._request(
                        "POST",
                        "/rest/secure/angelbroking/market/v1/quote/",
                        limiter=self._quote_limiter,
                        json_body={"mode": "FULL", "exchangeTokens": {ex: chunk}},
                    )
                for q in (payload.get("data") or {}).get("fetched") or []:
                    tok = str(q.get("symbolToken") or "")
                    if not tok:
                        continue
                    q_ex = str(q.get("exchange") or ex)
                    sym = sym_by_key.get((q_ex, tok), str(q.get("tradingSymbol") or tok))
                    result[(q_ex, tok)] = self._parse_quote_item(q_ex, tok, sym, q)
        return result

    async def get_quote(self, exchange: str, token: str, trading_symbol: str) -> BrokerQuote:
        async with self._quote_lock:
            payload = await self._request(
                "POST",
                "/rest/secure/angelbroking/market/v1/quote/",
                limiter=self._quote_limiter,
                json_body={"mode": "FULL", "exchangeTokens": {exchange: [token]}},
            )
        fetched = (payload.get("data") or {}).get("fetched") or []
        if not fetched:
            raise BrokerError(f"Empty quote response for {exchange}:{token}")
        return self._parse_quote_item(exchange, token, trading_symbol, fetched[0])

    async def get_historical_candles(
        self,
        exchange: str,
        token: str,
        timeframe: str,
        from_dt_utc: datetime,
        to_dt_utc: datetime,
    ) -> list[BrokerCandle]:
        interval = TIMEFRAME_TO_SMARTAPI.get(timeframe)
        if not interval:
            raise BrokerError(f"Unsupported SmartAPI candle timeframe: {timeframe}")

        from_ist = to_utc(from_dt_utc).astimezone(IST).strftime("%Y-%m-%d %H:%M")
        to_ist = to_utc(to_dt_utc).astimezone(IST).strftime("%Y-%m-%d %H:%M")
        async with self._hist_lock:
            payload = await self._request(
                "POST",
                "/rest/secure/angelbroking/historical/v1/getCandleData",
                limiter=self._hist_limiter,
                json_body={
                    "exchange": exchange,
                    "symboltoken": token,
                    "interval": interval,
                    "fromdate": from_ist,
                    "todate": to_ist,
                },
            )
        rows = payload.get("data") or []
        candles: list[BrokerCandle] = []
        for row in rows:
            ts = datetime.fromisoformat(str(row[0])).astimezone(utc_now().tzinfo)
            candles.append(
                BrokerCandle(
                    candle_ts_utc=ts,
                    open_price=Decimal(str(row[1])),
                    high_price=Decimal(str(row[2])),
                    low_price=Decimal(str(row[3])),
                    close_price=Decimal(str(row[4])),
                    volume=int(row[5]),
                    provenance=DataProvenance.LIVE,
                )
            )
        return candles

    async def subscribe_market_data(self, tokens: list[tuple[str, str]]) -> None:
        logger.info("angel_one_subscribe_requested", count=len(tokens))

    async def unsubscribe_market_data(self, tokens: list[tuple[str, str]]) -> None:
        logger.info("angel_one_unsubscribe_requested", count=len(tokens))

    async def get_funds(self) -> BrokerFunds:
        payload = await self._request(
            "GET",
            "/rest/secure/angelbroking/user/v1/getRMS",
            limiter=self._read_limiter,
        )
        data = payload.get("data") or {}
        avail = Decimal(str(data.get("availablecash", "0")))
        net = Decimal(str(data.get("net", avail)))
        util = Decimal(str(data.get("utiliseddebits", "0")))
        col = Decimal(str(data.get("collateral", "0")))
        return BrokerFunds(
            available_cash_inr=avail,
            collateral_inr=col,
            utilized_margin_inr=util,
            net_available_inr=net,
            provenance=DataProvenance.LIVE,
        )

    async def get_margin(self, legs: list[MarginLegRequest]) -> MarginEstimate:
        positions_body = [
            {
                "exchange": leg.exchange,
                "qty": leg.quantity,
                "price": float(leg.price),
                "productType": leg.product_type,
                "token": leg.token,
                "tradeType": leg.side.upper(),
                "orderType": "LIMIT" if leg.price > 0 else "MARKET",
            }
            for leg in legs[:50]
        ]
        payload = await self._request(
            "POST",
            "/rest/secure/angelbroking/margin/v1/batch",
            limiter=self._read_limiter,
            json_body={"positions": positions_body},
        )
        data = payload.get("data") or {}
        comps = data.get("marginComponents") or {}
        elm_addon = compute_expiry_day_elm_inr(legs)
        total_margin = Decimal(str(data.get("totalMarginRequired", "0"))) + elm_addon
        exposure_margin = Decimal(str(comps.get("exposureMargin", "0"))) + elm_addon
        return MarginEstimate(
            total_margin_inr=total_margin,
            span_margin_inr=Decimal(str(comps.get("spanMargin", "0"))),
            exposure_margin_inr=exposure_margin,
            is_estimated=False,
            provenance=DataProvenance.LIVE,
        )

    async def get_option_greeks(self, underlying_name: str, expiry_date: date) -> list[BrokerOptionGreekItem]:
        payload = await self._request(
            "POST",
            "/rest/secure/angelbroking/marketData/v1/optionGreek",
            limiter=self._read_limiter,
            json_body={
                "name": underlying_name.upper(),
                "expirydate": expiry_date.strftime("%d%b%Y").upper(),
            },
        )
        items: list[BrokerOptionGreekItem] = []
        for row in payload.get("data") or []:
            items.append(
                BrokerOptionGreekItem(
                    strike_price=Decimal(str(row.get("strikePrice", "0"))),
                    option_type=str(row.get("optionType", "")),
                    delta=Decimal(str(row["delta"])) if row.get("delta") is not None else None,
                    gamma=Decimal(str(row["gamma"])) if row.get("gamma") is not None else None,
                    theta=Decimal(str(row["theta"])) if row.get("theta") is not None else None,
                    vega=Decimal(str(row["vega"])) if row.get("vega") is not None else None,
                    implied_volatility=Decimal(str(row["impliedVolatility"]))
                    if row.get("impliedVolatility") is not None
                    else None,
                    trade_volume=int(row["tradeVolume"]) if row.get("tradeVolume") is not None else None,
                )
            )
        return items

    async def estimate_charges(self, order: BrokerOrderRequest) -> BrokerChargeEstimate:
        payload = await self._request(
            "POST",
            "/rest/secure/angelbroking/brokerage/v1/estimateCharges",
            limiter=self._read_limiter,
            json_body={
                "orders": [
                    {
                        "product_type": order.product_type,
                        "transaction_type": order.side,
                        "quantity": str(order.quantity),
                        "price": str(order.price),
                        "exchange": order.exchange,
                        "symbol_name": order.trading_symbol,
                        "token": order.symbol_token,
                    }
                ]
            },
        )
        data = payload.get("data") or {}
        summary = data.get("summary") or {}
        charges_list = data.get("charges") or []
        first_charge = charges_list[0] if isinstance(charges_list, list) and charges_list else {}
        breakup_items = first_charge.get("breakup") or summary.get("breakup") or []
        by_name: dict[str, Decimal] = {}
        if isinstance(breakup_items, list):
            for entry in breakup_items:
                if isinstance(entry, dict) and entry.get("name"):
                    by_name[str(entry["name"]).strip().lower()] = Decimal(str(entry.get("amount", "0")))

        def _pick(*keys: str) -> Decimal:
            for k in keys:
                if k.lower() in by_name:
                    return by_name[k.lower()]
                if first_charge.get(k) is not None:
                    return Decimal(str(first_charge[k]))
                if summary.get(k) is not None:
                    return Decimal(str(summary[k]))
            return Decimal("0.00")

        total = Decimal(str(summary.get("total_charges", first_charge.get("total_charges", "0"))))
        return BrokerChargeEstimate(
            total_charges_inr=total,
            brokerage_inr=_pick("brokerage", "Brokerage"),
            stt_inr=_pick("stt", "STT"),
            exchange_txn_inr=_pick("exchange_txn_charge", "Exchange Transaction Charges"),
            sebi_fee_inr=_pick("sebi_turnover_fee", "SEBI Turnover Fees"),
            stamp_duty_inr=_pick("stamp_duty", "Stamp Duty"),
            gst_inr=_pick("gst", "GST", "Taxes"),
            is_estimated=False,
        )

    @staticmethod
    def _validate_algo_order(order: BrokerOrderRequest) -> str | None:
        ot = order.order_type.upper()
        # Protective broker-side stop-loss orders (STOPLOSS variety) are
        # risk-reducing, not algo entry orders: SL-M must remain placeable
        # or the broker_sl_order_type=STOPLOSS_MARKET option is a trap
        # that strips gap protection (H-13).
        is_protective_sl = order.variety.upper() == "STOPLOSS" and ot in {"STOPLOSS_MARKET", "STOPLOSS_LIMIT"}
        if ot == "MARKET" or (ot == "STOPLOSS_MARKET" and not is_protective_sl):
            return f"Algo {ot} orders are prohibited; use marketable LIMIT orders."
        if order.duration.upper() == "IOC":
            return "IOC duration is prohibited on algo orders; use DAY marketable-limit orders."
        return None

    @staticmethod
    def _is_uncertain_error(exc: BrokerError) -> bool:
        """Classify a broker failure by phase (H-02).

        Failures where request bytes may already have reached the broker
        (transport, timeout, gateway 5xx/403/429, non-JSON body) are
        UNCERTAIN: the order may be live. Only explicit broker rejection
        payloads (SmartAPI errorcode responses) and pre-send validation
        failures are definite rejections.
        """
        code = str(getattr(exc, "code", "") or "").upper()
        if code.startswith("HTTP_") or code in {"INVALID_BROKER_RESPONSE", "BROKER_ERROR"}:
            return True
        if code in {"BROKER_NOT_CONFIGURED", "BROKER_CREDS_MISSING"}:
            return False
        msg = str(getattr(exc, "message", "") or "").lower()
        if any(tok in msg for tok in ("transport failure", "timeout", "non-json", "non-object", "exhausted retries")):
            return True
        # Explicit SmartAPI errorcode payload (e.g. AB1019, AG8001): the
        # broker processed and rejected the request — definite.
        return False

    async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
        """Submit order ONCE. Never auto-retries on timeout/uncertain outcome."""
        normalized_product = "DELIVERY" if order.product_type.upper() == "CNC" else order.product_type.upper()
        if normalized_product == "DELIVERY" and order.exchange.upper() not in {"NSE", "BSE"}:
            return BrokerOrderResult(
                accepted=False,
                uncertain=False,
                broker_order_id=None,
                status="REJECTED",
                message="DELIVERY (CNC) orders are only valid for NSE/BSE cash equities",
            )
        forbidden_reason = self._validate_algo_order(order)
        if forbidden_reason is not None:
            logger.error("forbidden_algo_order_blocked", symbol=order.trading_symbol, reason=forbidden_reason)
            return BrokerOrderResult(
                accepted=False,
                uncertain=False,
                broker_order_id=None,
                status="REJECTED",
                message=forbidden_reason,
            )
        body = {
            "variety": order.variety,
            "tradingsymbol": order.trading_symbol,
            "symboltoken": order.symbol_token,
            "transactiontype": order.side,
            "exchange": order.exchange,
            "ordertype": order.order_type,
            "producttype": normalized_product,
            "duration": order.duration,
            "price": str(order.price),
            "triggerprice": str(order.trigger_price),
            "quantity": str(order.quantity),
            "ordertag": order.order_tag[:20],
        }
        try:
            payload = await self._request(
                "POST",
                "/rest/secure/angelbroking/order/v1/placeOrder",
                limiter=self._get_order_limiter(order.exchange),
                json_body=body,
                retry_safe=False,
                is_order_op=True,
                exchange=order.exchange,
            )
            data = payload.get("data") or {}
            order_id = data.get("orderid")
            if not order_id:
                # Broker said OK but gave no order id: outcome is not
                # trackable by id — treat as uncertain (tag recovery),
                # never as a clean acceptance (L-12).
                return BrokerOrderResult(
                    accepted=False,
                    uncertain=True,
                    broker_order_id=None,
                    status="UNCERTAIN",
                    message="SmartAPI accepted order without returning an order id",
                    raw_response=payload,
                )
            return BrokerOrderResult(
                accepted=True,
                uncertain=False,
                broker_order_id=str(order_id),
                status="SUBMITTED",
                message=str(payload.get("message", "Order submitted")),
                raw_response=payload,
            )
        except BrokerError as exc:
            uncertain = self._is_uncertain_error(exc)
            return BrokerOrderResult(
                accepted=False,
                uncertain=uncertain,
                broker_order_id=None,
                status="UNCERTAIN" if uncertain else "REJECTED",
                message=exc.message,
            )

    async def modify_order(self, broker_order_id: str, order: BrokerOrderRequest) -> BrokerOrderResult:
        forbidden_reason = self._validate_algo_order(order)
        if forbidden_reason is not None:
            logger.error(
                "forbidden_algo_modify_blocked",
                broker_order_id=broker_order_id,
                symbol=order.trading_symbol,
                reason=forbidden_reason,
            )
            return BrokerOrderResult(
                accepted=False,
                uncertain=False,
                broker_order_id=broker_order_id,
                status="REJECTED",
                message=forbidden_reason,
            )
        normalized_product = "DELIVERY" if order.product_type.upper() == "CNC" else order.product_type.upper()
        try:
            payload = await self._request(
                "POST",
                "/rest/secure/angelbroking/order/v1/modifyOrder",
                limiter=self._get_order_limiter(order.exchange),
                json_body={
                    "variety": order.variety,
                    "orderid": broker_order_id,
                    "ordertype": order.order_type,
                    "producttype": normalized_product,
                    "duration": order.duration,
                    "price": str(order.price),
                    "triggerprice": str(order.trigger_price),
                    "quantity": str(order.quantity),
                    "tradingsymbol": order.trading_symbol,
                    "symboltoken": order.symbol_token,
                    "exchange": order.exchange,
                },
                retry_safe=False,
                is_order_op=True,
                exchange=order.exchange,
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
        # A successful modify means the order is live at the new terms;
        # report canonical OPEN, never raw "MODIFIED" (CRIT-01).
        return BrokerOrderResult(
            accepted=True,
            broker_order_id=broker_order_id,
            status="OPEN",
            message="Order modified",
            raw_response=payload,
        )

    async def cancel_order(
        self,
        broker_order_id: str,
        variety: str = "NORMAL",
        *,
        exchange: str = "NFO",
    ) -> BrokerOrderResult:
        try:
            payload = await self._request(
                "POST",
                "/rest/secure/angelbroking/order/v1/cancelOrder",
                limiter=self._get_order_limiter(exchange),
                json_body={"variety": variety, "orderid": broker_order_id},
                retry_safe=False,
                is_order_op=True,
                exchange=exchange,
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
            broker_order_id=broker_order_id,
            status="CANCEL_REQUESTED",
            raw_response=payload,
        )

    async def get_order_book(self) -> list[BrokerOrderStatusItem]:
        payload = await self._request(
            "GET",
            "/rest/secure/angelbroking/order/v1/getOrderBook",
            limiter=self._read_limiter,
        )
        items: list[BrokerOrderStatusItem] = []
        for row in payload.get("data") or []:
            qty = int(row.get("quantity", 0) or 0)
            filled = int(row.get("filledshares", 0) or 0)
            items.append(
                BrokerOrderStatusItem(
                    broker_order_id=str(row.get("orderid", "")),
                    trading_symbol=str(row.get("tradingsymbol", "")),
                    symbol_token=str(row.get("symboltoken", "")),
                    side=str(row.get("transactiontype", "")),
                    order_type=str(row.get("ordertype", "")),
                    quantity=qty,
                    filled_quantity=filled,
                    average_price=Decimal(str(row.get("averageprice", "0"))) if row.get("averageprice") else None,
                    status=normalize_broker_order_status(
                        str(row.get("orderstatus", "UNKNOWN")), filled_quantity=filled, quantity=qty
                    ),
                    order_tag=row.get("ordertag"),
                    updated_at_utc=utc_now(),
                    raw_payload=row,
                )
            )
        return items

    async def get_order_status(self, broker_order_id: str) -> BrokerOrderStatusItem | None:
        orders = await self.get_order_book()
        return next((o for o in orders if o.broker_order_id == broker_order_id), None)

    async def get_trade_book(self) -> list[BrokerTradeItem]:
        payload = await self._request(
            "GET",
            "/rest/secure/angelbroking/order/v1/getTradeBook",
            limiter=self._read_limiter,
        )
        items: list[BrokerTradeItem] = []
        for row in payload.get("data") or []:
            items.append(
                BrokerTradeItem(
                    broker_trade_id=str(row.get("fillid", "")),
                    broker_order_id=str(row.get("orderid", "")),
                    trading_symbol=str(row.get("tradingsymbol", "")),
                    side=str(row.get("transactiontype", "")),
                    quantity=int(row.get("fillsize", 0) or 0),
                    fill_price=Decimal(str(row.get("fillprice", "0"))),
                    executed_at_utc=utc_now(),
                )
            )
        return items

    async def get_positions(self) -> list[BrokerPositionItem]:
        payload = await self._request(
            "GET",
            "/rest/secure/angelbroking/order/v1/getPosition",
            limiter=self._read_limiter,
        )
        items: list[BrokerPositionItem] = []
        for row in payload.get("data") or []:
            items.append(
                BrokerPositionItem(
                    exchange=str(row.get("exchange", "NFO")),
                    trading_symbol=str(row.get("tradingsymbol", "")),
                    symbol_token=str(row.get("symboltoken", "")),
                    product_type=str(row.get("producttype", "INTRADAY")),
                    net_quantity=int(row.get("netqty", 0) or 0),
                    buy_avg_price=Decimal(str(row.get("buyavgprice", "0"))),
                    sell_avg_price=Decimal(str(row.get("sellavgprice", "0"))),
                    ltp=Decimal(str(row.get("ltp", "0"))),
                    realized_pnl_inr=Decimal(str(row.get("realised", "0"))),
                    unrealized_pnl_inr=Decimal(str(row.get("unrealised", "0"))),
                )
            )
        return items
