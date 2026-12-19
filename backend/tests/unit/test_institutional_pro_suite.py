from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
from sqlalchemy import select

from app.ai.learning import compute_learning_scoreboard
from app.analytics.service import AnalyticsService
from app.backtesting.data_loader import generate_synthetic_historical_dataset, load_dataset_from_recorded_history
from app.backtesting.simulator import BacktestConfig, EventDrivenBacktester
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerOrderRequest, BrokerOrderResult, BrokerOrderStatusItem, BrokerQuote
from app.core.config import DataProvenance, UserRole, apply_runtime_overrides, clear_runtime_overrides
from app.core.security import hash_password
from app.core.time_utils import IST
from app.execution.smart_executor import SmartLimitChaseConfig, execute_with_smart_limit_chase
from app.intel.market_pulse import get_market_pulse
from app.intel.service import sync_nse_expiry_calendar
from app.market_data.ingestion.service import MarketDataService
from app.market_data.recorder import get_recorded_history_stats, record_market_history_snapshot
from app.models.market import MarketCandle
from app.models.paper import PaperPosition
from app.models.risk import RiskProfile
from app.models.system import NotificationEvent
from app.models.trading import TradeJournal
from app.models.user import User
from app.notifications.telegram import TelegramNotificationChannel, sign_telegram_action, verify_telegram_action
from app.paper_trading.engine import PaperTradingEngine
from app.risk.portfolio_guard import evaluate_portfolio_entry_guard
from app.risk.sizing import calculate_kelly_and_vix_adjusted_lots
from app.strategies.base import StrategyLegBlueprint
from app.strategies.registry import STRATEGY_BY_CODE, STRATEGY_CATALOG
from app.strategies.scoring import QuantEdgeContext, score_strategy_candidate


async def _create_user(db_session, uname: str = "pro_trader") -> User:
    u = User(
        email=f"{uname}@aioptions.in",
        username=uname,
        full_name="Pro Trader",
        password_hash=hash_password("StrongPass#2026"),
        role=UserRole.ADMIN.value,
        is_active=True,
    )
    db_session.add(u)
    await db_session.flush()
    db_session.add(
        RiskProfile(
            user_id=u.id,
            capital_inr=Decimal("600000.00"),
            risk_per_trade_pct=Decimal("1.00"),
            max_risk_per_trade_pct=Decimal("1.50"),
            scalping_risk_pct=Decimal("1.00"),
            intraday_risk_pct=Decimal("1.00"),
            swing_risk_pct=Decimal("1.00"),
            daily_loss_limit_pct=Decimal("6.00"),
            weekly_loss_limit_pct=Decimal("10.00"),
            max_simultaneous_positions=4,
            max_open_exposure_pct=Decimal("80.00"),
        )
    )
    await db_session.commit()
    return u


async def test_partial_scale_out_and_wing_rolling_paper_positions(db_session) -> None:
    user = await _create_user(db_session, "scale_roll_user")
    broker = MockBrokerAdapter()
    mkt = MarketDataService(broker)
    await mkt.sync_instruments(db_session)
    eng = PaperTradingEngine(broker)
    _scale_acc = await eng.get_or_create_account(db_session, user.id)
    _scale_acc.cash_balance_inr = Decimal("5000000.00")
    _scale_profile = await db_session.scalar(select(RiskProfile).where(RiskProfile.user_id == user.id))
    _scale_profile.capital_inr = Decimal("5000000.00")
    await db_session.commit()

    oc = await AnalyticsService(broker).get_enriched_option_chain(db_session, "NIFTY")
    strikes = oc["strikes"]
    atm_row = next(r for r in strikes if r.get("is_atm"))
    ce_sym = atm_row["CE"]["trading_symbol"]
    ce_ltp = Decimal(atm_row["CE"]["ask_price"] or atm_row["CE"]["ltp"])

    # Open 2-lot single position and scale out 50% (1 lot)
    res = await eng.submit_order(
        db_session,
        user_id=user.id,
        trading_symbol=ce_sym,
        side="BUY",
        order_type="MARKET",
        lots=2,
        stop_loss_price=(ce_ltp * Decimal("0.80")).quantize(Decimal("0.05")),
        target_price=(ce_ltp * Decimal("1.40")).quantize(Decimal("0.05")),
        strategy_code="VWAP_CPR_PULLBACK",
    )
    assert res["filled_quantity"] == 130

    pos = await db_session.scalar(select(PaperPosition).where(PaperPosition.trading_symbol == ce_sym))
    assert pos is not None
    scaled = await eng.partial_exit_position(db_session, user_id=user.id, position_id=pos.id)
    assert scaled["exited_quantity"] == 65
    assert scaled["remaining_quantity"] == 65
    assert scaled["partial_exit_taken"] is True
    await db_session.refresh(pos)
    assert pos.partial_exit_taken is True
    assert pos.breakeven_triggered is True
    assert pos.stop_loss_price == pos.average_entry_price

    # Open 4-leg Iron Condor basket & verify untested wing roll
    atm_idx = strikes.index(atm_row)
    condor_legs = [
        {"trading_symbol": strikes[atm_idx - 2]["PE"]["trading_symbol"], "side": "SELL"},
        {"trading_symbol": strikes[atm_idx - 4]["PE"]["trading_symbol"], "side": "BUY"},
        {"trading_symbol": strikes[atm_idx + 2]["CE"]["trading_symbol"], "side": "SELL"},
        {"trading_symbol": strikes[atm_idx + 4]["CE"]["trading_symbol"], "side": "BUY"},
    ]
    b_res = await eng.submit_basket(
        db_session,
        user_id=user.id,
        legs=condor_legs,
        lots=1,
        strategy_code="IRON_CONDOR",
    )
    b_id = uuid.UUID(b_res["basket_id"])
    roll_res = await eng.roll_untested_wing(db_session, user_id=user.id, basket_id=b_id, shift_steps=1)
    assert roll_res["adjustment_count"] == 1
    assert roll_res["rolled_side"] in {"CE", "PE"}
    open_legs = (
        await db_session.scalars(
            select(PaperPosition).where(PaperPosition.basket_id == b_id, PaperPosition.status == "OPEN")
        )
    ).all()
    assert len(open_legs) == 4


