"""Track 2A audit-fix regressions (C1-C4, H1-H12, M2/M5/M8/M10/M12, 2D-H7).

Numeric expectations are hand-computed; the arithmetic is shown in each
test so a failure points at the formula, not at a copied constant.
"""

from __future__ import annotations

import types
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest

from app.analytics.payoff import (
    OptionLegSpec,
    compute_surface_implied_pop_and_ev,
    holding_years_act365,
)
from app.backtesting.charges import LegChargeSpec, calculate_round_trip_charges
from app.backtesting.data_loader import (
    build_dataset_from_underlying_candles,
    load_dataset_from_csv,
    parse_nse_option_csv,
    resolve_lot_size,
    weekly_expiry_date,
)
from app.backtesting.live_stack import (
    daily_iv_closes,
    evaluate_live_candidate,
    resample_daily_bars,
)
from app.backtesting.simulator import (
    _bar_duration_minutes,
    _bar_end_ist,
    _intrabar_short_vol_exit,
    _missing_quote_action,
    _participation_lots,
)
from app.brokers.base import BrokerCandle
from app.core.config import DataProvenance
from app.greeks.bsm import bsm_price_and_greeks, time_to_expiry_years
from app.indicators.engine import calculate_indicators
from app.regimes.classifier import classify_market_regime
from app.risk.profit_gates import (
    backtest_baseline_qualification,
    expectancy_divergence_pct,
    normalize_backtest_expectancy,
)
from app.risk.sizing import calculate_long_option_size
from app.strategies.engine import StrategyEngine
from app.strategies.registry import STRATEGY_BY_CODE
from app.strategies.scoring import QuantEdgeContext, score_strategy_candidate
from app.strategies.zero_dte import zero_dte_leg_price, zero_dte_round_trip_charges

SPOT = Decimal("24500")
SURF = {Decimal(k): 14.0 for k in (24100, 24300, 24500, 24700, 24900)}


def _condor_legs(short_ce: str = "40", short_pe: str = "38") -> list[OptionLegSpec]:
    return [
        OptionLegSpec(option_type="CE", side="SELL", strike=Decimal("24700"), premium=Decimal(short_ce), quantity=65),
        OptionLegSpec(option_type="CE", side="BUY", strike=Decimal("24900"), premium=Decimal("12"), quantity=65),
        OptionLegSpec(option_type="PE", side="SELL", strike=Decimal("24300"), premium=Decimal(short_pe), quantity=65),
        OptionLegSpec(option_type="PE", side="BUY", strike=Decimal("24100"), premium=Decimal("10"), quantity=65),
    ]


# --- C1: managed EV anchored to actual net premium --------------------------


def test_c1_ev_moves_one_to_one_with_credit() -> None:
    """Raising short premiums by (10+8) pts x 65 qty = Rs 1,170 extra credit
    must raise EV by exactly Rs 1,170: MTM = model value - actual net paid,
    and the lattice probabilities sum to 1. The pre-fix BSM entry anchor
    produced identical EV at any credit."""
    common = dict(
        spot_price=SPOT,
        t_expiry_years=3 / 365,
        surface_iv_by_strike=SURF,
        fallback_iv_pct=14.0,
        estimated_charges_inr=Decimal("204.12"),
        estimated_slippage_inr=Decimal("0"),
        stop_loss_inr=None,
        target_profit_inr=None,
        max_holding_minutes=300,
    )
    base = compute_surface_implied_pop_and_ev(legs=_condor_legs("40", "38"), **common)
    rich = compute_surface_implied_pop_and_ev(legs=_condor_legs("50", "46"), **common)
    assert rich.managed_ev_inr - base.managed_ev_inr == Decimal("1170.00")
    assert rich.managed_ev_inr > base.managed_ev_inr


# --- H3: no fabricated fallback IV ------------------------------------------


def test_h3_surface_ev_unavailable_without_iv() -> None:
    with pytest.raises(ValueError, match="IV_UNAVAILABLE"):
        compute_surface_implied_pop_and_ev(
            legs=_condor_legs(),
            spot_price=SPOT,
            t_expiry_years=3 / 365,
            surface_iv_by_strike={},
            fallback_iv_pct=None,
        )


# --- M2: single ACT/365 clock, no 25% hold floor ----------------------------


