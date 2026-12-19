from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from app.backtesting.data_loader import (
    HistoricalOptionBar,
    generate_synthetic_historical_dataset,
    parse_nse_option_csv,
)
from app.backtesting.live_stack import (
    DEFAULT_LOT_SIZES,
    build_pit_strikes,
    evaluate_live_candidate,
    resolve_lot_size,
)
from app.backtesting.simulator import (
    BacktestConfig,
    EventDrivenBacktester,
    _intrabar_short_vol_exit,
    _walk_forward_splits,
)
from app.brokers.base import BrokerCandle
from app.core.config import DataProvenance
from app.greeks.bsm import bsm_price_and_greeks, time_to_expiry_years
from app.indicators.engine import calculate_indicators
from app.regimes.classifier import classify_market_regime

SPOT = Decimal("24500")
TS = datetime(2026, 10, 26, 4, 30, tzinfo=UTC)
EXPIRY = date(2026, 11, 5)


def _make_opts(expiry: date = EXPIRY, iv: float = 0.16) -> list[HistoricalOptionBar]:
    t = time_to_expiry_years(expiry, as_of_utc=TS)
    opts: list[HistoricalOptionBar] = []
    for k in range(23800, 25201, 50):
        for ot in ("CE", "PE"):
            px, *_ = bsm_price_and_greeks(
                spot=float(SPOT), strike=float(k), t_years=t, volatility=iv, option_type=ot
            )
            p = max(Decimal("0.10"), Decimal(str(round(px, 2))))
            half = max(Decimal("0.10"), (p * Decimal("0.004")).quantize(Decimal("0.05")))
            oi = 400000 if (ot == "PE" and k == 24300) or (ot == "CE" and k == 24700) else 150000
            opts.append(
                HistoricalOptionBar(
                    bar_ts_utc=TS,
                    underlying_name="NIFTY",
                    trading_symbol=f"NIFTY05NOV26{k}{ot}",
                    expiry_date=expiry,
                    strike_price=Decimal(k),
                    option_type=ot,
                    open_price=p,
                    high_price=p + half,
                    low_price=max(Decimal("0.05"), p - half),
                    close_price=p,
                    bid_price=max(Decimal("0.05"), p - half),
                    ask_price=p + half,
                    volume=60000,
                    open_interest=oi,
                    lot_size=65,
                )
            )
    return opts


def _make_bars() -> list[BrokerCandle]:
    bars: list[BrokerCandle] = []
    s0 = datetime(2026, 10, 26, 3, 45, tzinfo=UTC)
    px = Decimal("24380")
    for i in range(61):
        px = px + (Decimal("6") if i % 3 else Decimal("-4"))
        bars.append(
            BrokerCandle(
                candle_ts_utc=s0 + timedelta(minutes=5 * i),
                open_price=px - 2,
                high_price=px + 9,
                low_price=px - 7,
                close_price=px,
                volume=90000,
                provenance=DataProvenance.BACKTEST,
            )
        )
    return bars


def _evaluate(code: str, *, capital: str = "3000000", risk_pct: str = "0.50"):
    bars = _make_bars()
    ind = calculate_indicators(bars, timeframe="5m")
    reg = classify_market_regime(ind)
    return evaluate_live_candidate(
        strategy_code=code,
        regime=reg,
        indicators=ind,
        spot=SPOT,
        visible_opts=_make_opts(),
        hist_bars=bars,
        sim_ts_utc=TS,
        capital_inr=Decimal(capital),
        risk_pct=Decimal(risk_pct),
        iv_history=[Decimal(str(11 + (i % 5))) for i in range(40)],
        prior_trade_pnls=[],
    )


