from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np

from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.brokers.base import BrokerCandle
from app.core.config import DataProvenance
from app.core.time_utils import IST
from app.greeks.bsm import bsm_price_and_greeks, compute_option_greeks, solve_implied_volatility
from app.indicators.engine import aggregate_candles, calculate_indicators, compute_rsi_wilder
from app.option_chain.analyzer import score_contract_liquidity
from app.regimes.classifier import classify_market_regime
from app.volatility.metrics import compute_expected_move, compute_iv_percentile_and_rank


def test_nse_session_aligned_candle_aggregation() -> None:
    # 09:15 IST through 09:24 IST (10 1-minute bars -> 2 5-minute bars at 09:15 & 09:20 IST)
    start_ist = datetime(2026, 11, 27, 9, 15, tzinfo=IST)
    bars = [
        BrokerCandle(
            candle_ts_utc=(start_ist + timedelta(minutes=i)).astimezone(UTC),
            open_price=Decimal(str(24500 + i)),
            high_price=Decimal(str(24505 + i)),
            low_price=Decimal(str(24495 + i)),
            close_price=Decimal(str(24502 + i)),
            volume=1000 + i * 100,
            provenance=DataProvenance.PAPER,
        )
        for i in range(10)
    ]
    bars_5m = aggregate_candles(bars, "5m")
    assert len(bars_5m) == 2
    assert bars_5m[0].open_price == Decimal("24500")
    assert bars_5m[0].close_price == Decimal("24506")
    assert bars_5m[0].high_price == Decimal("24509")
    assert bars_5m[0].volume == sum(1000 + i * 100 for i in range(5))

    bars_60m = aggregate_candles(bars, "60m")
    assert len(bars_60m) == 1
    assert bars_60m[0].candle_ts_utc.astimezone(IST).hour == 9
    assert bars_60m[0].candle_ts_utc.astimezone(IST).minute == 15


def test_rsi_wilder_and_vwap_reference() -> None:
    closes = np.array([100, 102, 101, 103, 105, 104, 106, 108, 107, 109, 111, 110, 112, 114, 116, 118], dtype=float)
    rsi = compute_rsi_wilder(closes, period=14)
    assert np.isnan(rsi[13])
    assert 65.0 < rsi[15] < 95.0


def test_bsm_put_call_parity_and_iv_solver_roundtrip() -> None:
    spot = 24500.0
    strike = 24500.0
    t_years = 14.0 / 365.0
    sigma = 0.165
    rate = 0.068

    c_price, c_delta, c_gamma, c_theta, c_vega, _ = bsm_price_and_greeks(
        spot=spot, strike=strike, t_years=t_years, volatility=sigma, option_type="CE", rate=rate
    )
    p_price, p_delta, _, _, _, _ = bsm_price_and_greeks(
        spot=spot, strike=strike, t_years=t_years, volatility=sigma, option_type="PE", rate=rate
    )

    # Put-Call Parity: C - P = S - K * exp(-rT)
    lhs = c_price - p_price
    rhs = spot - strike * np.exp(-rate * t_years)
    assert abs(lhs - rhs) < 1e-6
    assert abs((c_delta - p_delta) - 1.0) < 1e-6
    assert c_gamma > 0 and c_theta < 0 and c_vega > 0

    solved_iv, status = solve_implied_volatility(
        market_price=c_price,
        spot=spot,
        strike=strike,
        t_years=t_years,
        option_type="CE",
        rate=rate,
    )
    assert status == "VALID"
    assert solved_iv is not None
    assert abs(solved_iv - sigma) < 1e-5

    # Reject arbitrage violation below intrinsic value
    bad_iv, bad_status = solve_implied_volatility(
        market_price=10.0,
        spot=24500.0,
        strike=24000.0,
        t_years=t_years,
        option_type="CE",
        rate=rate,
    )
    assert bad_iv is None
    assert bad_status == "BELOW_NO_ARBITRAGE_BOUND"

    greeks = compute_option_greeks(
        spot_price=Decimal("24500"),
        strike_price=Decimal("24500"),
        expiry_date=datetime(2026, 12, 10, tzinfo=IST).date(),
        option_type="CE",
        market_price=Decimal(str(round(c_price, 2))),
        as_of_utc=datetime(2026, 11, 26, 10, 0, tzinfo=UTC),
    )
    assert greeks.implied_volatility is not None
    assert abs(float(greeks.implied_volatility) - 16.5) < 0.1