def test_m2_holding_years_act365_exact() -> None:
    # 300 minutes / (365*24*60) minutes per year.
    assert holding_years_act365(300) == pytest.approx(300 / 525600)
    assert holding_years_act365(525600) == pytest.approx(1.0)


def test_m2_short_hold_not_floored_to_quarter_expiry() -> None:
    legs = [
        OptionLegSpec(option_type="CE", side="SELL", strike=Decimal("24700"), premium=Decimal("180"), quantity=65),
        OptionLegSpec(option_type="CE", side="BUY", strike=Decimal("24900"), premium=Decimal("90"), quantity=65),
        OptionLegSpec(option_type="PE", side="SELL", strike=Decimal("24300"), premium=Decimal("175"), quantity=65),
        OptionLegSpec(option_type="PE", side="BUY", strike=Decimal("24100"), premium=Decimal("85"), quantity=65),
    ]
    common = dict(
        spot_price=SPOT,
        t_expiry_years=30 / 365,
        surface_iv_by_strike=SURF,
        fallback_iv_pct=14.0,
        estimated_charges_inr=Decimal("204.12"),
        estimated_slippage_inr=Decimal("0"),
        stop_loss_inr=Decimal("9000"),
        target_profit_inr=Decimal("6000"),
    )
    ev_300m = compute_surface_implied_pop_and_ev(legs=legs, max_holding_minutes=300, **common).managed_ev_inr
    ev_7p5d = compute_surface_implied_pop_and_ev(legs=legs, max_holding_minutes=10800, **common).managed_ev_inr
    # Under the old 25%-of-expiry floor, 300m would price as 7.5 days and
    # the two EVs would be identical. They must differ, by a small amount.
    assert ev_300m != ev_7p5d
    assert abs(ev_300m - ev_7p5d) < Decimal("100")


# --- H1/H2: per-leg round-trip charges --------------------------------------


def test_h1_h2_round_trip_charges_hand_computed() -> None:
    """Condor SELL CE 40 / BUY CE 12 / SELL PE 38 / BUY PE 10, qty 65.

    Per-order charges (brokerage 20, STT 0.15% sell-side, exchange
    0.03503%, stamp 0.003% buy-side, GST 18% on brokerage+exchange+SEBI):
      entry: SELL40 28.57 + BUY12 23.94 + SELL38 28.33 + BUY10 23.89 = 104.73
      exit : BUY40 24.75 + SELL12 25.09 + BUY38 24.70 + SELL10 24.85 =  99.39
      round trip = 204.12 (brokerage 8 orders x 20 = 160 included).
    """
    legs = [
        LegChargeSpec(side="SELL", entry_price=Decimal("40"), quantity=65, option_type="CE",
                      strike_price=Decimal("24700"), spot_price=SPOT),
        LegChargeSpec(side="BUY", entry_price=Decimal("12"), quantity=65, option_type="CE",
                      strike_price=Decimal("24900"), spot_price=SPOT),
        LegChargeSpec(side="SELL", entry_price=Decimal("38"), quantity=65, option_type="PE",
                      strike_price=Decimal("24300"), spot_price=SPOT),
        LegChargeSpec(side="BUY", entry_price=Decimal("10"), quantity=65, option_type="PE",
                      strike_price=Decimal("24100"), spot_price=SPOT),
    ]
    rt = calculate_round_trip_charges(legs)
    assert rt.entry_charges_inr == Decimal("104.73")
    assert rt.exit_charges_inr == Decimal("99.39")
    assert rt.total_charges_inr == Decimal("204.12")
    assert rt.total_charges_inr > rt.entry_charges_inr


def test_h2_brokerage_once_per_leg_order_not_per_lot() -> None:
    # One order for 130 qty (2 lots): brokerage 20 once.
    # turnover 13000: exchange 4.55, stamp 0.39, GST 4.42 -> total 29.37.
    rt = calculate_round_trip_charges(
        [LegChargeSpec(side="BUY", entry_price=Decimal("100"), quantity=130, option_type="CE",
                       strike_price=Decimal("24500"), spot_price=SPOT)]
    )
    assert rt.entry_charges_inr == Decimal("29.37")