def test_build_pit_strikes_greeks_atm_and_gex() -> None:
    strikes = build_pit_strikes(_make_opts(), spot=SPOT, expiry_dt=EXPIRY, as_of_utc=TS)
    assert strikes
    strikes_sorted = [s["strike_price"] for s in strikes]
    assert strikes_sorted == sorted(strikes_sorted)
    atm = [s for s in strikes if s.get("is_atm")]
    assert len(atm) == 1 and atm[0]["strike_price"] == SPOT
    ce = atm[0]["CE"]
    pe = atm[0]["PE"]
    assert Decimal(str(ce["delta"])) > Decimal("0") and Decimal(str(pe["delta"])) < Decimal("0")
    assert Decimal(str(ce["gamma"])) > Decimal("0")
    assert abs(float(ce["implied_volatility"]) - 16.0) < 1.5
    assert Decimal(str(ce["liquidity_score"])) > Decimal("50")
    assert "net_gex" in atm[0]
    # PIT: contracts with bar_ts after as_of are invisible.
    future_opts = _make_opts()
    future_opts[0] = dataclasses.replace(future_opts[0], bar_ts_utc=TS + timedelta(hours=1))
    strikes2 = build_pit_strikes(future_opts, spot=SPOT, expiry_dt=EXPIRY, as_of_utc=TS)
    assert all(
        (s.get("CE") or {}).get("trading_symbol") != future_opts[0].trading_symbol for s in strikes2
    )


def _make_skewed_ce_opts() -> list[HistoricalOptionBar]:
    """CE surface with upside vol rich (IV rising with strike).

    Track 2A H4: gating EV is risk-neutral, so a BSM-fair spread no
    longer passes on trend drift — acceptance needs a real pricing
    edge. Selling rich upside vol against cheap ATM vol is that edge.
    """
    t = time_to_expiry_years(EXPIRY, as_of_utc=TS)
    out: list[HistoricalOptionBar] = []
    for o in _make_opts():
        if o.option_type != "CE":
            out.append(o)
            continue
        iv = 0.06 + (float(o.strike_price) - 23800) * 0.00012
        px, *_ = bsm_price_and_greeks(
            spot=float(SPOT), strike=float(o.strike_price), t_years=t, volatility=iv, option_type="CE"
        )
        p = max(Decimal("0.10"), Decimal(str(round(px, 2))))
        half = max(Decimal("0.10"), (p * Decimal("0.004")).quantize(Decimal("0.05")))
        out.append(
            dataclasses.replace(
                o,
                open_price=p,
                high_price=p + half,
                low_price=max(Decimal("0.05"), p - half),
                close_price=p,
                bid_price=max(Decimal("0.05"), p - half),
                ask_price=p + half,
            )
        )
    return out


def _evaluate_skewed(code: str, *, capital: str = "3000000", risk_pct: str = "0.50"):
    bars = _make_bars()
    ind = calculate_indicators(bars, timeframe="5m")
    reg = classify_market_regime(ind)
    return evaluate_live_candidate(
        strategy_code=code,
        regime=reg,
        indicators=ind,
        spot=SPOT,
        visible_opts=_make_skewed_ce_opts(),
        hist_bars=bars,
        sim_ts_utc=TS,
        capital_inr=Decimal(capital),
        risk_pct=Decimal(risk_pct),
        iv_history=[Decimal(str(11 + (i % 5))) for i in range(40)],
        prior_trade_pnls=[],
    )


def test_live_candidate_accepted_and_sized_by_live_rules() -> None:
    d = _evaluate_skewed("SWING_BULL_CALL_SPREAD")
    assert d.accepted, (d.decision, d.veto_reasons)
    assert d.decision == "CANDIDATE"
    assert d.capital_feasible and d.lots >= 1
    assert d.expected_value_inr is not None and d.expected_value_inr > Decimal("0")
    assert d.stop_loss_price is not None and d.target_price is not None
    assert d.target_price > d.net_entry_price > d.stop_loss_price
    assert d.blueprints and all(b.entry_price > Decimal("0") for b in d.blueprints)


def test_live_candidate_capital_infeasible_at_small_capital() -> None:
    d = _evaluate_skewed("SWING_BULL_CALL_SPREAD", capital="500000")
    assert not d.accepted
    assert d.decision == "CAPITAL_INFEASIBLE"
    assert d.capital_feasible is False
    assert d.lots == 0
    tiny = _evaluate_skewed("SWING_BULL_CALL_SPREAD", capital="5000")
    assert not tiny.accepted and tiny.lots == 0


