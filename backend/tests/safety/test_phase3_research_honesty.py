"""Phase 3 tests: backtester next-bar realism, validation honesty, POP/EV, shadow gate & closed bars."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import numpy as np
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.payoff import OptionLegSpec, compute_surface_implied_pop_and_ev
from app.backtesting.charges import calculate_option_exercise_stt
from app.backtesting.data_loader import (
    HistoricalDataset,
    HistoricalOptionBar,
    generate_synthetic_historical_dataset,
)
from app.backtesting.simulator import BacktestConfig, EventDrivenBacktester
from app.backtesting.validation import compute_deflated_sharpe_ratio
from app.brokers.base import BrokerCandle
from app.brokers.factory import get_broker_adapter
from app.core.config import DataProvenance, apply_runtime_overrides, clear_runtime_overrides
from app.core.exceptions import SafetyViolationError
from app.core.time_utils import IST, to_utc
from app.indicators.engine import calculate_indicators, split_closed_and_forming_bars
from app.market_data.ingestion.service import MarketDataService
from app.models.backtest import BacktestMetric, BacktestParameter, BacktestRun
from app.models.market import Instrument, OptionChainSnapshot
from app.models.strategy import StrategyVersion
from app.models.trading import TradeJournal
from app.models.user import User
from app.strategies.promotion import (
    assert_strategy_live_eligible,
    evaluate_strategy_shadow_promotion,
    promote_strategy_to_live,
)
from app.strategies.registry import sync_strategy_catalog


def _build_trend_option_dataset(
    *,
    num_bars: int = 32,
    jump_bar_idx: int | None = None,
    jump_open_px: Decimal = Decimal("140.00"),
    expiry_date: date = date(2026, 11, 5),
    session_day: date = date(2026, 11, 2),
    itm_expire_end: bool = False,
    include_put_wall: bool = False,
) -> HistoricalDataset:
    session_start = datetime.combine(session_day, datetime.min.time(), tzinfo=IST).replace(hour=9, minute=15)
    bars: list[BrokerCandle] = []
    opts: dict[datetime, list[HistoricalOptionBar]] = {}
    spot = Decimal("25000.00")
    for idx in range(num_bars):
        ts = (session_start + timedelta(minutes=5 * idx)).astimezone(UTC)
        spot = Decimal("25000.00") + Decimal(idx * 22)
        bars.append(
            BrokerCandle(
                candle_ts_utc=ts,
                open_price=spot - Decimal("4.00"),
                high_price=spot + Decimal("12.00"),
                low_price=spot - Decimal("6.00"),
                close_price=spot,
                volume=85000,
                provenance=DataProvenance.BACKTEST,
            )
        )
        px = Decimal("100.00")
        op = Decimal("100.00")
        hi = Decimal("103.00")
        lo = Decimal("98.00")
        if jump_bar_idx is not None and idx >= jump_bar_idx:
            op = jump_open_px
            px = jump_open_px
            hi = jump_open_px + Decimal("3.00")
            lo = jump_open_px - Decimal("2.00")

        exp_dt = date(2026, 11, 2) if itm_expire_end else expiry_date
        bar_opts = [
            HistoricalOptionBar(
                bar_ts_utc=ts,
                underlying_name="NIFTY",
                trading_symbol="NIFTY02NOV2625300CE",
                expiry_date=exp_dt,
                strike_price=Decimal("25300"),
                option_type="CE",
                open_price=op,
                high_price=hi,
                low_price=lo,
                close_price=px,
                bid_price=max(Decimal("0.05"), px - Decimal("0.50")),
                ask_price=px + Decimal("0.50"),
                volume=80000,
                open_interest=350000,
                lot_size=65,
            ),
            HistoricalOptionBar(
                bar_ts_utc=ts,
                underlying_name="NIFTY",
                trading_symbol="NIFTY02NOV2625300PE",
                expiry_date=exp_dt,
                strike_price=Decimal("25300"),
                option_type="PE",
                open_price=Decimal("80.00"),
                high_price=Decimal("82.00"),
                low_price=Decimal("78.00"),
                close_price=Decimal("80.00"),
                bid_price=Decimal("79.50"),
                ask_price=Decimal("80.50"),
                volume=80000,
                open_interest=350000,
                lot_size=65,
            ),
        ]
        if include_put_wall:
            for k, p_px in (
                (24500, Decimal("10.00")),
                (24700, Decimal("16.00")),
                (24900, Decimal("26.00")),
                (25100, Decimal("45.00")),
                (25300, Decimal("80.00")),
                (25500, Decimal("135.00")),
            ):
                if k == 25300:
                    continue
                bar_opts.append(
                    HistoricalOptionBar(
                        bar_ts_utc=ts,
                        underlying_name="NIFTY",
                        trading_symbol=f"NIFTY02NOV26{k}PE",
                        expiry_date=exp_dt,
                        strike_price=Decimal(str(k)),
                        option_type="PE",
                        open_price=p_px,
                        high_price=p_px + Decimal("2.00"),
                        low_price=p_px - Decimal("2.00"),
                        close_price=p_px,
                        bid_price=p_px - Decimal("0.50"),
                        ask_price=p_px + Decimal("0.50"),
                        volume=80000,
                        open_interest=450000,
                        lot_size=65,
                    )
                )
        # Drop option quotes on final bar when testing ITM expiry settlement
        if not (itm_expire_end and idx == num_bars - 1):
            opts[ts] = bar_opts

    return HistoricalDataset(
        underlying_name="NIFTY",
        data_source="UNIT_TEST_RECORDED",
        dataset_version="1.0",
        underlying_bars=bars,
        option_bars_by_ts=opts,
        is_synthetic=False,
    )


def test_next_bar_open_fill_prevents_same_bar_lookahead() -> None:
    # Signal fires on idx=20 close (px=100.50), fill MUST happen at idx=21 open (142.00 + ask half-spread)
    ds = _build_trend_option_dataset(num_bars=30, jump_bar_idx=21, jump_open_px=Decimal("142.00"))
    cfg = BacktestConfig(
        strategy_code="LONG_CALL_MOMENTUM",
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 2),
        initial_capital_inr=Decimal("200000.00"),
        holding_mode="SWING",
        enable_quant_filters=False,
    )
    trades = EventDrivenBacktester()._simulate_bars(ds, cfg, ds.underlying_bars)
    assert len(trades) == 1
    tr = trades[0]
    assert tr.signal_ts is not None
    assert tr.entry_ts > tr.signal_ts
    assert tr.signal_ts == ds.underlying_bars[20].candle_ts_utc
    assert tr.entry_ts == ds.underlying_bars[21].candle_ts_utc
    assert tr.entry_price >= Decimal("142.00")

    # Signal on final bar must NOT create a phantom entry without a bar t+1
    ds_short = _build_trend_option_dataset(num_bars=25)
    # Remove option bars before bar 24 so only last bar has signal -> 0 trades
    last_ts = ds_short.underlying_bars[-1].candle_ts_utc
    ds_only_last = HistoricalDataset(
        underlying_name="NIFTY",
        data_source="UNIT_TEST",
        dataset_version="1.0",
        underlying_bars=ds_short.underlying_bars,
        option_bars_by_ts={last_ts: ds_short.option_bars_by_ts[last_ts]},
    )
    assert EventDrivenBacktester()._simulate_bars(ds_only_last, cfg, ds_only_last.underlying_bars) == []


def test_exercise_stt_and_expiry_day_elm_margin() -> None:
    # 1. ITM long option held to expiry triggers EXPIRY_SETTLEMENT & 0.15% exercise STT on intrinsic
    ds_exp = _build_trend_option_dataset(num_bars=28, expiry_date=date(2026, 11, 2), itm_expire_end=True)
    cfg = BacktestConfig(
        strategy_code="LONG_CALL_MOMENTUM",
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 2),
        # Track 2A H7: expiry-day long calls size on premium-at-risk
        # under the 0.5% 0DTE budget; Rs 20L funds the ~Rs 9.2k premium.
        initial_capital_inr=Decimal("2000000.00"),
        holding_mode="SWING",
        enable_quant_filters=False,
    )
    trades, metrics, _ = EventDrivenBacktester().simulate(ds_exp, cfg)
    assert len(trades) == 1
    tr = trades[0]
    assert tr.exit_reason == "EXPIRY_SETTLEMENT"
    # Final spot 25000 + 27*22 = 25594 vs strike 25300 -> intrinsic 294 > 0
    expected_ex_stt = calculate_option_exercise_stt(intrinsic_value=tr.exit_price, quantity=tr.quantity)
    assert tr.exercise_stt_inr == expected_ex_stt
    assert tr.exercise_stt_inr > Decimal("0.00")
    assert Decimal(metrics["total_exercise_stt_inr"]) == tr.exercise_stt_inr

    # 2. Short index option credit spread on expiry day incurs +2% ELM margin
    ds_short = _build_trend_option_dataset(
        num_bars=28,
        expiry_date=date(2026, 11, 2),
        session_day=date(2026, 11, 2),
        include_put_wall=True,
    )
    cfg_spread = BacktestConfig(
        strategy_code="BULL_PUT_SPREAD",
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 2),
        initial_capital_inr=Decimal("200000.00"),
        holding_mode="INTRADAY",
        enable_quant_filters=False,
    )
    sp_trades, sp_metrics, _ = EventDrivenBacktester().simulate(ds_short, cfg_spread)
    assert len(sp_trades) >= 1
    assert sp_trades[0].elm_margin_inr > Decimal("0.00")
    assert Decimal(sp_metrics["peak_elm_margin_inr"]) > Decimal("0.00")


async def test_default_backtest_uses_recorded_chain_snapshots_and_rejects_implicit_synthetic(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "p3bt@aioptions.in",
            "username": "p3_tester",
            "full_name": "Phase 3 Tester",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post("/api/v1/auth/login", json={"identifier": "p3_tester", "password": "StrongPassword#2026"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # Explicit synthetic without allow_synthetic=true must be rejected
    rej_syn = await client.post(
        "/api/v1/backtests",
        headers=headers,
        json={"strategy_code": "LONG_CALL_MOMENTUM", "data_source_mode": "SYNTHETIC", "allow_synthetic": False},
    )
    assert rej_syn.status_code == 422

    # Direct python run_and_persist without dataset or allow_synthetic=True must fail closed
    with pytest.raises(ValueError, match="Recorded option-chain dataset is required"):
        await EventDrivenBacktester().run_and_persist(
            db_session,
            user_id=uuid.uuid4(),
            cfg=BacktestConfig(),
            dataset=None,
            allow_synthetic=False,
        )

    # Seed >= 28 recorded OptionChainSnapshot bars and run default RECORDED_HISTORY backtest
    await MarketDataService(get_broker_adapter()).ensure_instruments_synced(db_session)
    inst = await db_session.scalar(select(Instrument).where(Instrument.trading_symbol == "NIFTY"))
    assert inst is not None
    start_ist = datetime(2026, 11, 2, 9, 15, tzinfo=IST)
    snaps: list[OptionChainSnapshot] = []
    for i in range(30):
        ts_u = (start_ist + timedelta(minutes=5 * i)).astimezone(UTC)
        spot_v = Decimal("25000.00") + Decimal(i * 15)
        snaps.append(
            OptionChainSnapshot(
                snapshot_ts=ts_u,
                underlying_instrument_id=inst.id,
                underlying_name="NIFTY",
                expiry_date=date(2026, 11, 5),
                spot_price=spot_v,
                atm_strike=Decimal("25000.00"),
                pcr_oi=Decimal("1.15"),
                pcr_volume=Decimal("1.10"),
                chain_payload={
                    "atm_iv": 14.0,
                    "strikes": [
                        {
                            "strike_price": "25000",
                            "CE": {
                                "trading_symbol": "NIFTY05NOV2625000CE",
                                "ltp": str(120 + i * 2),
                                "bid_price": str(119 + i * 2),
                                "ask_price": str(121 + i * 2),
                                "volume": 65000,
                                "open_interest": 420000,
                                "lot_size": 65,
                            },
                            "PE": {
                                "trading_symbol": "NIFTY05NOV2625000PE",
                                "ltp": str(max(10, 110 - i)),
                                "bid_price": str(max(9, 109 - i)),
                                "ask_price": str(max(11, 111 - i)),
                                "volume": 65000,
                                "open_interest": 390000,
                                "lot_size": 65,
                            },
                        }
                    ],
                },
                provenance="LIVE",
            )
        )
    db_session.add_all(snaps)
    await db_session.commit()

    ok_rec = await client.post(
        "/api/v1/backtests",
        headers=headers,
        json={
            "strategy_code": "LONG_CALL_MOMENTUM",
            "underlying_name": "NIFTY",
            "start_date": "2026-11-02",
            "end_date": "2026-11-02",
            "initial_capital_inr": "100000.00",
        },
    )
    assert ok_rec.status_code == 200
    body = ok_rec.json()
    assert body["data_source"] == "RECORDED_OPTION_CHAIN_SNAPSHOTS"
    assert body["is_synthetic"] is False
    assert body["synthetic_warning"] is None


def test_purged_walk_forward_dsr_block_bootstrap_and_mtm_curve() -> None:
    ds = generate_synthetic_historical_dataset(
        underlying_name="NIFTY",
        start_date=date(2026, 10, 19),
        end_date=date(2026, 10, 30),
    )
    cfg = BacktestConfig(
        strategy_code="LONG_CALL_MOMENTUM",
        underlying_name="NIFTY",
        start_date=date(2026, 10, 19),
        end_date=date(2026, 10, 30),
        initial_capital_inr=Decimal("100000.00"),
    )
    trades, metrics, reports = EventDrivenBacktester().simulate(ds, cfg)
    wf = reports["walk_forward"]
    # S2: sequential non-overlapping folds replace the old expanding-fit
    # purged WF, whose fold-2 fit window contained fold-1 test bars.
    assert wf["method"] == "SEQUENTIAL_NON_OVERLAPPING_EMBARGO_WF"
    assert len(wf["rolling_folds"]) >= 1
    for fold in wf["rolling_folds"]:
        assert fold["embargo_bars"] >= 12
        fit_end_iso = fold["fit_range"].split("..")[1]
        test_start_iso = fold["test_range"].split("..")[0]
        assert to_utc(datetime.fromisoformat(test_start_iso)) > to_utc(datetime.fromisoformat(fit_end_iso))
    # S2: no test window may overlap any fit window (stitched OOS is fully OOS).
    fold_ranges = [
        (
            to_utc(datetime.fromisoformat(f["fit_range"].split("..")[0])),
            to_utc(datetime.fromisoformat(f["fit_range"].split("..")[1])),
            to_utc(datetime.fromisoformat(f["test_range"].split("..")[0])),
            to_utc(datetime.fromisoformat(f["test_range"].split("..")[1])),
        )
        for f in wf["rolling_folds"]
    ]
    for fit_start, fit_end, _, _ in fold_ranges:
        for _, _, test_start, test_end in fold_ranges:
            assert fit_end < test_start or fit_start > test_end

    mc = reports["monte_carlo"]
    assert mc["method"] == "BLOCK_BOOTSTRAP"
    # S2: the live selection stack may honestly produce zero trades on
    # synthetic data; block bootstrap then has nothing to resample.
    assert mc["block_size"] >= 1 or len(trades) == 0
    assert "deflated_sharpe_ratio" in metrics

    # Deflated Sharpe penalizes multiple-testing trials strictly vs N=1
    rng = np.random.default_rng(7)
    sample_rets = rng.normal(0.002, 0.015, size=60)
    dsr_single = compute_deflated_sharpe_ratio(sample_rets, num_trials=1)
    dsr_many = compute_deflated_sharpe_ratio(sample_rets, num_trials=50)
    assert float(dsr_many["deflated_sharpe_ratio"]) < float(dsr_single["deflated_sharpe_ratio"])

    # MTM drawdown catches intratrade unrealized dip even on profitable closed trade
    session_start = datetime(2026, 11, 2, 9, 15, tzinfo=IST)
    bars: list[BrokerCandle] = []
    opts: dict[datetime, list[HistoricalOptionBar]] = {}
    for i in range(28):
        ts = (session_start + timedelta(minutes=5 * i)).astimezone(UTC)
        spot = Decimal("25000") + Decimal(i * 20)
        bars.append(
            BrokerCandle(
                candle_ts_utc=ts,
                open_price=spot - Decimal("3"),
                high_price=spot + Decimal("10"),
                low_price=spot - Decimal("5"),
                close_price=spot,
                volume=80000,
                provenance=DataProvenance.BACKTEST,
            )
        )
        # Drop temporarily to 82 on bar 23 (above SL 75) before recovering to 118 at exit
        px = Decimal("82.00") if i == 23 else (Decimal("118.00") if i >= 26 else Decimal("100.00"))
        opts[ts] = [
            HistoricalOptionBar(
                bar_ts_utc=ts,
                underlying_name="NIFTY",
                trading_symbol="NIFTY05NOV2625400CE",
                expiry_date=date(2026, 11, 5),
                strike_price=Decimal("25400"),
                option_type="CE",
                open_price=px,
                high_price=px + Decimal("1.00"),
                low_price=px - Decimal("1.00"),
                close_price=px,
                bid_price=px - Decimal("0.20"),
                ask_price=px + Decimal("0.20"),
                volume=80000,
                open_interest=300000,
                lot_size=65,
            ),
            HistoricalOptionBar(
                bar_ts_utc=ts,
                underlying_name="NIFTY",
                trading_symbol="NIFTY05NOV2625400PE",
                expiry_date=date(2026, 11, 5),
                strike_price=Decimal("25400"),
                option_type="PE",
                open_price=Decimal("90.00"),
                high_price=Decimal("92.00"),
                low_price=Decimal("88.00"),
                close_price=Decimal("90.00"),
                bid_price=Decimal("89.80"),
                ask_price=Decimal("90.20"),
                volume=80000,
                open_interest=300000,
                lot_size=65,
            ),
        ]
    ds_mtm = HistoricalDataset("NIFTY", "UNIT", "1.0", bars, opts)
    _, mtm_metrics, _ = EventDrivenBacktester().simulate(
        ds_mtm,
        BacktestConfig(
            strategy_code="LONG_CALL_MOMENTUM",
            initial_capital_inr=Decimal("100000.00"),
            stop_loss_pct=Decimal("0.28"),
            target_pct=Decimal("0.40"),
            holding_mode="SWING",
            enable_quant_filters=False,
        ),
    )
    assert Decimal(mtm_metrics["net_pnl_inr"]) > Decimal("0.00")
    assert Decimal(mtm_metrics["max_drawdown_pct"]) > Decimal("0.00")
    assert len(mtm_metrics["equity_curve"]) >= 6


def test_surface_implied_payoff_pop_and_managed_exit_ev() -> None:
    surface = {
        Decimal("24600"): 18.0,
        Decimal("24800"): 16.0,
        Decimal("25000"): 14.0,
        Decimal("25200"): 13.5,
        Decimal("25400"): 13.0,
    }
    # Long ATM Call at 25000 paying 180 premium breaks even at ~25182 -> surface POP < 48% (NOT naive 50% delta!)
    res_call = compute_surface_implied_pop_and_ev(
        legs=[
            OptionLegSpec(
                option_type="CE",
                side="BUY",
                strike=Decimal("25000"),
                premium=Decimal("180.00"),
                quantity=65,
            )
        ],
        spot_price=Decimal("25000"),
        t_expiry_years=3.0 / 365.0,
        surface_iv_by_strike=surface,
        fallback_iv_pct=14.0,
        estimated_charges_inr=Decimal("55.00"),
        estimated_slippage_inr=Decimal("32.50"),
        stop_loss_inr=Decimal("2925.00"),
        target_profit_inr=Decimal("4500.00"),
        max_holding_minutes=150,
    )
    assert res_call.surface_pop_pct < Decimal("48.00")
    assert res_call.pop_method == "SURFACE_PAYOFF_BREAKEVEN"
    assert res_call.ev_method == "MANAGED_EXIT_DISTRIBUTION"
    prob_sum = res_call.tp_hit_prob_pct + res_call.sl_hit_prob_pct + res_call.horizon_exit_prob_pct
    assert Decimal("99.00") <= prob_sum <= Decimal("101.00")

    # Iron Condor collecting credit should have strictly higher surface POP across double breakevens
    res_ic = compute_surface_implied_pop_and_ev(
        legs=[
            OptionLegSpec("PE", "SELL", Decimal("24800"), Decimal("75.00"), 65),
            OptionLegSpec("PE", "BUY", Decimal("24600"), Decimal("30.00"), 65),
            OptionLegSpec("CE", "SELL", Decimal("25200"), Decimal("70.00"), 65),
            OptionLegSpec("CE", "BUY", Decimal("25400"), Decimal("25.00"), 65),
        ],
        spot_price=Decimal("25000"),
        t_expiry_years=3.0 / 365.0,
        surface_iv_by_strike=surface,
        fallback_iv_pct=14.0,
        estimated_charges_inr=Decimal("180.00"),
        estimated_slippage_inr=Decimal("65.00"),
        stop_loss_inr=Decimal("5850.00"),
        target_profit_inr=Decimal("3200.00"),
        max_holding_minutes=240,
    )
    assert res_ic.surface_pop_pct > Decimal("55.00")


async def test_strategy_shadow_mode_and_promotion_gate(db_session: AsyncSession) -> None:
    versions = await sync_strategy_catalog(db_session)
    ver = versions["LONG_CALL_MOMENTUM"]
    assert ver.lifecycle_mode == "SHADOW"
    assert ver.live_eligible is False

    user = User(
        email="shadow@aioptions.in",
        username="shadow_trader",
        full_name="Shadow Trader",
        password_hash="hash",
        role="TRADER",
    )
    db_session.add(user)
    await db_session.flush()

    # 1. Fail with < 30 trades and < 28 days
    with pytest.raises(SafetyViolationError, match="SHADOW_WINDOW_UNDER_28_DAYS"):
        await promote_strategy_to_live(db_session, strategy_code="LONG_CALL_MOMENTUM", actor_user_id=user.id)

    # 2. Seed synthetic backtest ONLY -> must still block (NO_RECORDED_BACKTEST_BASELINE)
    now = datetime(2026, 12, 18, 8, 0, tzinfo=UTC)
    syn_bt = BacktestRun(
        user_id=user.id,
        underlying_name="NIFTY",
        data_source="SYNTHETIC_BSM_REPLAY",
        dataset_version="v2",
        software_version="0.1",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 15),
        status="COMPLETED",
        completed_at=now,
        is_synthetic=True,
    )
    db_session.add(syn_bt)
    await db_session.flush()
    db_session.add(
        BacktestParameter(backtest_run_id=syn_bt.id, strategy_params={"strategy_code": "LONG_CALL_MOMENTUM"})
    )
    db_session.add(BacktestMetric(backtest_run_id=syn_bt.id, total_trades=40, expectancy_inr=Decimal("400.00")))

    # Seed 32 positive PAPER shadow trades spanning 31 days (avg = +420 INR)
    for i in range(32):
        ts_e = now - timedelta(days=31) + timedelta(days=i)
        db_session.add(
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol="NIFTY05NOV2625000CE",
                strategy_code="LONG_CALL_MOMENTUM",
                market_regime="BULLISH_TREND",
                outcome_status="WIN",
                net_pnl_inr=Decimal("420.00"),
                entry_ts=ts_e,
                exit_ts=ts_e + timedelta(minutes=25),
            )
        )
    await db_session.commit()

    eval_only_syn = await evaluate_strategy_shadow_promotion(db_session, strategy_code="LONG_CALL_MOMENTUM")
    assert eval_only_syn["eligible_for_live_promotion"] is False
    assert "NO_RECORDED_BACKTEST_BASELINE" in eval_only_syn["blockers"]

    # 3. Seed recorded non-synthetic backtest with HIGH divergence (expectancy = 1000 vs shadow 420 -> 58% div >= 30%)
    rec_bt_bad = BacktestRun(
        user_id=user.id,
        underlying_name="NIFTY",
        data_source="RECORDED_OPTION_CHAIN_SNAPSHOTS",
        dataset_version="v2",
        software_version="0.1",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 15),
        status="COMPLETED",
        completed_at=now,
        is_synthetic=False,
    )
    db_session.add(rec_bt_bad)
    await db_session.flush()
    db_session.add(
        BacktestParameter(backtest_run_id=rec_bt_bad.id, strategy_params={"strategy_code": "LONG_CALL_MOMENTUM"})
    )
    db_session.add(
        BacktestMetric(
            backtest_run_id=rec_bt_bad.id,
            total_trades=45,
            expectancy_inr=Decimal("1000.00"),
            profit_factor=Decimal("1.80"),
        )
    )
    await db_session.commit()

    with pytest.raises(SafetyViolationError, match="SHADOW_BACKTEST_DIVERGENCE_GE_30PCT"):
        await promote_strategy_to_live(db_session, strategy_code="LONG_CALL_MOMENTUM", actor_user_id=user.id)

    # Verify strategy_enforce_promotion_gate blocks SHADOW strategy from live execution
    try:
        apply_runtime_overrides(strategy_enforce_promotion_gate=True)
        with pytest.raises(SafetyViolationError, match="SHADOW mode"):
            await assert_strategy_live_eligible(db_session, strategy_code="LONG_CALL_MOMENTUM")
    finally:
        clear_runtime_overrides()

    # 4. Seed matching recorded backtest (expectancy 450 -> 6.67% divergence < 30%) -> promotion SUCCEEDS
    rec_bt_ok = BacktestRun(
        user_id=user.id,
        underlying_name="NIFTY",
        data_source="RECORDED_OPTION_CHAIN_SNAPSHOTS",
        dataset_version="v2",
        software_version="0.1",
        start_date=date(2026, 11, 16),
        end_date=date(2026, 12, 1),
        status="COMPLETED",
        completed_at=now + timedelta(hours=1),
        is_synthetic=False,
    )
    db_session.add(rec_bt_ok)
    await db_session.flush()
    db_session.add(
        BacktestParameter(backtest_run_id=rec_bt_ok.id, strategy_params={"strategy_code": "LONG_CALL_MOMENTUM"})
    )
    db_session.add(
        BacktestMetric(
            backtest_run_id=rec_bt_ok.id,
            total_trades=45,
            expectancy_inr=Decimal("450.00"),
            profit_factor=Decimal("1.55"),
        )
    )
    await db_session.commit()

    promoted = await promote_strategy_to_live(db_session, strategy_code="LONG_CALL_MOMENTUM", actor_user_id=user.id)
    assert promoted["eligible_for_live_promotion"] is True
    assert promoted["live_eligible"] is True
    assert promoted["lifecycle_mode"] == "LIVE_ELIGIBLE"
    assert promoted["divergence_pct"] < 30.0

    reloaded_ver = await db_session.scalar(select(StrategyVersion).where(StrategyVersion.id == ver.id))
    assert reloaded_ver is not None and reloaded_ver.live_eligible is True


def test_closed_bar_discipline_excludes_forming_candle_from_signals() -> None:
    start_utc = datetime(2026, 12, 18, 3, 45, tzinfo=UTC)
    closed_candles: list[BrokerCandle] = []
    for i in range(24):
        ts = start_utc + timedelta(minutes=5 * i)
        px = Decimal("25000") + Decimal(i * 4)
        closed_candles.append(
            BrokerCandle(
                candle_ts_utc=ts,
                open_price=px - Decimal("2"),
                high_price=px + Decimal("5"),
                low_price=px - Decimal("4"),
                close_price=px,
                volume=50000,
                provenance=DataProvenance.LIVE,
            )
        )
    # 25th candle starts immediately after bar 24 and is STILL FORMING (+2m inside 5m bar) with a massive +10% spike
    forming_ts = closed_candles[-1].candle_ts_utc + timedelta(minutes=5)
    now_utc = forming_ts + timedelta(minutes=2)
    forming_spike = BrokerCandle(
        candle_ts_utc=forming_ts,
        open_price=Decimal("25092"),
        high_price=Decimal("27500"),
        low_price=Decimal("25090"),
        close_price=Decimal("27500"),
        volume=900000,
        provenance=DataProvenance.LIVE,
    )
    all_candles = [*closed_candles, forming_spike]

    closed_part, forming_part = split_closed_and_forming_bars(all_candles, timeframe="5m", now_utc=now_utc)
    assert len(closed_part) == 24
    assert forming_part is not None and forming_part.close_price == Decimal("27500")

    sig_closed = calculate_indicators(all_candles, timeframe="5m", closed_bars_only=True, now_utc=now_utc)
    ref_closed = calculate_indicators(closed_candles, timeframe="5m", closed_bars_only=False, now_utc=now_utc)
    sig_with_forming = calculate_indicators(all_candles, timeframe="5m", closed_bars_only=False, now_utc=now_utc)

    assert sig_closed.forming_bar_excluded is True
    assert sig_closed.signal_bars_mode == "CLOSED_BARS_ONLY"
    assert sig_closed.forming_bar is not None
    assert sig_closed.forming_bar["close"] == "27500"
    assert sig_closed.forming_bar["display_only"] is True
    assert sig_closed.latest_close == ref_closed.latest_close
    assert sig_closed.ema_9 == ref_closed.ema_9
    assert sig_closed.rsi_14 == ref_closed.rsi_14
    assert sig_with_forming.latest_close == Decimal("27500")