def test_h1_exercise_stt_for_expiry_hold() -> None:
    # Long CE 24500, spot 24700: intrinsic 200 x 65 x 0.15% = 19.50.
    rt = calculate_round_trip_charges(
        [LegChargeSpec(side="BUY", entry_price=Decimal("250"), quantity=65, option_type="CE",
                       strike_price=Decimal("24500"), spot_price=Decimal("24700"), hold_to_expiry=True)]
    )
    assert rt.exercise_stt_inr == Decimal("19.50")
    assert rt.total_charges_inr == Decimal("105.05")  # 30.83 entry + 54.72 exit + 19.50


# --- C3: hurdle on true max loss --------------------------------------------


def _score(ctx: QuantEdgeContext):
    return score_strategy_candidate(
        spec=STRATEGY_BY_CODE["BULL_PUT_SPREAD"],
        market_regime="RANGE_BOUND",
        legs=[],
        reward_to_risk=Decimal("0.40"),
        atm_iv_pct=Decimal("14"),
        hv_20_pct=Decimal("12"),
        quant_context=ctx,
    )


def test_c3_hurdle_uses_true_max_loss() -> None:
    # Audit repro: credit 3,575, true max loss 9,425 -> 15% hurdle 1,413.75.
    # EV 600 cleared the old managed-risk hurdle (~553) but must veto now.
    ctx = QuantEdgeContext(
        expected_value_inr=Decimal("600"),
        max_loss_per_lot_inr=Decimal("9425"),
        managed_risk_per_lot_inr=Decimal("3687"),
        min_expectancy_ratio=Decimal("0.15"),
    )
    assert "BELOW_EXPECTANCY_HURDLE_15PCT" in _score(ctx).breakdown["veto_reasons"]

    ctx_ok = QuantEdgeContext(
        expected_value_inr=Decimal("1500"),
        max_loss_per_lot_inr=Decimal("9425"),
        min_expectancy_ratio=Decimal("0.15"),
    )
    assert "BELOW_EXPECTANCY_HURDLE_15PCT" not in _score(ctx_ok).breakdown["veto_reasons"]


# --- M10: capital feasibility in status -------------------------------------


def test_m10_wait_capital_when_unaffordable() -> None:
    legs = [
        types.SimpleNamespace(side="SELL", liquidity_score=Decimal("90")),
        types.SimpleNamespace(side="BUY", liquidity_score=Decimal("90")),
    ]

    def _score_capital(ctx: QuantEdgeContext):
        return score_strategy_candidate(
            spec=STRATEGY_BY_CODE["BULL_PUT_SPREAD"],
            market_regime="SIDEWAYS_RANGE",
            legs=legs,
            reward_to_risk=Decimal("0.60"),
            atm_iv_pct=Decimal("14"),
            hv_20_pct=Decimal("12"),
            quant_context=ctx,
        )

    base = dict(
        expected_value_inr=Decimal("1500"),
        max_loss_per_lot_inr=Decimal("9425"),
        min_expectancy_ratio=Decimal("0.15"),
        prob_of_profit_pct=Decimal("70"),
    )
    broke = _score_capital(QuantEdgeContext(**base, sizing_lots=0, exposure_ok=False))
    assert broke.status == "WAIT_CAPITAL"
    funded = _score_capital(QuantEdgeContext(**base, sizing_lots=1, exposure_ok=True))
    assert funded.status == "CANDIDATE"


# --- C4/H12: normalization + qualification ----------------------------------


def test_c4_normalize_backtest_expectancy_per_lot_and_max_loss() -> None:
    # 660/trade at 3 lots -> 220/lot.
    assert normalize_backtest_expectancy(
        expectancy_per_trade_inr=Decimal("660"), avg_lots_per_trade=Decimal("3")
    ) == Decimal("220.00")
    # Same, rescaled from bt max loss 4,712.50 to candidate 9,425 (x2).
    assert normalize_backtest_expectancy(
        expectancy_per_trade_inr=Decimal("660"),
        avg_lots_per_trade=Decimal("3"),
        backtest_max_loss_per_lot_inr=Decimal("4712.50"),
        candidate_max_loss_per_lot_inr=Decimal("9425"),
    ) == Decimal("440.00")


