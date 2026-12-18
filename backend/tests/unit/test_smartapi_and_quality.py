from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from app.brokers.angel_one.client import AngelOneAdapter
from app.brokers.angel_one.instruments import parse_scrip_master_records
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.angel_one.websocket import DuplicateTickFilter, normalize_smartapi_tick
from app.brokers.base import BrokerQuote
from app.brokers.factory import get_broker_adapter, reset_broker_adapter
from app.core.config import DataProvenance, Settings, TradingMode
from app.core.exceptions import BrokerError
from app.market_data.quality.validator import validate_quote_quality


def test_scrip_master_scaling_and_option_parsing() -> None:
    records = [
        {
            "token": "99926000",
            "symbol": "NIFTY",
            "name": "NIFTY",
            "expiry": "",
            "strike": "-1.000000",
            "lotsize": "1",
            "instrumenttype": "AMXIDX",
            "exch_seg": "NSE",
            "tick_size": "5.000000",
        },
        {
            "token": "48215",
            "symbol": "NIFTY03DEC2624500CE",
            "name": "NIFTY",
            "expiry": "03DEC2026",
            "strike": "2450000.000000",
            "lotsize": "75",
            "instrumenttype": "OPTIDX",
            "exch_seg": "NFO",
            "tick_size": "5.000000",
        },
    ]
    specs = parse_scrip_master_records(records)
    assert len(specs) == 2

    idx_spec, opt_spec = specs
    assert idx_spec.instrument_type == "INDEX"
    assert idx_spec.strike_price is None
    assert idx_spec.tick_size == Decimal("0.05")

    assert opt_spec.instrument_type == "OPTIDX"
    assert opt_spec.option_type == "CE"
    assert opt_spec.expiry_date == date(2026, 12, 3)
    assert opt_spec.strike_price == Decimal("24500.000000")
    assert opt_spec.lot_size == 75
    assert opt_spec.freeze_quantity == 1800


def test_smartapi_websocket_tick_normalization_and_dedup() -> None:
    raw = {
        "exchange_type": 2,
        "token": "48215",
        "last_traded_price": 14525,  # 145.25 INR
        "volume_trade_for_the_day": 120000,
        "open_interest": 950000,
        "exchange_timestamp": 1764310000000,
        "sequence_number": 101,
        "best_5_buy_data": [{"price": 14500}],
        "best_5_sell_data": [{"price": 14550}],
    }
    tick = normalize_smartapi_tick(raw)
    assert tick.exchange == "NFO"
    assert tick.ltp == Decimal("145.25")
    assert tick.bid_price == Decimal("145.00")
    assert tick.ask_price == Decimal("145.50")

    flt = DuplicateTickFilter()
    assert flt.accept(tick) is True
    # Duplicate tick must be dropped
    assert flt.accept(tick) is False
    # Older timestamp must be dropped
    older = normalize_smartapi_tick({**raw, "exchange_timestamp": 1764309990000})
    assert flt.accept(older) is False

    # Sentinel -1 / flag=65535 index depth entries must be ignored cleanly
    idx_raw = {
        "exchange_type": 1,
        "token": "99926000",
        "last_traded_price": 2588510,
        "closed_price": 2615055,
        "exchange_timestamp": 1796110435000,
        "best_5_buy_data": [{"flag": 65535, "quantity": -1, "price": -1, "no of orders": 65535}],
        "best_5_sell_data": [],
    }
    idx_tick = normalize_smartapi_tick(idx_raw)
    assert idx_tick.ltp == Decimal("25885.10")
    assert idx_tick.prev_close == Decimal("26150.55")
    assert idx_tick.bid_price is None
    assert idx_tick.ask_price is None


def test_quote_quality_freshness_and_bid_ask_validation() -> None:
    now = datetime(2026, 11, 28, 6, 0, tzinfo=UTC)
    good = BrokerQuote(
        exchange="NFO",
        token="48215",
        trading_symbol="NIFTY03DEC2624500CE",
        ltp=Decimal("150.00"),
        bid_price=Decimal("149.50"),
        ask_price=Decimal("150.50"),
        volume=10000,
        quote_ts_utc=now - timedelta(milliseconds=800),
        provenance=DataProvenance.LIVE,
    )
    res_good = validate_quote_quality(good, max_stale_ms=5000, now_utc=now, require_depth_prices=True)
    assert res_good.is_valid is True
    assert res_good.provenance == DataProvenance.LIVE
    assert res_good.spread_points == Decimal("1.00")

    stale = good.model_copy(update={"quote_ts_utc": now - timedelta(seconds=12)})
    res_stale = validate_quote_quality(stale, max_stale_ms=5000, now_utc=now)
    assert res_stale.is_valid is False
    assert res_stale.provenance == DataProvenance.STALE

    crossed = good.model_copy(update={"bid_price": Decimal("151.00"), "ask_price": Decimal("149.00")})
    res_crossed = validate_quote_quality(crossed, max_stale_ms=5000, now_utc=now)
    assert res_crossed.is_valid is False
    assert "CROSSED_BID_ASK" in res_crossed.warnings


