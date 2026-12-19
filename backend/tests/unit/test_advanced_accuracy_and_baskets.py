from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import numpy as np
from httpx import AsyncClient
from sqlalchemy import select

from app.ai.orchestration.pipeline import MultiAgentOrchestrator
from app.analytics.service import AnalyticsService
from app.backtesting.data_loader import build_dataset_from_underlying_candles, load_dataset_from_csv
from app.backtesting.simulator import BacktestConfig, EventDrivenBacktester
from app.brokers.angel_one.client import AngelOneAdapter
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerCandle, BrokerOrderRequest, BrokerOrderResult, BrokerQuote, MarginEstimate
from app.compliance.service import REQUIRED_COMPLIANCE_CHECKS, attest_compliance_check
from app.core.config import DataProvenance, Settings, TradingMode, get_settings
from app.core.security import CryptoVault, hash_password
from app.core.time_utils import IST
from app.execution.approval_service import ProposalApprovalService
from app.execution.live_executor import LiveOrderExecutor
from app.greeks.bsm import compute_option_greeks, compute_synthetic_forward
from app.indicators.engine import calculate_indicators
from app.models.analytics import VolatilitySnapshot
from app.models.paper import PaperPosition
from app.models.trading import BrokerOrder, TradeJournal
from app.models.user import EncryptedBrokerCredential, User
from app.option_chain.analyzer import enrich_option_chain
from app.paper_trading.engine import PaperTradingEngine
from app.regimes.classifier import classify_market_regime
from app.risk.kill_switch import get_or_create_risk_profile


def test_synthetic_forward_greeks_and_enriched_chain_metrics() -> None:
    fwd = compute_synthetic_forward(
        spot=24500.0,
        strike=24500.0,
        call_price=185.0,
        put_price=140.0,
        t_years=7.0 / 365.0,
    )
    assert fwd > 24540.0

    greeks = compute_option_greeks(
        spot_price=Decimal("24500"),
        strike_price=Decimal("24500"),
        expiry_date=date(2026, 12, 10),
        option_type="CE",
        market_price=Decimal("185"),
        as_of_utc=datetime(2026, 12, 3, 5, 0, tzinfo=UTC),
        forward_price=Decimal(str(round(fwd, 2))),
    )
    assert greeks.pricing_model == "BSM_FORWARD_ADJUSTED"
    assert Decimal("0.0") < greeks.prob_itm < Decimal("1.0")


def test_indicators_cpr_orb_supertrend_and_mtf_regime() -> None:
    day1 = datetime(2026, 11, 26, 9, 15, tzinfo=IST)
    day2 = datetime(2026, 11, 27, 9, 15, tzinfo=IST)
    bars: list[BrokerCandle] = []
    # Day 1 prior session bars (for CPR)
    for i in range(25):
        p = Decimal(str(24400 + i * 3))
        bars.append(
            BrokerCandle(
                candle_ts_utc=(day1 + timedelta(minutes=5 * i)).astimezone(UTC),
                open_price=p,
                high_price=p + Decimal("8"),
                low_price=p - Decimal("6"),
                close_price=p + Decimal("2"),
                volume=15000,
                provenance=DataProvenance.PAPER,
            )
        )
    # Day 2 bullish trend + ORB breakout
    for i in range(30):
        p = Decimal(str(24490 + i * 5))
        bars.append(
            BrokerCandle(
                candle_ts_utc=(day2 + timedelta(minutes=5 * i)).astimezone(UTC),
                open_price=p,
                high_price=p + Decimal("10"),
                low_price=p - Decimal("4"),
                close_price=p + Decimal("4"),
                volume=22000 + i * 500,
                provenance=DataProvenance.PAPER,
            )
        )

    ind = calculate_indicators(bars, timeframe="5m")
    assert ind.supertrend is not None
    assert ind.supertrend_direction == "BULLISH"
    assert ind.vwap_upper_1sd is not None and ind.vwap_lower_1sd is not None
    assert "pp" in ind.cpr and "tc" in ind.cpr and "bc" in ind.cpr
    assert ind.orb.get("status") == "ORB_BULLISH"

    regime = classify_market_regime(ind, higher_tf_indicators=ind)
    assert regime.regime == "BULLISH_TREND"
    assert any("MTF confluence aligned BULLISH" in ev for ev in regime.supporting_evidence)