def test_c4_baseline_qualification_rules() -> None:
    recorded = "RECORDED_OPTION_CHAIN_SNAPSHOTS"
    ok, reason, oos = backtest_baseline_qualification(
        is_synthetic=False, data_source=recorded, total_trades=45,
        validation_config={"expectancy_basis": "OOS_STITCHED", "oos_trades": 30},
    )
    assert ok and oos == 30

    ok, reason, _ = backtest_baseline_qualification(
        is_synthetic=True, data_source="SYNTHETIC_BSM_REPLAY", total_trades=100, validation_config={}
    )
    assert not ok and reason == "SYNTHETIC_DATASET"

    ok, reason, _ = backtest_baseline_qualification(
        is_synthetic=False, data_source=recorded, total_trades=29, validation_config={}
    )
    assert not ok and "UNDER_30" in reason

    ok, reason, _ = backtest_baseline_qualification(
        is_synthetic=False, data_source=recorded, total_trades=100,
        validation_config={"expectancy_basis": "IN_SAMPLE_NO_OOS_TRADES", "oos_trades": 0},
    )
    assert not ok and reason.startswith("NON_OOS_BASIS")

    ok, reason, _ = backtest_baseline_qualification(
        is_synthetic=False, data_source="MODEL_GENERATED_FROM_UNDERLYING_CANDLES", total_trades=100,
        validation_config={},
    )
    assert not ok and reason == "MODEL_GENERATED_DATASET"


def test_h12_divergence_per_unit_loss() -> None:
    # Shadow: EV 100 on avg loss 200 -> 0.50. BT: EV 300 on 400 -> 0.75.
    # Divergence = |0.50-0.75|/0.75 = 33.33%.
    div = expectancy_divergence_pct(
        shadow_expectancy_inr=100.0, shadow_avg_loss_inr=200.0,
        backtest_expectancy_inr=300.0, backtest_avg_loss_inr=400.0,
    )
    assert div == pytest.approx(33.33, abs=0.01)
    # Same raw EVs, same loss basis -> 0% (lot scaling cancels).
    div0 = expectancy_divergence_pct(
        shadow_expectancy_inr=100.0, shadow_avg_loss_inr=200.0,
        backtest_expectancy_inr=200.0, backtest_avg_loss_inr=400.0,
    )
    assert div0 == pytest.approx(0.0, abs=0.01)


# --- H9: Greeks x lot_size x lots -------------------------------------------


def test_h9_portfolio_greeks_include_lot_size() -> None:
    svc = StrategyEngine.__new__(StrategyEngine)
    leg = types.SimpleNamespace(
        side="BUY", lots=2, lot_size=65, option_type="CE", strike_price=Decimal("24500"),
        expiry_date=date(2026, 12, 22), entry_price=Decimal("120"),
        delta=Decimal("0.5"), gamma=Decimal("0.001"), theta=Decimal("-10"), vega=Decimal("5"),
    )
    greeks, _pop = svc._compute_portfolio_greeks_and_pop([leg], "LONG_CALL_MOMENTUM")
    # 0.5 x 65 x 2 = 65; theta -10 x 130 = -1300; vega 5 x 130 = 650.
    assert Decimal(greeks["net_delta"]) == Decimal("65.0000")
    assert Decimal(greeks["net_theta_per_day"]) == Decimal("-1300.00")
    assert Decimal(greeks["net_vega_per_1pct"]) == Decimal("650.00")


# --- H7: premium-at-risk sizing ---------------------------------------------


def test_h7_long_option_sizing_on_premium_at_risk() -> None:
    # Capital 50,000 at 1% -> budget 500. Stop risk (100-96)x50 = 200,
    # but premium-at-risk 100x50 = 5,000: a gap through the stop loses
    # the premium, so 0 lots fit.
    res = calculate_long_option_size(
        capital_inr=Decimal("50000"), risk_pct=Decimal("1.00"),
        entry_price=Decimal("100"), stop_loss_price=Decimal("96"), lot_size=50,
    )
    assert res.lots == 0
    assert res.stop_risk_per_lot_inr == Decimal("200.00")
    assert res.premium_at_risk_per_lot_inr == Decimal("5000.00")

    # Capital 500,000 at 1% -> budget 5,000 -> exactly 1 lot.
    res2 = calculate_long_option_size(
        capital_inr=Decimal("500000"), risk_pct=Decimal("1.00"),
        entry_price=Decimal("100"), stop_loss_price=Decimal("96"), lot_size=50,
    )
    assert res2.lots == 1
    assert res2.total_max_loss_inr == Decimal("5000.00")