async def test_option_history_recorder_and_recorded_backtest_loader(db_session) -> None:
    # E6: mock chains are PAPER-provenance and are skipped by default; this
    # test explicitly opts in to recording paper chains.
    from app.core.config import apply_runtime_overrides, clear_runtime_overrides

    apply_runtime_overrides(record_paper_chains=True)
    try:
        await _recorded_backtest_loader_body(db_session)
    finally:
        clear_runtime_overrides()


async def _recorded_backtest_loader_body(db_session) -> None:
    broker = MockBrokerAdapter()
    mkt = MarketDataService(broker)
    await mkt.sync_instruments(db_session)
    inst = await mkt.get_instrument(db_session, "NIFTY")

    base_ts = datetime(2026, 12, 1, 9, 15, tzinfo=IST).astimezone(UTC)
    # Record 26 distinct 5m snapshots so recorded replay >= 25 bars works cleanly
    for idx in range(26):
        ts_bar = base_ts + timedelta(minutes=5 * idx)
        if idx < 2:
            out = await record_market_history_snapshot(
                db_session,
                broker,
                underlyings=("NIFTY",),
                strike_radius=2,
                now_override_utc=ts_bar,
            )
            assert out["contracts_saved"] > 0
        else:
            db_session.add(
                MarketCandle(
                    candle_ts=ts_bar,
                    instrument_id=inst.id,
                    timeframe="5m",
                    open_price=Decimal("24500"),
                    high_price=Decimal("24520"),
                    low_price=Decimal("24490"),
                    close_price=Decimal("24510"),
                    volume=12000,
                    provenance="LIVE",
                )
            )
    await db_session.commit()

    stats = await get_recorded_history_stats(db_session)
    assert stats["total_option_bars"] > 0

    ds = await load_dataset_from_recorded_history(
        db_session,
        underlying_name="NIFTY",
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 1),
        include_paper=True,
    )
    assert ds is not None
    assert ds.data_source == "RECORDED_OPTION_HISTORY"
    assert len(ds.underlying_bars) >= 26


def test_portfolio_correlation_guard_and_vix_kelly_sizing() -> None:
    open_nifty_long = [
        SimpleNamespace(
            id="1",
            basket_id=None,
            underlying_name="NIFTY",
            side="BUY",
            trading_symbol="NIFTY04DEC2625000CE",
        )
    ]
    blocked = evaluate_portfolio_entry_guard(
        open_positions=open_nifty_long,
        candidate_underlying="BANKNIFTY",
        candidate_direction="BULLISH",
        correlation_matrix={},
        max_correlated_positions=1,
    )
    assert blocked["allowed"] is False
    assert blocked["code"] == "SKIPPED_CORRELATION_CAP"

    allowed_neutral = evaluate_portfolio_entry_guard(
        open_positions=open_nifty_long,
        candidate_underlying="BANKNIFTY",
        candidate_direction="NEUTRAL",
        correlation_matrix={},
        max_correlated_positions=1,
    )
    assert allowed_neutral["allowed"] is True

    # VIX spike cuts base 4 lots in half (never exceeds base lots)
    vix_cut = calculate_kelly_and_vix_adjusted_lots(
        base_lots=4,
        win_rate_pct=62.0,
        reward_to_risk=1.8,
        sample_count=15,
        vix_level=17.0,
        vix_change_pct=6.2,
        capital_inr=Decimal("300000"),
        per_lot_loss_inr=Decimal("3000"),
    )
    assert vix_cut["vix_multiplier"] == 0.5
    assert 1 <= vix_cut["adjusted_lots"] <= 2