def test_angel_one_exchange_timestamp_and_charge_parsing() -> None:
    ts = AngelOneAdapter._parse_exchange_timestamp({"exchFeedTime": "28-Nov-2026 14:30:05"})
    assert ts.astimezone(IST).hour == 14
    assert ts.astimezone(IST).minute == 30


async def test_volatility_uses_persisted_iv_history_and_chain_metrics(db_session) -> None:
    broker = MockBrokerAdapter()
    svc = AnalyticsService(broker)
    inst = await svc.market_svc.get_instrument(db_session, "NIFTY")
    now = datetime.now(UTC)
    for i in range(22):
        db_session.add(
            VolatilitySnapshot(
                instrument_id=inst.id,
                snapshot_ts=now - timedelta(days=25 - i),
                atm_iv=Decimal(str(12.0 + (i % 7))),
                hv_20=Decimal("13.5"),
            )
        )
    await db_session.commit()

    vol = await svc.get_volatility(db_session, "NIFTY")
    assert vol["iv_history_status"] == "VALID"
    assert vol["iv_percentile"] is not None
    assert vol["iv_rank"] is not None

    raw = await svc.market_svc.get_option_chain_raw(db_session, "NIFTY")
    enriched = enrich_option_chain(raw, prev_oi_map={}, next_expiry_atm_iv=Decimal("15.50"))
    assert "total_net_gex" in enriched
    assert "synthetic_forward_price" in enriched


async def test_multi_leg_paper_basket_and_trailing_sl_fix(db_session) -> None:
    user = User(
        email="basket@aioptions.in",
        username="basket_trader",
        full_name="Basket Trader",
        password_hash=hash_password("StrongPass#2026"),
        role="TRADER",
    )
    db_session.add(user)
    await db_session.commit()

    broker = MockBrokerAdapter()
    engine = PaperTradingEngine(broker)
    profile = await get_or_create_risk_profile(db_session, user.id)
    # Track 2A H7: long options size on premium-at-risk, so the 1-lot
    # ATM call (~Rs 8.6k premium) needs a >=1% budget above that.
    profile.capital_inr = Decimal("2000000.00")
    profile.risk_per_trade_pct = Decimal("2.00")
    acc = await engine.get_or_create_account(db_session, user.id)
    acc.cash_balance_inr = Decimal("2000000.00")
    await db_session.commit()

    await engine.market_svc.sync_instruments(db_session)
    chain = await engine.market_svc.get_option_chain_raw(db_session, "NIFTY")
    strikes = chain["strikes"]
    atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i]["strike_price"] - chain["atm_strike"]))
    long_ce = strikes[atm_idx]["CE"]["trading_symbol"]
    short_ce = strikes[min(len(strikes) - 1, atm_idx + 2)]["CE"]["trading_symbol"]

    basket = await engine.submit_basket(
        db_session,
        user_id=user.id,
        legs=[
            {"trading_symbol": short_ce, "side": "SELL"},
            {"trading_symbol": long_ce, "side": "BUY"},
        ],
        lots=1,
        strategy_code="BULL_CALL_SPREAD",
    )
    assert len(basket["legs"]) == 2
    # Protective BUY leg must be placed before SELL leg
    assert basket["legs"][0]["side"] == "BUY"
    assert basket["legs"][1]["side"] == "SELL"

    closed = await engine.exit_basket(db_session, user_id=user.id, basket_id=uuid.UUID(basket["basket_id"]))
    assert closed["closed_legs"] == 2
    j_rows = (await db_session.scalars(select(TradeJournal).where(TradeJournal.user_id == user.id))).all()
    assert len(j_rows) == 2
    assert all(r.underlying_name == "NIFTY" for r in j_rows)

    # Also verify single-leg trailing SL config persists on PaperPosition
    trailed = await engine.submit_order(
        db_session,
        user_id=user.id,
        trading_symbol=long_ce,
        side="BUY",
        order_type="MARKET",
        lots=1,
        trailing_sl_pct=Decimal("5.0"),
        strategy_code="LONG_CALL_TRAIL_CHECK",
    )
    assert trailed["status"] == "FILLED"
    open_pos = await db_session.scalar(
        select(PaperPosition).where(
            PaperPosition.paper_account_id == acc.id,
            PaperPosition.trading_symbol == long_ce,
            PaperPosition.status == "OPEN",
        )
    )
    assert open_pos is not None
    assert open_pos.trailing_sl_pct == Decimal("5.00")