# --- H8: Tuesday expiry + holiday shift -------------------------------------


def test_h8_weekly_expiry_tuesday_and_holiday_shift() -> None:
    # Mon 2026-12-21 -> Tue 2026-12-22 (not Thursday 24th).
    assert weekly_expiry_date(date(2026, 12, 21)) == date(2026, 12, 22)
    # Tue 2026-03-03 is Holi -> prior trading day Mon 2026-03-02.
    assert weekly_expiry_date(date(2026, 3, 2)) == date(2026, 3, 2)
    # On expiry day itself, expiry is today.
    assert weekly_expiry_date(date(2026, 12, 22)) == date(2026, 12, 22)


# --- C2 / 2D-H7 / M12: dataset provenance -----------------------------------


def test_c2_underlying_candle_dataset_is_synthetic_tuesday() -> None:
    candle = BrokerCandle(
        candle_ts_utc=datetime(2026, 12, 21, 4, 0, tzinfo=UTC),  # Mon 09:30 IST
        open_price=Decimal("24500"), high_price=Decimal("24550"),
        low_price=Decimal("24450"), close_price=Decimal("24520"),
        volume=100000, provenance=DataProvenance.LIVE,
    )
    ds = build_dataset_from_underlying_candles(underlying_name="NIFTY", candles=[candle])
    assert ds.is_synthetic is True
    all_bars = [b for bars in ds.option_bars_by_ts.values() for b in bars]
    assert all_bars and all(b.expiry_date == date(2026, 12, 22) for b in all_bars)
    assert all(b.has_two_sided_quote is False for b in all_bars)


_CSV_NO_SPOT_NO_QUOTES = (
    "timestamp,trading_symbol,strike_price,option_type,expiry_date,open,high,low,close,volume,open_interest\n"
    "2026-11-02T09:15:00,NIFTY03NOV2624500CE,24500,CE,2026-11-03,120,125,118,122,5000,100000\n"
    "2026-11-02T09:15:00,NIFTY03NOV2624500PE,24500,PE,2026-11-03,110,115,108,112,5000,100000\n"
)


def test_c2_csv_missing_spot_and_quotes_marked() -> None:
    ds = load_dataset_from_csv(csv_text=_CSV_NO_SPOT_NO_QUOTES, underlying_name="NIFTY")
    assert ds.is_synthetic is True
    assert "ESTIMATED_SPOT" in ds.provenance_mix
    all_bars = [b for bars in ds.option_bars_by_ts.values() for b in bars]
    assert all_bars and all(b.has_two_sided_quote is False for b in all_bars)


def test_2dh7_csv_two_sided_quotes_flagged() -> None:
    csv_text = (
        "timestamp,trading_symbol,strike_price,option_type,expiry_date,open,high,low,close,bid,ask,volume,open_interest,spot_price\n"
        "2026-11-02T09:15:00,NIFTY03NOV2624500CE,24500,CE,2026-11-03,120,125,118,122,121,123,5000,100000,24510\n"
    )
    bars = parse_nse_option_csv(csv_text, underlying_name="NIFTY")
    assert bars[0].has_two_sided_quote is True
    assert bars[0].bid_price == Decimal("121") and bars[0].ask_price == Decimal("123")


def test_m12_lot_size_per_underlying_not_default_65() -> None:
    assert resolve_lot_size("BANKNIFTY") == 30
    assert resolve_lot_size("SENSEX") == 20
    assert resolve_lot_size("NIFTY", explicit=75) == 75
    with pytest.raises(ValueError, match="No lot size known"):
        resolve_lot_size("UNKNOWNX")


# --- H5: bar-end timing ------------------------------------------------------


def test_h5_bar_end_time_and_duration() -> None:
    start = datetime(2026, 12, 22, 15, 25, tzinfo=UTC)
    assert _bar_end_ist(start, 5).time() == time(15, 30)
    assert _bar_end_ist(datetime(2026, 12, 22, 15, 20, tzinfo=UTC), 5).time() == time(15, 25)
    bars = [
        BrokerCandle(
            candle_ts_utc=datetime(2026, 12, 22, 4, 0, tzinfo=UTC) + timedelta(minutes=5 * i),
            open_price=Decimal("1"), high_price=Decimal("1"), low_price=Decimal("1"),
            close_price=Decimal("1"), volume=1, provenance=DataProvenance.LIVE,
        )
        for i in range(6)
    ]
    assert _bar_duration_minutes(bars) == 5