def test_live_candidate_regime_ineligible_short_circuits() -> None:
    d = _evaluate("BEAR_PUT_SPREAD")  # bearish strategy in a bullish regime
    assert not d.accepted
    assert d.decision == "REGIME_INELIGIBLE"


def test_walk_forward_splits_non_overlapping_with_embargo() -> None:
    embargo = 66
    folds = _walk_forward_splits(1500, embargo)
    assert 1 <= len(folds) <= 3
    seen_test: list[tuple[int, int]] = []
    for (fit_start, fit_end), (test_start, test_end) in folds:
        assert fit_start < fit_end <= test_start < test_end
        assert test_start - fit_end == embargo
        for prev_start, prev_end in seen_test:
            assert test_end <= prev_start or test_start >= prev_end  # test windows disjoint
        seen_test.append((test_start, test_end))
    # No test window may overlap any fit window (sequential, not expanding).
    for (fit_start, fit_end), _ in folds:
        for test_start, test_end in seen_test:
            assert fit_end <= test_start or fit_start >= test_end
    assert _walk_forward_splits(50, embargo) == []


def test_oos_headline_basis_legacy_selector() -> None:
    ds = generate_synthetic_historical_dataset(
        underlying_name="NIFTY", start_date=date(2026, 10, 19), end_date=date(2026, 11, 13)
    )
    cfg = BacktestConfig(
        strategy_code="LONG_CALL_MOMENTUM",
        underlying_name="NIFTY",
        start_date=date(2026, 10, 19),
        end_date=date(2026, 11, 13),
        initial_capital_inr=Decimal("500000"),
        use_live_stack=False,
    )
    trades, metrics, reports = EventDrivenBacktester().simulate(ds, cfg)
    assert trades
    assert reports["in_sample_full"]["basis"] == "IN_SAMPLE_FULL"
    assert reports["monte_carlo"]["basis"] == "IN_SAMPLE_FULL"
    if reports["oos_stitched"]["trades"] > 0:
        assert metrics["expectancy_basis"] == "OOS_STITCHED"
        assert metrics["expectancy_inr"] == reports["oos_stitched"]["expectancy_inr"]
        assert metrics["total_trades"] == reports["oos_stitched"]["trades"]
    else:  # pragma: no cover - synthetic legacy path reliably trades OOS
        assert metrics["expectancy_basis"] == "IN_SAMPLE_NO_OOS_TRADES"


def test_simulate_live_stack_reports_diagnostics() -> None:
    ds = generate_synthetic_historical_dataset(
        underlying_name="NIFTY", start_date=date(2026, 11, 2), end_date=date(2026, 11, 10)
    )
    cfg = BacktestConfig(
        strategy_code="LONG_CALL_MOMENTUM",
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 10),
        initial_capital_inr=Decimal("500000"),
    )
    _, metrics, reports = EventDrivenBacktester().simulate(ds, cfg)
    diag = reports["live_stack_diagnostics"]
    assert diag["evaluations"] > 0
    assert set(diag["decisions"]) <= {
        "CANDIDATE",
        "VETOED",
        "WAIT",
        "CAPITAL_INFEASIBLE",
        "REGIME_INELIGIBLE",
        "NO_LEGS",
        "NO_PEER_CHAIN_IN_BACKTEST",
    }
    assert metrics["expectancy_basis"] in {
        "OOS_STITCHED",
        "IN_SAMPLE_NO_OOS_TRADES",
        "IN_SAMPLE_INSUFFICIENT_DATA_FOR_WF",
    }


def test_lot_size_resolution_uses_65_for_nifty() -> None:
    assert DEFAULT_LOT_SIZES["NIFTY"] == 65
    assert resolve_lot_size("NIFTY", []) == 65
    assert resolve_lot_size("BANKNIFTY", []) == 30
    bars = _make_opts()
    assert resolve_lot_size("NIFTY", bars) == 65
    csv_text = (
        "timestamp,underlying_name,trading_symbol,expiry_date,strike_price,option_type,open,high,low,close,bid,ask,volume,open_interest\n"
        "2026-10-26T04:30:00+00:00,NIFTY,NIFTY29OCT2624500CE,2026-10-29,24500,CE,100,110,90,105,104,106,1000,5000\n"
    )
    parsed = parse_nse_option_csv(csv_text, underlying_name="NIFTY")
    assert parsed and parsed[0].lot_size == 65