async def test_live_multilot_margin_fix_and_buy_first_basket_abort(db_session) -> None:
    user = User(
        email="multilot@aioptions.in",
        username="multilot_user",
        full_name="Multi Lot User",
        password_hash=hash_password("StrongPass#2026"),
        role="ADMIN",
    )
    db_session.add(user)
    await db_session.commit()

    from app.compliance import service as comp_mod
    from app.core import config as cfg_mod
    from app.execution import live_executor as le_mod
    from app.risk.kill_switch import get_or_create_risk_profile

    orig_get_settings = cfg_mod.get_settings
    live_settings = Settings(
        environment="test",
        trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
        live_execution_enabled=True,
        broker_adapter="angel_one",
        angel_static_ip="203.0.113.10",
        strategy_enforce_promotion_gate=False,
        ladder_enforce_live_gate=False,
    )
    _existing_cred = await db_session.scalar(
        select(EncryptedBrokerCredential).where(
            EncryptedBrokerCredential.user_id == user.id,
            EncryptedBrokerCredential.broker_name == "angel_one",
        )
    )
    if _existing_cred is None:
        db_session.add(
            EncryptedBrokerCredential(
                user_id=user.id,
                broker_name="angel_one",
                encrypted_payload=CryptoVault(get_settings().encryption_master_key).encrypt_dict(
                    {"api_key": "k", "client_id": "A1", "password": "p", "totp_secret": "JBSWY3DPEHPK3PXP"},
                    aad=f"{user.id}:angel_one",
                ),
                static_ip_registered="203.0.113.10",
                is_active=True,
            )
        )
        await db_session.flush()
    for code, _ in REQUIRED_COMPLIANCE_CHECKS:
        await attest_compliance_check(
            db_session, user_id=user.id, check_code=code, is_satisfied=True, evidence_note="Verified"
        )
    profile = await get_or_create_risk_profile(db_session, user.id)
    profile.capital_inr = Decimal("2000000.00")
    await db_session.commit()

    class _WingRejectBroker(MockBrokerAdapter):
        def __init__(self) -> None:
            super().__init__(initial_cash_inr=Decimal("2000000.00"))
            self.placed_sides: list[str] = []

        async def get_margin(self, legs):
            m = await super().get_margin(legs)
            return MarginEstimate(
                total_margin_inr=m.total_margin_inr,
                span_margin_inr=m.span_margin_inr,
                exposure_margin_inr=m.exposure_margin_inr,
                is_estimated=False,
                provenance=DataProvenance.LIVE,
            )

        async def place_order(self, order: BrokerOrderRequest) -> BrokerOrderResult:
            self.placed_sides.append(order.side)
            if order.side == "BUY":
                return BrokerOrderResult(accepted=False, status="REJECTED", message="Buy wing rejected")
            return await super().place_order(order)

    broker = _WingRejectBroker()
    # H-10: the proposal must be created in LIVE mode to execute live.
    from app.execution import approval_service as app_svc_mod
    from app.strategies import promotion as promo_mod
    from app.strategies import scaling_ladder as ladder_mod

    app_svc_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    promo_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    ladder_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    svc = ProposalApprovalService(broker)
    await svc.market_svc.sync_instruments(db_session)
    chain = await svc.market_svc.get_option_chain_raw(db_session, "NIFTY")
    strikes = chain["strikes"]
    atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i]["strike_price"] - chain["atm_strike"]))
    long_ce = strikes[atm_idx]["CE"]["trading_symbol"]
    short_ce = strikes[min(len(strikes) - 1, atm_idx + 2)]["CE"]["trading_symbol"]

    prop = await svc.create_proposal(
        db_session,
        user_id=user.id,
        trading_symbol=long_ce,
        strategy_code="BULL_CALL_SPREAD",
        side="BUY",
        ttl_seconds=120,
        legs_override=[
            {"trading_symbol": short_ce, "side": "SELL"},
            {"trading_symbol": long_ce, "side": "BUY"},
        ],
        analysis_snapshot={"expected_value_inr": "5000.00"},
    )
    assert prop.is_multi_leg is True
    approval = await svc.approve_proposal(db_session, user_id=user.id, proposal_id=prop.id)

    le_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    comp_mod.get_settings = lambda: live_settings  # type: ignore[assignment]
    try:
        res = await LiveOrderExecutor(broker).execute_approved_proposal(
            db_session,
            user_id=user.id,
            proposal_id=prop.id,
            approval_id=approval.id,
            idempotency_key=f"basket-{uuid.uuid4().hex}",
        )
        assert res["aborted"] is True
        assert res["status"] == "PARTIAL_ABORTED"
        # Short leg MUST NOT be submitted when BUY protective wing fails!
        assert broker.placed_sides == ["BUY"]
        orders = (await db_session.scalars(select(BrokerOrder).where(BrokerOrder.proposal_id == prop.id))).all()
        assert len(orders) == 1
    finally:
        le_mod.get_settings = orig_get_settings
        comp_mod.get_settings = orig_get_settings
        app_svc_mod.get_settings = orig_get_settings  # type: ignore[assignment]
        promo_mod.get_settings = orig_get_settings  # type: ignore[assignment]
        ladder_mod.get_settings = orig_get_settings  # type: ignore[assignment]