async def test_market_pulse_calendar_and_v3_scoring(db_session) -> None:
    broker = MockBrokerAdapter()
    pulse = await get_market_pulse(db_session, broker, use_cache=False)
    assert "constituent_breadth_score" in pulse
    assert pulse["evaluated_count"] > 0

    cal = await sync_nse_expiry_calendar(db_session)
    assert cal["checked_targets"] >= 1

    leg = StrategyLegBlueprint(
        token="5001",
        trading_symbol="NIFTY04DEC2625000CE",
        option_type="CE",
        side="BUY",
        strike_price=Decimal("25000"),
        expiry_date=date(2026, 12, 4),
        lot_size=75,
        lots=1,
        entry_price=Decimal("120.00"),
        bid_price=Decimal("119.75"),
        ask_price=Decimal("120.25"),
        liquidity_score=Decimal("85.00"),
    )
    v3_veto = score_strategy_candidate(
        spec=STRATEGY_BY_CODE["EXPIRY_ZERO_DTE_DECAY"],
        market_regime="SIDEWAYS_RANGE",
        legs=[leg],
        reward_to_risk=Decimal("0.60"),
        atm_iv_pct=Decimal("15.0"),
        hv_20_pct=Decimal("12.0"),
        direction="NEUTRAL",
        quant_context=QuantEdgeContext(
            expiry_dte_days=3,
            vix_level=Decimal("19.5"),
            vix_change_pct=Decimal("6.0"),
        ),
    )
    assert v3_veto.status == "WAIT"
    assert "REQUIRES_ZERO_DTE_EXPIRY" in v3_veto.breakdown["veto_reasons"]
    assert "VIX_SPIKE_CREDIT_HAZARD" in v3_veto.breakdown["veto_reasons"]
    assert v3_veto.breakdown["formula_version"] == "v4.0.0"