def test_intrabar_strike_touch_exit_fires_where_close_marks_would_not() -> None:
    legs = [
        {
            "trading_symbol": "NIFTY05NOV2624450PE",
            "side": "SELL",
            "option_type": "PE",
            "strike_price": Decimal("24450"),
            "entry_price": Decimal("20.00"),
            "quantity": 65,
            "expiry_date": EXPIRY,
        },
        {
            "trading_symbol": "NIFTY05NOV2624350PE",
            "side": "BUY",
            "option_type": "PE",
            "strike_price": Decimal("24350"),
            "entry_price": Decimal("8.00"),
            "quantity": 65,
            "expiry_date": EXPIRY,
        },
    ]
    # Spot dips to 24420 intrabar (through the 24450 short strike) but closes 24600.
    bar = BrokerCandle(
        candle_ts_utc=TS,
        open_price=Decimal("24600"),
        high_price=Decimal("24650"),
        low_price=Decimal("24420"),
        close_price=Decimal("24600"),
        volume=1000,
        provenance=DataProvenance.BACKTEST,
    )

    def _opt(symbol: str, strike: str, high: str, low: str, bid: str, ask: str) -> HistoricalOptionBar:
        return HistoricalOptionBar(
            bar_ts_utc=TS,
            underlying_name="NIFTY",
            trading_symbol=symbol,
            expiry_date=EXPIRY,
            strike_price=Decimal(strike),
            option_type="PE",
            open_price=Decimal("20"),
            high_price=Decimal(high),
            low_price=Decimal(low),
            close_price=Decimal(bid),
            bid_price=Decimal(bid),
            ask_price=Decimal(ask),
            volume=1000,
            open_interest=10000,
            lot_size=65,
        )

    opt_by_symbol = {
        "NIFTY05NOV2624450PE": _opt("NIFTY05NOV2624450PE", "24450", "30.00", "15.00", "20.00", "22.00"),
        "NIFTY05NOV2624350PE": _opt("NIFTY05NOV2624350PE", "24350", "20.00", "7.00", "8.00", "9.00"),
    }
    net_credit = Decimal("780.00")  # (20-8) * 65
    result = _intrabar_short_vol_exit(
        legs=legs,
        opt_by_symbol=opt_by_symbol,
        current_bar=bar,
        sim_ts=TS,
        entry_charges=Decimal("40.00"),
        active_sl_floor=-net_credit,
        target_inr=net_credit / 2,
        strategy_code="BULL_PUT_SPREAD",
    )
    assert result is not None
    reason, exit_prices = result
    assert reason == "SHORT_STRIKE_TOUCH_EXIT"
    # Exit fills at adverse intrabar marks (short leg high, long leg low).
    assert exit_prices == [Decimal("30.00"), Decimal("7.00")]

    # Close-mark logic (legacy) would NOT exit: close MTM = (20-22)*65 + (8-8)*65 = -130 > -780.
    close_mtm = (Decimal("20") - Decimal("22")) * 65 + (Decimal("8") - Decimal("8")) * 65
    assert close_mtm > -net_credit

    # No touch when the bar low stays above the short strike.
    calm_bar = bar.model_copy(update={"low_price": Decimal("24500")})
    calm_opts = {
        "NIFTY05NOV2624450PE": _opt("NIFTY05NOV2624450PE", "24450", "22.00", "18.00", "20.00", "22.00"),
        "NIFTY05NOV2624350PE": _opt("NIFTY05NOV2624350PE", "24350", "9.00", "7.50", "8.00", "9.00"),
    }
    assert (
        _intrabar_short_vol_exit(
            legs=legs,
            opt_by_symbol=calm_opts,
            current_bar=calm_bar,
            sim_ts=TS,
            entry_charges=Decimal("40.00"),
            active_sl_floor=-net_credit,
            target_inr=net_credit / 2,
            strategy_code="BULL_PUT_SPREAD",
        )
        is None
    )