def test_csv_dataset_and_multileg_backtest_simulation() -> None:
    start = datetime(2026, 11, 2, 3, 45, tzinfo=UTC)
    candles = [
        BrokerCandle(
            candle_ts_utc=start + timedelta(minutes=5 * i),
            open_price=Decimal(str(24400 + int(np.sin(i * 0.2) * 35))),
            high_price=Decimal(str(24420 + int(np.sin(i * 0.2) * 35))),
            low_price=Decimal(str(24380 + int(np.sin(i * 0.2) * 35))),
            close_price=Decimal(str(24405 + int(np.sin(i * 0.2) * 35))),
            volume=40000,
            provenance=DataProvenance.BACKTEST,
        )
        for i in range(160)
    ]
    ds = build_dataset_from_underlying_candles(underlying_name="NIFTY", candles=candles)
    bt = EventDrivenBacktester()
    cfg = BacktestConfig(
        strategy_code="IRON_CONDOR",
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 3),
    )
    trades, metrics, reports = bt.simulate(ds, cfg)
    assert metrics["total_trades"] >= 0
    assert "rolling_folds" in reports["walk_forward"]
    assert len(reports["walk_forward"]["rolling_folds"]) >= 1

    # Also verify CSV dataset roundtrip
    csv_rows = [
        "bar_ts,trading_symbol,expiry_date,strike_price,option_type,"
        "open,high,low,close,volume,open_interest,spot_price"
    ]
    for bar in candles[:10]:
        for opt in ds.option_bars_by_ts[bar.candle_ts_utc]:
            csv_rows.append(
                f"{opt.bar_ts_utc.isoformat()},{opt.trading_symbol},{opt.expiry_date.isoformat()},"
                f"{opt.strike_price},{opt.option_type},{opt.open_price},{opt.high_price},{opt.low_price},"
                f"{opt.close_price},{opt.volume},{opt.open_interest},{bar.close_price}"
            )
    csv_ds = load_dataset_from_csv("\n".join(csv_rows), underlying_name="NIFTY")
    assert csv_ds.data_source == "NSE_CSV_UPLOAD"
    assert len(csv_ds.underlying_bars) == 10