def test_live_mode_forbids_mock_fallback() -> None:
    reset_broker_adapter()
    live_cfg = Settings(
        environment="test",
        trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
        broker_adapter="mock",
    )
    with pytest.raises(BrokerError):
        get_broker_adapter(live_cfg)
    reset_broker_adapter()


@pytest.mark.asyncio
async def test_mock_broker_unknown_token_parses_symbol_price() -> None:
    broker = MockBrokerAdapter()
    opt_q = await broker.get_quote("NFO", "999888777", "HDFCBANK29DEC261680CE")
    fut_q = await broker.get_quote("NFO", "999888778", "NIFTY29DEC26FUT")
    eq_q = await broker.get_quote("NSE", "999888779", "HDFCBANK-EQ")
    assert eq_q.ltp == Decimal("1685.00")
    assert opt_q.ltp != Decimal("150.00")
    assert opt_q.ltp > Decimal("0")
    assert fut_q.ltp > Decimal("24500.00")


@pytest.mark.asyncio
async def test_angel_one_adapter_retries_transient_403_with_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    sleep_waits: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_waits.append(delay)

    monkeypatch.setattr("app.brokers.angel_one.client.asyncio.sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if len(calls) < 3:
            return httpx.Response(403, text="Access Denied")
        return httpx.Response(
            200,
            json={
                "status": True,
                "data": {
                    "fetched": [
                        {
                            "exchange": "NSE",
                            "symbolToken": "99926000",
                            "tradingSymbol": "NIFTY",
                            "ltp": "25890.50",
                            "tradeVolume": 0,
                        }
                    ]
                },
            },
        )

    cfg = Settings(environment="test", angel_api_key="test-key", angel_static_ip="127.0.0.1")
    adapter = AngelOneAdapter(cfg, transport=httpx.MockTransport(handler))
    adapter._jwt_token = "test-jwt"
    try:
        assert adapter._quote_limiter.rate < 1.0
        assert adapter._quote_limiter.capacity == 1.0
        quote = await adapter.get_quote("NSE", "99926000", "NIFTY")
        assert quote.ltp == Decimal("25890.50")
        assert len(calls) == 3
        assert any(w >= 1.2 for w in sleep_waits)
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_angel_one_adapter_raises_http_403_after_exhausting_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.brokers.angel_one.client.asyncio.sleep", fake_sleep)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Forbidden")

    cfg = Settings(environment="test", angel_api_key="test-key", angel_static_ip="127.0.0.1")
    adapter = AngelOneAdapter(cfg, transport=httpx.MockTransport(handler))
    adapter._jwt_token = "test-jwt"
    try:
        with pytest.raises(BrokerError) as exc_info:
            await adapter.get_quote("NSE", "99926000", "NIFTY")
        assert exc_info.value.code == "HTTP_403"
        assert "403" in exc_info.value.message
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_angel_one_adapter_honors_shared_cooldown_set_during_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    import time as time_mod

    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)
        adapter._cooldown_until = 0.0

    monkeypatch.setattr("app.brokers.angel_one.client.asyncio.sleep", fake_sleep)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"status": True, "data": {"clientcode": "TEST"}},
        )

    cfg = Settings(environment="test", angel_api_key="test-key", angel_static_ip="127.0.0.1")
    adapter = AngelOneAdapter(cfg, transport=httpx.MockTransport(handler))
    adapter._jwt_token = "test-jwt"
    adapter._cooldown_until = time_mod.monotonic() + 1.5
    try:
        profile = await adapter.get_profile()
        assert profile["clientcode"] == "TEST"
        assert any(d > 0.5 for d in slept)
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_angel_one_historical_rate_limit_caps_retries_and_daily_session_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zoneinfo import ZoneInfo

    from app.market_data.ingestion.service import _expected_latest_daily_session_date

    ist = ZoneInfo("Asia/Kolkata")
    assert _expected_latest_daily_session_date(datetime(2026, 12, 18, 10, 0, tzinfo=ist)) == date(2026, 12, 17)
    assert _expected_latest_daily_session_date(datetime(2026, 12, 18, 16, 0, tzinfo=ist)) == date(2026, 12, 18)
    assert _expected_latest_daily_session_date(datetime(2026, 12, 20, 12, 0, tzinfo=ist)) == date(2026, 12, 18)

    calls: list[str] = []

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.brokers.angel_one.client.asyncio.sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(403, text="Access denied because of exceeding access rate")

    cfg = Settings(environment="test", angel_api_key="test-key", angel_static_ip="127.0.0.1")
    adapter = AngelOneAdapter(cfg, transport=httpx.MockTransport(handler))
    adapter._jwt_token = "test-jwt"
    try:
        with pytest.raises(BrokerError) as exc_info:
            await adapter.get_historical_candles(
                "NSE",
                "99926000",
                "1D",
                datetime(2026, 12, 1, tzinfo=UTC),
                datetime(2026, 12, 18, tzinfo=UTC),
            )
        assert exc_info.value.code == "HTTP_403"
        assert len(calls) == 2
        assert adapter._hist_cooldown_until > 0.0
    finally:
        await adapter.aclose()