async def test_closed_loop_learning_smart_chaser_and_telegram(db_session) -> None:
    user = await _create_user(db_session, "learning_user")
    now = datetime.now(UTC)
    for idx in range(9):
        db_session.add(
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol=f"NIFTY25000CE_{idx}",
                strategy_code="VWAP_CPR_PULLBACK",
                market_regime="BULLISH_TREND",
                outcome_status="WIN",
                net_pnl_inr=Decimal("1250.00"),
                charges_inr=Decimal("55.00"),
                entry_ts=now - timedelta(minutes=30),
                exit_ts=now,
            )
        )
    await db_session.commit()

    sb = await compute_learning_scoreboard(db_session, lookback_days=30)
    assert sb["adaptive_ready"] is True
    assert sb["calibration_by_strategy"]["VWAP_CPR_PULLBACK"] > 0

    class _MockChaseBroker(MockBrokerAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.submitted_prices: list[Decimal] = []

        async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
            self.submitted_prices.append(order.price)
            return BrokerOrderResult(accepted=True, broker_order_id="ORD-CHASE-1", status="OPEN")

        async def get_order_status(self, broker_order_id: str) -> BrokerOrderStatusItem | None:
            return BrokerOrderStatusItem(
                broker_order_id=broker_order_id,
                trading_symbol="NIFTY04DEC2625000CE",
                symbol_token="5001",
                side="BUY",
                order_type="LIMIT",
                quantity=75,
                filled_quantity=0,
                status="OPEN",
                updated_at_utc=datetime.now(UTC),
            )

        async def modify_order(self, broker_order_id: str, order: BrokerOrderRequest) -> BrokerOrderResult:
            self.submitted_prices.append(order.price)
            return BrokerOrderResult(accepted=True, broker_order_id=broker_order_id, status="COMPLETE")

    cb_broker = _MockChaseBroker()
    q = BrokerQuote(
        exchange="NFO",
        token="5001",
        trading_symbol="NIFTY04DEC2625000CE",
        ltp=Decimal("100.00"),
        bid_price=Decimal("98.00"),
        ask_price=Decimal("102.00"),
        quote_ts_utc=datetime.now(UTC),
        provenance=DataProvenance.PAPER,
    )
    res, chase_meta = await execute_with_smart_limit_chase(
        cb_broker,
        BrokerOrderRequest(
            exchange="NFO",
            trading_symbol="NIFTY04DEC2625000CE",
            symbol_token="5001",
            side="BUY",
            order_type="LIMIT",
            quantity=75,
            price=Decimal("102.00"),
            order_tag="TEST",
            idempotency_key="chase-test-1",
        ),
        quote=q,
        config=SmartLimitChaseConfig(enabled=True, max_attempts=3, interval_ms=10),
    )
    assert res.status == "COMPLETE"
    assert chase_meta["smart_chase_used"] is True
    assert cb_broker.submitted_prices[0] == Decimal("100.00")  # started at mid (98+102)/2

    # Telegram HMAC signature & channel formatting test
    signed = sign_telegram_action("EXIT_PAPER:pos-123", "secret-key")
    assert verify_telegram_action(signed, "secret-key") == "EXIT_PAPER:pos-123"
    assert verify_telegram_action(signed + "x", "secret-key") is None

    sent_payloads: list[dict] = []

    def _tg_handler(req: httpx.Request) -> httpx.Response:
        sent_payloads.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    ch = TelegramNotificationChannel(transport=httpx.MockTransport(_tg_handler))

    apply_runtime_overrides(telegram_enabled=True, telegram_bot_token="123:tok", telegram_chat_id="-999")
    try:
        ev = NotificationEvent(
            user_id=user.id,
            event_type="ORDER_ACCEPTED",
            severity="INFO",
            title="Auto Trade Executed",
            message="Bought 1L NIFTY",
            dedup_key="tg-1",
            payload={"paper_position_id": str(uuid.uuid4())},
            sent_at=datetime.now(UTC),
        )
        await ch.send(ev)
        assert len(sent_payloads) == 1
        assert "reply_markup" in sent_payloads[0]
        assert sent_payloads[0]["parse_mode"] == "HTML"

        strat_ev = NotificationEvent(
            user_id=user.id,
            event_type="NEW_OPPORTUNITY",
            severity="INFO",
            title="Strategy Setup: NIFTY (Iron Butterfly)",
            message="NEUTRAL · RANGE BOUND",
            dedup_key="strat-opp-NIFTY-IRON_BUTTERFLY-1",
            payload={
                "source": "strategy_engine",
                "instrument": "NIFTY",
                "strategy_code": "IRON_BUTTERFLY",
                "strategy_name": "Iron Butterfly",
                "direction": "NEUTRAL",
                "market_regime": "RANGE_BOUND",
                "holding_mode": "INTRADAY",
                "spot_price": "24510.25",
                "score": 96.5,
                "suggested_lots": 1,
                "proposed_entry_price": "110.55",
                "stop_loss_price": "60.80",
                "target_price": "176.88",
                "reward_to_risk": "2.60",
                "max_loss_per_lot_inr": "3731.25",
                "capital_feasible": True,
                "legs": [
                    {
                        "side": "SELL",
                        "trading_symbol": "NIFTY10DEC2624500CE",
                        "option_type": "CE",
                        "strike_price": "24500",
                        "expiry_date": "2026-12-10",
                        "entry_price": "124.50",
                    }
                ],
            },
            sent_at=datetime.now(UTC),
        )
        await ch.send(strat_ev)
        assert len(sent_payloads) == 2
        strat_text = sent_payloads[1]["text"]
        assert "NIFTY — Iron Butterfly" in strat_text
        assert "Range Bound" in strat_text
        assert "NIFTY10DEC2624500CE" in strat_text
        assert "Within Risk Cap" in strat_text
    finally:
        clear_runtime_overrides()


def test_24_strategies_catalog_and_backtester_parity() -> None:
    assert len(STRATEGY_CATALOG) >= 24
    for code in ("EXPIRY_ZERO_DTE_DECAY", "CALENDAR_IV_TERM_SPREAD", "PAIR_RELATIVE_STRENGTH_SPREAD"):
        assert code in STRATEGY_BY_CODE

    ds = generate_synthetic_historical_dataset(
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 13),
    )
    bt = EventDrivenBacktester()
    for code in ("EXPIRY_ZERO_DTE_DECAY", "CALENDAR_IV_TERM_SPREAD", "PAIR_RELATIVE_STRENGTH_SPREAD"):
        trades, metrics, _ = bt.simulate(
            ds,
            BacktestConfig(
                strategy_code=code,
                underlying_name="NIFTY",
                start_date=date(2026, 11, 2),
                end_date=date(2026, 11, 13),
                enable_quant_filters=True,
            ),
        )
        assert isinstance(trades, list)
        assert "net_pnl_inr" in metrics
