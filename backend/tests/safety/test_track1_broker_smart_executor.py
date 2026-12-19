"""Track-1 audit fixes: broker status normalization (CRIT-01), uncertain
classification (H-02), SL-M protective exemption (H-13), modify-reject
integrity (H-01/H-14), chase terminal surfacing (M-01), L-02 edges."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.brokers.angel_one.client import AngelOneAdapter
from app.brokers.base import (
    BrokerOrderRequest,
    BrokerOrderResult,
    BrokerOrderStatusItem,
    BrokerQuote,
    normalize_broker_order_status,
)
from app.core.exceptions import BrokerError
from app.execution.smart_executor import (
    MarketableLimitExitConfig,
    SmartLimitChaseConfig,
    execute_marketable_limit_exit,
    execute_with_smart_limit_chase,
)


def _order(**kw) -> BrokerOrderRequest:
    base = dict(
        exchange="NFO",
        trading_symbol="NIFTY26JAN24500CE",
        symbol_token="12345",
        side="BUY",
        order_type="LIMIT",
        product_type="INTRADAY",
        variety="NORMAL",
        duration="DAY",
        quantity=65,
        price=Decimal("100.00"),
        trigger_price=Decimal("0.00"),
        order_tag="TEST",
        idempotency_key="test-1",
    )
    base.update(kw)
    return BrokerOrderRequest(**base)


def _quote(bid="99.00", ask="101.00", ltp="100.00") -> BrokerQuote:
    return BrokerQuote(
        exchange="NFO",
        token="12345",
        trading_symbol="NIFTY26JAN24500CE",
        ltp=Decimal(ltp),
        bid_price=Decimal(bid),
        ask_price=Decimal(ask),
        quote_ts_utc=datetime.now(UTC),
    )


# --- CRIT-01: raw Angel status strings normalize canonically ---


@pytest.mark.parametrize(
    "raw,filled,qty,expected",
    [
        ("trigger pending", 0, 65, "TRIGGER_PENDING"),
        ("pending", 0, 65, "OPEN"),
        ("modified", 0, 65, "OPEN"),
        ("modified", 30, 65, "PARTIAL"),
        ("open", 65, 65, "COMPLETE"),
        ("cancel pending", 0, 65, "CANCEL_REQUESTED"),
        ("complete", 65, 65, "COMPLETE"),
        ("rejected", 0, 65, "REJECTED"),
        ("cancelled", 0, 65, "CANCELLED"),
        ("PUT ORDER REQ RECEIVED", 0, 65, "OPEN"),
        ("AMO REQ RECEIVED", 0, 65, "OPEN"),
    ],
)
def test_raw_angel_statuses_normalize(raw, filled, qty, expected):
    assert normalize_broker_order_status(raw, filled_quantity=filled, quantity=qty) == expected


@pytest.mark.asyncio
async def test_angel_order_book_normalizes_raw_statuses():
    adapter = AngelOneAdapter.__new__(AngelOneAdapter)

    async def fake_request(*args, **kwargs):
        return {
            "data": [
                {
                    "orderid": "A1",
                    "tradingsymbol": "NIFTY26JAN24500CE",
                    "symboltoken": "12345",
                    "transactiontype": "SELL",
                    "ordertype": "STOPLOSS_LIMIT",
                    "quantity": "65",
                    "filledshares": "0",
                    "averageprice": "0",
                    "orderstatus": "trigger pending",
                    "ordertag": "SL",
                },
                {
                    "orderid": "A2",
                    "tradingsymbol": "NIFTY26JAN24500CE",
                    "symboltoken": "12345",
                    "transactiontype": "BUY",
                    "ordertype": "LIMIT",
                    "quantity": "65",
                    "filledshares": "65",
                    "averageprice": "100.5",
                    "orderstatus": "complete",
                    "ordertag": "E",
                },
            ]
        }

    adapter._request = fake_request  # type: ignore[method-assign]
    adapter._read_limiter = object()  # type: ignore[attr-defined]
    items = await adapter.get_order_book()
    assert [i.status for i in items] == ["TRIGGER_PENDING", "COMPLETE"]


# --- H-02: uncertain classification by failure phase ---


@pytest.mark.parametrize(
    "code,msg,uncertain",
    [
        ("HTTP_503", "SmartAPI HTTP 503", True),
        ("HTTP_502", "SmartAPI HTTP 502", True),
        ("HTTP_429", "SmartAPI HTTP 429", True),
        ("HTTP_403", "SmartAPI HTTP 403", True),
        ("INVALID_BROKER_RESPONSE", "Unexpected SmartAPI non-JSON response (HTTP 200)", True),
        ("BROKER_ERROR", "SmartAPI transport failure: ConnectError", True),
        ("BROKER_ERROR", "SmartAPI request exhausted retries: x", True),
        ("AB1019", "SmartAPI AB1019: Order rejected", False),
        ("AG8001", "SmartAPI AG8001: Invalid Token", False),
        ("BROKER_CREDS_MISSING", "credentials incomplete", False),
    ],
)
def test_angel_uncertain_classification(code, msg, uncertain):
    assert AngelOneAdapter._is_uncertain_error(BrokerError(msg, code=code)) is uncertain


@pytest.mark.asyncio
async def test_angel_place_order_503_is_uncertain_not_rejected():
    adapter = AngelOneAdapter.__new__(AngelOneAdapter)

    async def fake_request(*args, **kwargs):
        raise BrokerError("SmartAPI HTTP 503", code="HTTP_503")

    adapter._request = fake_request  # type: ignore[method-assign]
    adapter._get_order_limiter = lambda exch: object()  # type: ignore[method-assign]
    res = await adapter.place_order(_order())
    assert res.accepted is False
    assert res.uncertain is True
    assert res.status == "UNCERTAIN"


@pytest.mark.asyncio
async def test_angel_place_order_missing_orderid_is_uncertain():
    adapter = AngelOneAdapter.__new__(AngelOneAdapter)

    async def fake_request(*args, **kwargs):
        return {"status": True, "message": "SUCCESS", "data": {}}

    adapter._request = fake_request  # type: ignore[method-assign]
    adapter._get_order_limiter = lambda exch: object()  # type: ignore[method-assign]
    res = await adapter.place_order(_order())
    assert res.uncertain is True
    assert res.broker_order_id is None


@pytest.mark.asyncio
async def test_angel_modify_transport_failure_returns_uncertain_with_id():
    adapter = AngelOneAdapter.__new__(AngelOneAdapter)

    async def fake_request(*args, **kwargs):
        raise BrokerError("SmartAPI transport failure: ReadTimeout")

    adapter._request = fake_request  # type: ignore[method-assign]
    adapter._get_order_limiter = lambda exch: object()  # type: ignore[method-assign]
    res = await adapter.modify_order("OID9", _order())
    assert res.uncertain is True
    assert res.broker_order_id == "OID9"


# --- H-13: protective SL-M placeable, entry SL-M still blocked ---


def test_protective_slm_allowed_entry_slm_blocked():
    sl = _order(order_type="STOPLOSS_MARKET", variety="STOPLOSS", price=Decimal("0"), trigger_price=Decimal("80.00"))
    assert AngelOneAdapter._validate_algo_order(sl) is None
    entry_slm = _order(
        order_type="STOPLOSS_MARKET", variety="NORMAL", price=Decimal("0"), trigger_price=Decimal("80.00")
    )
    assert AngelOneAdapter._validate_algo_order(entry_slm) is not None
    mkt = _order(order_type="MARKET", price=Decimal("0"))
    assert AngelOneAdapter._validate_algo_order(mkt) is not None


# --- H-01/H-14/M-01/L-02: smart executor integrity ---


class FakeBroker:
    def __init__(self, *, modify_result=None, status_after="OPEN", poll_raises=False, modify_raises=False):
        self.modify_result = modify_result
        self.status_after = status_after
        self.poll_raises = poll_raises
        self.modify_raises = modify_raises
        self.modify_calls = 0
        self._polls = 0

    async def place_order(self, order):
        return BrokerOrderResult(accepted=True, broker_order_id="OID1", status="SUBMITTED")

    async def get_order_status(self, broker_order_id):
        self._polls += 1
        if self.poll_raises and self._polls >= 1:
            raise BrokerError("SmartAPI HTTP 503", code="HTTP_503")
        return BrokerOrderStatusItem(
            broker_order_id=broker_order_id,
            trading_symbol="NIFTY26JAN24500CE",
            symbol_token="12345",
            side="BUY",
            order_type="LIMIT",
            quantity=65,
            filled_quantity=65 if self.status_after == "COMPLETE" else 0,
            average_price=Decimal("100.00"),
            status=self.status_after,
            updated_at_utc=datetime.now(UTC),
        )

    async def modify_order(self, broker_order_id, order):
        self.modify_calls += 1
        if self.modify_raises:
            raise BrokerError("SmartAPI transport failure: ReadTimeout")
        return self.modify_result


@pytest.mark.asyncio
async def test_chase_modify_reject_keeps_original_order_live():
    broker = FakeBroker(
        modify_result=BrokerOrderResult(
            accepted=False, broker_order_id="OID1", status="REJECTED", message="modify rejected"
        ),
        status_after="OPEN",
    )
    res, audit = await execute_with_smart_limit_chase(
        broker, _order(), quote=_quote(), config=SmartLimitChaseConfig(max_attempts=3, interval_ms=0)
    )
    assert res.accepted is True
    assert res.status == "OPEN"
    assert res.broker_order_id == "OID1"
    assert any(s["action"] == "MODIFY_REJECTED_ORDER_LIVE" for s in audit["steps"])


@pytest.mark.asyncio
async def test_chase_poll_terminal_rejection_is_surfaced():
    broker = FakeBroker(status_after="REJECTED")
    res, _ = await execute_with_smart_limit_chase(
        broker, _order(), quote=_quote(), config=SmartLimitChaseConfig(max_attempts=3, interval_ms=0)
    )
    assert res.accepted is False
    assert res.status == "REJECTED"
    assert broker.modify_calls == 0


@pytest.mark.asyncio
async def test_chase_max_attempts_one_never_modifies():
    broker = FakeBroker(status_after="OPEN")
    res, audit = await execute_with_smart_limit_chase(
        broker, _order(), quote=_quote(), config=SmartLimitChaseConfig(max_attempts=1, interval_ms=0)
    )
    assert broker.modify_calls == 0
    assert res.status == "SUBMITTED"


@pytest.mark.asyncio
async def test_chase_poll_error_preserves_broker_order_id():
    broker = FakeBroker(poll_raises=True)
    res, _ = await execute_with_smart_limit_chase(
        broker, _order(), quote=_quote(), config=SmartLimitChaseConfig(max_attempts=3, interval_ms=0)
    )
    assert res.uncertain is True
    assert res.broker_order_id == "OID1"


@pytest.mark.asyncio
async def test_chase_modify_exception_preserves_broker_order_id():
    broker = FakeBroker(modify_raises=True)
    res, _ = await execute_with_smart_limit_chase(
        broker, _order(), quote=_quote(), config=SmartLimitChaseConfig(max_attempts=3, interval_ms=0)
    )
    assert res.uncertain is True
    assert res.broker_order_id == "OID1"


@pytest.mark.asyncio
async def test_exit_modify_reject_keeps_exit_order_live():
    broker = FakeBroker(
        modify_result=BrokerOrderResult(accepted=False, broker_order_id="OID1", status="REJECTED", message="no"),
        status_after="OPEN",
    )
    res, audit = await execute_marketable_limit_exit(
        broker,
        _order(side="SELL"),
        quote=_quote(),
        config=MarketableLimitExitConfig(max_steps=3, step_interval_seconds=0.0),
    )
    assert res.accepted is True
    assert res.status == "OPEN"
    assert res.broker_order_id == "OID1"


@pytest.mark.asyncio
async def test_exit_zero_quote_not_submitted():
    broker = FakeBroker()
    res, audit = await execute_marketable_limit_exit(
        broker,
        _order(side="BUY"),
        quote=_quote(bid="0", ask="0", ltp="0"),
        config=MarketableLimitExitConfig(max_steps=3, step_interval_seconds=0.0),
    )
    assert res.accepted is False
    assert res.uncertain is True
    assert audit["steps_executed"] == 0