# --- H6: missing-quote handling ----------------------------------------------


def test_h6_missing_quote_action_matrix() -> None:
    expiry = date(2026, 12, 22)
    # Pre-expiry, fresh staleness -> carry last mark.
    assert _missing_quote_action(
        sim_date=date(2026, 12, 21), expiry_date=expiry, stale_bars=3,
        bar_end_time=time(11, 0), is_last_bar=False,
    ) == "CARRY"
    # Pre-expiry, stale beyond 6 bars -> exit at last mark.
    assert _missing_quote_action(
        sim_date=date(2026, 12, 21), expiry_date=expiry, stale_bars=7,
        bar_end_time=time(11, 0), is_last_bar=False,
    ) == "STALE_EXIT"
    # Expiry day before close -> carry; at/after 15:30 -> settle.
    assert _missing_quote_action(
        sim_date=expiry, expiry_date=expiry, stale_bars=1,
        bar_end_time=time(15, 25), is_last_bar=False,
    ) == "CARRY"
    assert _missing_quote_action(
        sim_date=expiry, expiry_date=expiry, stale_bars=1,
        bar_end_time=time(15, 30), is_last_bar=False,
    ) == "SETTLE"
    # Expiry-day dataset end settles at the last expiry-day close.
    assert _missing_quote_action(
        sim_date=expiry, expiry_date=expiry, stale_bars=1,
        bar_end_time=time(11, 30), is_last_bar=True,
    ) == "SETTLE"
    # After expiry -> settle.
    assert _missing_quote_action(
        sim_date=date(2026, 12, 23), expiry_date=expiry, stale_bars=1,
        bar_end_time=time(9, 20), is_last_bar=False,
    ) == "SETTLE"
    # Pre-expiry at dataset end -> square off at last mark.
    assert _missing_quote_action(
        sim_date=date(2026, 12, 21), expiry_date=expiry, stale_bars=1,
        bar_end_time=time(15, 30), is_last_bar=True,
    ) == "DATASET_EXIT"


# --- M5: participation --------------------------------------------------------


def test_m5_zero_volume_fills_nothing() -> None:
    assert _participation_lots(0, 65, Decimal("0.10")) == 0
    assert _participation_lots(500, 65, Decimal("0.10")) == 0  # 50 shares < 1 lot
    assert _participation_lots(1000, 65, Decimal("0.10")) == 1  # 100 // 65


# --- H11: target fills at target level ---------------------------------------