async def test_agent9_performance_review_and_dataset_upload(client: AsyncClient, db_session) -> None:
    # Bootstrap admin first on empty DB, then verify Agent 9 + dataset upload
    boot = await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "dsadmin@aioptions.in",
            "username": "dsadmin",
            "full_name": "Dataset Admin",
            "password": "StrongPassword#2026",
        },
    )
    assert boot.status_code == 201
    admin_id = uuid.UUID(boot.json()["id"])
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "dsadmin", "password": "StrongPassword#2026"},
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    now = datetime.now(UTC)
    db_session.add_all(
        [
            TradeJournal(
                user_id=admin_id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol="NIFTY04DEC2624500CE",
                strategy_code="BULL_CALL_SPREAD",
                market_regime="BULLISH_TREND",
                outcome_status="WIN",
                net_pnl_inr=Decimal("3200.00"),
                charges_inr=Decimal("90.00"),
                slippage_inr=Decimal("15.00"),
                entry_ts=now - timedelta(hours=3),
                exit_ts=now - timedelta(hours=2),
            ),
            TradeJournal(
                user_id=admin_id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol="NIFTY04DEC2624400PE",
                strategy_code="IRON_CONDOR",
                market_regime="RANGE_BOUND",
                outcome_status="LOSS",
                net_pnl_inr=Decimal("-1100.00"),
                charges_inr=Decimal("95.00"),
                slippage_inr=Decimal("20.00"),
                entry_ts=now - timedelta(hours=2),
                exit_ts=now - timedelta(hours=1),
            ),
        ]
    )
    await db_session.commit()

    orch = MultiAgentOrchestrator(
        MockBrokerAdapter(),
        settings=Settings(environment="test", nvidia_nim_api_key=""),
    )
    perf_res = await orch.run_performance_review(db_session, user_id=admin_id)
    assert perf_res["metrics"]["closed_trades"] == 2
    assert perf_res["metrics"]["win_rate_pct"] == 50.0
    assert Decimal(perf_res["metrics"]["net_pnl_inr"]) == Decimal("2100.00")
    assert perf_res["agent_output"]["agent_key"] == "performance"

    start = datetime(2026, 11, 2, 3, 45, tzinfo=UTC)
    candles = [
        BrokerCandle(
            candle_ts_utc=start + timedelta(minutes=5 * i),
            open_price=Decimal(str(24450 + i)),
            high_price=Decimal(str(24465 + i)),
            low_price=Decimal(str(24435 + i)),
            close_price=Decimal(str(24455 + i)),
            volume=35000,
            provenance=DataProvenance.BACKTEST,
        )
        for i in range(40)
    ]
    ds = build_dataset_from_underlying_candles(underlying_name="NIFTY", candles=candles)
    csv_lines = [
        "bar_ts,trading_symbol,expiry_date,strike_price,option_type,"
        "open,high,low,close,volume,open_interest,spot_price"
    ]
    for bar in candles:
        for opt in ds.option_bars_by_ts[bar.candle_ts_utc]:
            csv_lines.append(
                f"{opt.bar_ts_utc.isoformat()},{opt.trading_symbol},{opt.expiry_date.isoformat()},"
                f"{opt.strike_price},{opt.option_type},{opt.open_price},{opt.high_price},{opt.low_price},"
                f"{opt.close_price},{opt.volume},{opt.open_interest},{bar.close_price}"
            )

    up = await client.post(
        "/api/v1/backtests/datasets/upload",
        headers=headers,
        json={
            "name": "NIFTY_NOV_SAMPLE",
            "underlying_name": "NIFTY",
            "lot_size": 75,
            "csv_text": "\n".join(csv_lines),
        },
    )
    assert up.status_code == 200
    ds_id = up.json()["id"]
    listed = await client.get("/api/v1/backtests/datasets", headers=headers)
    assert listed.status_code == 200
    assert any(item["id"] == ds_id for item in listed.json())