def test_volatility_expected_move_and_insufficient_iv_history() -> None:
    ivp, ivr, status = compute_iv_percentile_and_rank(16.0, [14.0, 15.0], min_history=20)
    assert ivp is None and ivr is None and status == "INSUFFICIENT_HISTORY"

    move_pts, move_pct = compute_expected_move(
        spot_price=Decimal("24500"), atm_iv_pct=Decimal("16.0"), time_to_expiry_years=7 / 365.0
    )
    assert move_pts is not None and move_pct is not None
    assert Decimal("450") < move_pts < Decimal("650")


def test_regime_classification_bullish_and_insufficient_data() -> None:
    short_bars = [
        BrokerCandle(
            candle_ts_utc=datetime(2026, 11, 27, 4, i, tzinfo=UTC),
            open_price=Decimal("24500"),
            high_price=Decimal("24510"),
            low_price=Decimal("24490"),
            close_price=Decimal("24505"),
            volume=10000,
        )
        for i in range(10)
    ]
    short_bundle = calculate_indicators(short_bars, "5m")
    assert classify_market_regime(short_bundle).regime == "INSUFFICIENT_DATA"

    start = datetime(2026, 11, 27, 3, 45, tzinfo=UTC)
    uptrend_bars = [
        BrokerCandle(
            candle_ts_utc=start + timedelta(minutes=5 * i),
            open_price=Decimal(str(24300 + i * 8)),
            high_price=Decimal(str(24312 + i * 8)),
            low_price=Decimal(str(24295 + i * 8)),
            close_price=Decimal(str(24308 + i * 8)),
            volume=20000 + i * 500,
        )
        for i in range(60)
    ]
    up_bundle = calculate_indicators(uptrend_bars, "5m")
    regime = classify_market_regime(up_bundle)
    assert regime.regime == "BULLISH_TREND"
    assert regime.bias == "BULLISH"


def test_payoff_calculation_spreads_and_naked_detection() -> None:
    # Bull Call Spread: Buy 24500 CE @ 150, Sell 24700 CE @ 70, qty = 75
    bull_spread = analyze_strategy_payoff(
        [
            OptionLegSpec(option_type="CE", side="BUY", strike=Decimal("24500"), premium=Decimal("150"), quantity=75),
            OptionLegSpec(option_type="CE", side="SELL", strike=Decimal("24700"), premium=Decimal("70"), quantity=75),
        ]
    )
    assert bull_spread.is_defined_risk is True
    assert bull_spread.net_debit_or_credit_inr == Decimal("6000.00")
    assert bull_spread.max_loss_inr == Decimal("6000.00")
    assert bull_spread.max_profit_inr == Decimal("9000.00")
    assert bull_spread.breakevens == [Decimal("24580.00")]

    # Naked Short Call must flag undefined risk
    naked_short = analyze_strategy_payoff(
        [OptionLegSpec(option_type="CE", side="SELL", strike=Decimal("24500"), premium=Decimal("150"), quantity=75)]
    )
    assert naked_short.is_defined_risk is False
    assert naked_short.max_loss_inr is None


def test_liquidity_scoring_warnings() -> None:
    score, warnings = score_contract_liquidity(
        bid_price=Decimal("100.00"),
        ask_price=Decimal("104.00"),
        volume=500,
        open_interest=5000,
    )
    assert score < Decimal("50.00")
    assert "LOW_OPEN_INTEREST" in warnings
    assert "LOW_VOLUME" in warnings