def test_h11_target_fill_at_target_level_not_extremes() -> None:
    """Short put spread: SELL PE 24000 @20, BUY PE 23800 @8, qty 65.
    Credit = 12x65 = 780. Favourable ticks: short low 2.00, wing high 7.00
    -> favourable MTM (20-2)x65 + (7-8)x65 = 1,105 (combined extremes,
    unachievable together). 50%-credit exit fills at gross MTM
    0.5x780 + entry charges 60 = 450, within one tick per leg."""
    from app.backtesting.data_loader import HistoricalOptionBar

    ts = datetime(2026, 10, 26, 5, 0, tzinfo=UTC)
    expiry = date(2026, 11, 5)

    def _bar(sym: str, strike: int, o: str, h: str, lo: str, c: str, bid: str, ask: str) -> HistoricalOptionBar:
        return HistoricalOptionBar(
            bar_ts_utc=ts, underlying_name="NIFTY", trading_symbol=sym, expiry_date=expiry,
            strike_price=Decimal(strike), option_type="PE",
            open_price=Decimal(o), high_price=Decimal(h), low_price=Decimal(lo), close_price=Decimal(c),
            bid_price=Decimal(bid), ask_price=Decimal(ask), volume=60000, open_interest=100000, lot_size=65,
        )

    opt_by_symbol = {
        "NIFTY24000PE": _bar("NIFTY24000PE", 24000, "18", "21", "2.00", "10", "2.50", "20.50"),
        "NIFTY23800PE": _bar("NIFTY23800PE", 23800, "5", "7.00", "3.00", "5", "3.50", "6.50"),
    }
    legs = [
        {"trading_symbol": "NIFTY24000PE", "side": "SELL", "option_type": "PE",
         "strike_price": Decimal("24000"), "expiry_date": expiry, "quantity": 65, "entry_price": Decimal("20")},
        {"trading_symbol": "NIFTY23800PE", "side": "BUY", "option_type": "PE",
         "strike_price": Decimal("23800"), "expiry_date": expiry, "quantity": 65, "entry_price": Decimal("8")},
    ]
    current_bar = types.SimpleNamespace(
        high_price=Decimal("24560"), low_price=Decimal("24480"), close_price=Decimal("24520")
    )
    result = _intrabar_short_vol_exit(
        legs=legs, opt_by_symbol=opt_by_symbol, current_bar=current_bar, sim_ts=ts,
        entry_charges=Decimal("60"), active_sl_floor=Decimal("-99999"),
        target_inr=Decimal("999999"), strategy_code="BULL_PUT_SPREAD",
    )
    assert result is not None
    reason, prices = result
    assert reason == "CREDIT_50PCT_PROFIT_EXIT"
    mtm = (Decimal("20") - prices[0]) * 65 + (prices[1] - Decimal("8")) * 65
    assert abs(mtm - Decimal("450")) <= Decimal("6.50")  # one 0.05 tick x 130 qty
    assert mtm < Decimal("1105")


# --- H10: daily IVP/HV inputs -------------------------------------------------


def test_h10_daily_iv_closes_collapse_intraday() -> None:
    day1 = datetime(2026, 12, 21, 4, 0, tzinfo=UTC)
    hist = [
        (day1, Decimal("12.0")),
        (day1 + timedelta(hours=2), Decimal("13.5")),  # same IST day, later -> close
        (day1 + timedelta(days=1), Decimal("14.0")),
        (day1 + timedelta(days=2), Decimal("15.0")),
    ]
    closes = daily_iv_closes(hist, before_day=date(2026, 12, 23))
    assert closes == [Decimal("13.5"), Decimal("14.0")]
    # Legacy plain-Decimal history passes through as daily closes.
    assert daily_iv_closes([Decimal("11"), Decimal("12")]) == [Decimal("11"), Decimal("12")]


def test_h10_resample_daily_bars_ohlc() -> None:
    bars = []
    for d in (0, 1):
        for i, px in enumerate((100, 110, 105)):
            bars.append(
                BrokerCandle(
                    candle_ts_utc=datetime(2026, 12, 21 + d, 4, 0, tzinfo=UTC) + timedelta(minutes=5 * i),
                    open_price=Decimal(px), high_price=Decimal(px + 3),
                    low_price=Decimal(px - 2), close_price=Decimal(px + 1),
                    volume=10, provenance=DataProvenance.LIVE,
                )
            )
    daily = resample_daily_bars(bars)
    assert len(daily) == 2
    assert daily[0].open_price == Decimal("100")
    assert daily[0].high_price == Decimal("113")
    assert daily[0].low_price == Decimal("98")
    assert daily[0].close_price == Decimal("106")
    assert daily[0].volume == 30


# --- M8: 0DTE honesty ----------------------------------------------------------


def test_m8_zero_dte_no_fabricated_premium() -> None:
    assert zero_dte_leg_price({}, "SELL") is None
    assert zero_dte_leg_price({"bid_price": "0"}, "SELL") is None
    assert zero_dte_leg_price({"bid_price": "12.50", "ask_price": "13.00"}, "SELL") == Decimal("12.50")
    assert zero_dte_leg_price({"bid_price": "12.50", "ask_price": "13.00"}, "BUY") == Decimal("13.00")
    assert zero_dte_leg_price({"ltp": "9.75"}, "BUY") == Decimal("9.75")


def test_m8_zero_dte_round_trip_includes_exercise_stt() -> None:
    # Long CE wing 24500 @250 spot 24700: exercise STT 19.50 inside 105.05.
    total = zero_dte_round_trip_charges(
        [("CE", "BUY", Decimal("24500"), Decimal("250"), 65)], spot=Decimal("24700")
    )
    assert total == Decimal("105.05")