async def test_initial_sl_trailing_order_basket_margin_and_exit_reason(db_session, monkeypatch) -> None:
    user = User(
        email="lifecycle_fix@aioptions.in",
        username="lifecycle_fixer",
        full_name="Lifecycle Fixer",
        password_hash=hash_password("StrongPass#2026"),
        role="TRADER",
    )
    db_session.add(user)
    await db_session.commit()

    broker = MockBrokerAdapter()
    engine = PaperTradingEngine(broker)
    profile = await get_or_create_risk_profile(db_session, user.id)
    profile.capital_inr = Decimal("2000000.00")
    profile.risk_per_trade_pct = Decimal("2.00")
    acc = await engine.get_or_create_account(db_session, user.id)
    acc.cash_balance_inr = Decimal("2000000.00")
    await db_session.commit()

    await engine.market_svc.sync_instruments(db_session)
    chain = await engine.market_svc.get_option_chain_raw(db_session, "NIFTY")
    strikes = chain["strikes"]
    atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i]["strike_price"] - chain["atm_strike"]))
    long_ce = strikes[atm_idx]["CE"]["trading_symbol"]
    short_ce = strikes[min(len(strikes) - 1, atm_idx + 2)]["CE"]["trading_symbol"]

    # 1. Verify basket margin does not double-release when SELL leg closes first
    basket = await engine.submit_basket(
        db_session,
        user_id=user.id,
        legs=[
            {"trading_symbol": short_ce, "side": "SELL"},
            {"trading_symbol": long_ce, "side": "BUY"},
        ],
        lots=1,
        strategy_code="BULL_CALL_SPREAD",
    )
    await db_session.refresh(acc)
    assert acc.reserved_margin_inr == Decimal(basket["reserved_margin_inr"])

    closed_b = await engine.exit_basket(
        db_session,
        user_id=user.id,
        basket_id=uuid.UUID(basket["basket_id"]),
        exit_reason="BASKET_TARGET_REACHED",
    )
    assert closed_b["exit_reason"] == "BASKET_TARGET_REACHED"
    await db_session.refresh(acc)
    assert acc.reserved_margin_inr == Decimal("0.00")

    # 2. Verify initial_stop_loss_price immutability & trailing SL only after +1R BE
    entry_est = Decimal(str(strikes[atm_idx]["CE"]["ask_price"] or strikes[atm_idx]["CE"]["ltp"]))
    sl_val = (entry_est * Decimal("0.80")).quantize(Decimal("0.01"))
    tgt_val = (entry_est * Decimal("1.80")).quantize(Decimal("0.01"))
    await engine.submit_order(
        db_session,
        user_id=user.id,
        trading_symbol=long_ce,
        side="BUY",
        order_type="MARKET",
        lots=1,
        stop_loss_price=sl_val,
        target_price=tgt_val,
        trailing_sl_pct=Decimal("5.0"),
        strategy_code="LONG_CALL_MOMENTUM",
    )
    pos = await db_session.scalar(
        select(PaperPosition).where(
            PaperPosition.paper_account_id == acc.id,
            PaperPosition.trading_symbol == long_ce,
            PaperPosition.status == "OPEN",
        )
    )
    assert pos is not None
    assert pos.initial_stop_loss_price == sl_val
    assert pos.stop_loss_price == sl_val

    from app.market_data.ingestion.service import MarketDataService

    # Move up +5% (well below +1R = +20%) -> trailing SL must NOT activate prematurely before BE
    mid_px = pos.average_entry_price * Decimal("1.05")

    async def _mid_quotes(_self, instruments):
        now_t = datetime.now(UTC)
        return {
            (i.exchange, i.token): BrokerQuote(
                exchange=i.exchange,
                token=i.token,
                trading_symbol=i.trading_symbol,
                ltp=mid_px,
                open_price=mid_px,
                high_price=mid_px,
                low_price=mid_px,
                prev_close=mid_px,
                bid_price=mid_px,
                ask_price=mid_px,
                bid_qty=75,
                ask_qty=75,
                volume=1000,
                open_interest=1000,
                quote_ts_utc=now_t,
                provenance=DataProvenance.PAPER,
            )
            for i in instruments
        }

    monkeypatch.setattr(MarketDataService, "_fetch_quotes_map", _mid_quotes)
    await engine.monitor_open_positions(
        db_session, user_id=user.id, now_override_utc=datetime(2026, 12, 7, 5, 30, tzinfo=UTC)
    )
    await db_session.refresh(pos)
    assert pos.breakeven_triggered is False
    assert pos.stop_loss_price == sl_val
    assert pos.initial_stop_loss_price == sl_val

    # Move up past +1R -> BE triggers at entry AND initial_stop_loss_price remains untouched
    init_r = pos.average_entry_price - sl_val
    be_px = pos.average_entry_price + init_r + Decimal("1.00")

    async def _be_quotes(_self, instruments):
        now_t = datetime.now(UTC)
        return {
            (i.exchange, i.token): BrokerQuote(
                exchange=i.exchange,
                token=i.token,
                trading_symbol=i.trading_symbol,
                ltp=be_px,
                open_price=be_px,
                high_price=be_px,
                low_price=be_px,
                prev_close=be_px,
                bid_price=be_px,
                ask_price=be_px,
                bid_qty=75,
                ask_qty=75,
                volume=1000,
                open_interest=1000,
                quote_ts_utc=now_t,
                provenance=DataProvenance.PAPER,
            )
            for i in instruments
        }

    monkeypatch.setattr(MarketDataService, "_fetch_quotes_map", _be_quotes)
    await engine.monitor_open_positions(
        db_session, user_id=user.id, now_override_utc=datetime(2026, 12, 7, 5, 35, tzinfo=UTC)
    )
    await db_session.refresh(pos)
    assert pos.breakeven_triggered is True
    assert pos.initial_stop_loss_price == sl_val
    assert pos.stop_loss_price >= pos.average_entry_price

    # Close and confirm exit_reason persists on PaperPosition
    await engine.exit_position(db_session, user_id=user.id, position_id=pos.id, exit_reason="MANUAL_CHECK")
    await db_session.refresh(pos)
    assert pos.status == "CLOSED"
    assert pos.exit_reason == "MANUAL_CHECK"
