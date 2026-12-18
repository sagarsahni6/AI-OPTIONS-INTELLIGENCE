from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerOrderRequest, BrokerOrderResult, BrokerQuote, DepthLevel
from app.core.time_utils import utc_now
from app.equity_delivery.backtester import DeliveryBacktester
from app.equity_delivery.ensemble import DeliveryHorizon
from app.equity_delivery.risk_manager import DeliveryRiskManager
from app.execution.smart_executor import SmartLimitChaseConfig, execute_with_smart_limit_chase
from app.models.paper import PaperAccount, PaperPosition
from app.models.user import User
from app.paper_trading.engine import PaperTradingEngine, _resolve_latest_regime
from app.risk.kill_switch import get_or_create_risk_profile


class _StaticQuoteBroker:
    def __init__(self, ltp: Decimal) -> None:
        self.ltp = ltp

    async def get_quote(self, exchange: str, token: str, trading_symbol: str) -> BrokerQuote:
        return BrokerQuote(
            exchange=exchange,
            token=token,
            trading_symbol=trading_symbol,
            ltp=self.ltp,
            bid_price=self.ltp - Decimal("0.25"),
            ask_price=self.ltp + Decimal("0.25"),
            quote_ts_utc=utc_now(),
        )


@pytest.mark.asyncio
async def test_progressive_4_stage_profit_lock_and_regime_fallback(
    db_session: AsyncSession,
) -> None:
    user = User(
        email="lock_test@example.com",
        username="lock_tester",
        password_hash="hashed",
        full_name="Tester",
        role="TRADER",
    )
    db_session.add(user)
    await db_session.flush()
    await get_or_create_risk_profile(db_session, user.id)
    acc = PaperAccount(
        user_id=user.id,
        initial_capital_inr=Decimal("1000000.00"),
        cash_balance_inr=Decimal("990000.00"),
        realized_pnl_inr=Decimal("0.00"),
    )
    db_session.add(acc)
    await db_session.flush()

    # BUY entry=100, SL=80 (1R=20), Target=150 (tgt_dist=50)
    pos = PaperPosition(
        paper_account_id=acc.id,
        exchange="NFO",
        symbol_token="999",
        trading_symbol="NIFTY25000CE",
        underlying_name="NIFTY",
        strategy_code="BULL_CALL_SPREAD",
        holding_mode="INTRADAY",
        side="BUY",
        quantity=75,
        lot_size=75,
        average_entry_price=Decimal("100.00"),
        current_price=Decimal("100.00"),
        highest_favorable_price=Decimal("100.00"),
        initial_stop_loss_price=Decimal("80.00"),
        stop_loss_price=Decimal("80.00"),
        target_price=Decimal("150.00"),
        trailing_sl_pct=Decimal("15.00"),
        status="OPEN",
    )
    db_session.add(pos)
    await db_session.commit()

    # No regime rows in DB -> never emits "PAPER_SESSION"
    reg = await _resolve_latest_regime(db_session, "NIFTY")
    assert reg == "UNKNOWN"

    # Stage 1 (+0.55R => >= 111): cuts loss from 80 to 100 - 0.45*20 = 91
    fixed_ts = datetime(2026, 12, 16, 5, 0, tzinfo=UTC)
    await PaperTradingEngine(_StaticQuoteBroker(Decimal("112.00"))).monitor_open_positions(  # type: ignore[arg-type]
        db_session, user_id=user.id, now_override_utc=fixed_ts
    )
    await db_session.refresh(pos)
    assert pos.stop_loss_price == Decimal("91.00")
    assert pos.breakeven_triggered is False

    # Stage 2 (+0.90R => >= 118): locks breakeven + charges pad (100.25)
    await PaperTradingEngine(_StaticQuoteBroker(Decimal("118.50"))).monitor_open_positions(  # type: ignore[arg-type]
        db_session, user_id=user.id, now_override_utc=fixed_ts
    )
    await db_session.refresh(pos)
    assert pos.breakeven_triggered is True
    assert pos.stop_loss_price >= Decimal("100.25")

    # Stage 3 (>= 60% target => 100 + 30 = 130): locks >= 100 + 0.35*50 = 117.50
    await PaperTradingEngine(_StaticQuoteBroker(Decimal("131.00"))).monitor_open_positions(  # type: ignore[arg-type]
        db_session, user_id=user.id, now_override_utc=fixed_ts
    )
    await db_session.refresh(pos)
    assert pos.stop_loss_price >= Decimal("117.50")

    # Stage 4 (>= 85% target => 100 + 42.5 = 142.5): locks >= 100 + 0.65*50 = 132.50
    await PaperTradingEngine(_StaticQuoteBroker(Decimal("143.00"))).monitor_open_positions(  # type: ignore[arg-type]
        db_session, user_id=user.id, now_override_utc=fixed_ts
    )
    await db_session.refresh(pos)
    assert pos.stop_loss_price >= Decimal("132.50")


def test_delivery_bearish_sizing_and_net_cnc_charges() -> None:
    rm = DeliveryRiskManager(total_delivery_capital=500_000.0)
    bull_plan = rm.build_risk_plan(
        entry_price=1000.0,
        atr14=20.0,
        horizon=DeliveryHorizon.SWING,
        nifty_regime_label="BULLISH_TREND",
    )
    bear_plan = rm.build_risk_plan(
        entry_price=1000.0,
        atr14=20.0,
        horizon=DeliveryHorizon.SWING,
        nifty_regime_label="BEARISH_TREND",
    )
    assert bear_plan.suggested_qty < bull_plan.suggested_qty

    flat_ret = DeliveryBacktester._blended_return_pct(entry_px=1000.0, exit_px=1000.0, t1_px=1050.0, t1_booked=False)
    assert -0.45 < flat_ret < -0.15


@pytest.mark.asyncio
async def test_smart_limit_chase_uses_depth_imbalance() -> None:
    captured_prices: list[Decimal] = []

    class _MockOrderBroker:
        async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
            captured_prices.append(order.price)
            return BrokerOrderResult(
                accepted=True,
                broker_order_id="ORD-1",
                status="FILLED",
                average_price=order.price,
            )

    req = BrokerOrderRequest(
        exchange="NFO",
        trading_symbol="NIFTY25000CE",
        symbol_token="123",
        side="BUY",
        order_type="LIMIT",
        quantity=75,
        price=Decimal("100.00"),
        order_tag="TEST",
        idempotency_key=f"k-{uuid.uuid4()}",
    )
    heavy_bid_quote = BrokerQuote(
        exchange="NFO",
        token="123",
        trading_symbol="NIFTY25000CE",
        ltp=Decimal("100.00"),
        bid_price=Decimal("100.00"),
        ask_price=Decimal("102.00"),
        bids=[DepthLevel(price=Decimal("100.00"), quantity=5000)],
        asks=[DepthLevel(price=Decimal("102.00"), quantity=1000)],
        quote_ts_utc=datetime.now(UTC),
    )
    _, meta = await execute_with_smart_limit_chase(
        _MockOrderBroker(),  # type: ignore[arg-type]
        req,
        quote=heavy_bid_quote,
        config=SmartLimitChaseConfig(max_attempts=1),
    )
    assert meta["depth_imbalance"] > 0.35
    # Heavy bid imbalance pushes BUY initial anchor above midpoint 101.00 toward ask 102.00 (101.40)
    assert captured_prices[0] > Decimal("101.00")