# --- H4: backtest/live parity --------------------------------------------------


def _parity_opts() -> list:
    ts = datetime(2026, 10, 26, 4, 30, tzinfo=UTC)
    expiry = date(2026, 11, 5)
    t = time_to_expiry_years(expiry, as_of_utc=ts)
    from app.backtesting.data_loader import HistoricalOptionBar

    opts = []
    for k in range(23800, 25201, 50):
        for ot in ("CE", "PE"):
            px, *_ = bsm_price_and_greeks(spot=float(SPOT), strike=float(k), t_years=t, volatility=0.16, option_type=ot)
            p = max(Decimal("0.10"), Decimal(str(round(px, 2))))
            half = max(Decimal("0.10"), (p * Decimal("0.004")).quantize(Decimal("0.05")))
            opts.append(
                HistoricalOptionBar(
                    bar_ts_utc=ts, underlying_name="NIFTY", trading_symbol=f"NIFTY05NOV26{k}{ot}",
                    expiry_date=expiry, strike_price=Decimal(k), option_type=ot,
                    open_price=p, high_price=p + half, low_price=max(Decimal("0.05"), p - half),
                    close_price=p, bid_price=max(Decimal("0.05"), p - half), ask_price=p + half,
                    volume=60000, open_interest=150000, lot_size=65,
                )
            )
    return opts


def test_h4_backtest_surface_ev_matches_live_formula() -> None:
    """The backtest decision's surface EV must reproduce exactly from the
    live formula inputs: risk-neutral drift, round-trip charges+slippage,
    actual premiums (C1 anchor), ACT/365 clock."""
    ts = datetime(2026, 10, 26, 4, 30, tzinfo=UTC)
    bars = []
    px = Decimal("24380")
    s0 = datetime(2026, 10, 26, 3, 45, tzinfo=UTC)
    for i in range(61):
        px = px + (Decimal("6") if i % 3 else Decimal("-4"))
        bars.append(
            BrokerCandle(
                candle_ts_utc=s0 + timedelta(minutes=5 * i), open_price=px - 2,
                high_price=px + 9, low_price=px - 7, close_price=px, volume=50000,
                provenance=DataProvenance.LIVE,
            )
        )
    ind = calculate_indicators(bars, timeframe="5m")
    reg = classify_market_regime(ind)
    decision = evaluate_live_candidate(
        strategy_code="SWING_BULL_CALL_SPREAD",
        regime=reg,
        indicators=ind,
        spot=SPOT,
        visible_opts=_parity_opts(),
        hist_bars=bars,
        sim_ts_utc=ts,
        capital_inr=Decimal("500000"),
        risk_pct=Decimal("1.00"),
        iv_history=[Decimal(str(11 + (i % 5))) for i in range(40)],
        prior_trade_pnls=[],
    )
    diag = decision.diagnostics
    assert diag["physical_drift_annual"] is None
    assert diag["surface_ev_inr"] is not None, f"no surface EV: {decision.decision} {decision.veto_reasons}"
    assert diag["cost_coverage_ratio"] is not None

    payoff_legs = [
        OptionLegSpec(
            option_type=leg.option_type, side=leg.side, strike=leg.strike_price,
            premium=leg.entry_price, quantity=leg.lot_size * max(1, leg.lots),
        )
        for leg in decision.blueprints
    ]
    recomputed = compute_surface_implied_pop_and_ev(
        legs=payoff_legs,
        spot_price=SPOT,
        t_expiry_years=diag["t_expiry_years"],
        surface_iv_by_strike={Decimal(k): v for k, v in diag["iv_surface"].items()},
        fallback_iv_pct=diag["fallback_iv_pct"],
        estimated_charges_inr=Decimal(diag["estimated_charges_inr"]),
        estimated_slippage_inr=Decimal(diag["estimated_slippage_inr"]),
        stop_loss_inr=Decimal(diag["sl_cap_inr"]),
        target_profit_inr=Decimal(diag["tp_target_inr"]),
        max_holding_minutes=diag["hold_mins"],
        physical_drift_annual=None,
        realized_vol_pct=diag["realized_vol_pct"],
    )
    assert abs(recomputed.managed_ev_inr - Decimal(diag["surface_ev_inr"])) <= Decimal("0.01")
