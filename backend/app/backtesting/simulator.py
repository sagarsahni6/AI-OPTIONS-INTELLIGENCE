"""Event-driven backtest simulator.

Runs strategies over historical 5-minute bars with realistic fills (next-bar
execution, slippage, Indian charges, participation caps, expiry settlement)
and produces metrics, a walk-forward OOS estimate, Monte Carlo paths and
parameter-sensitivity reports. Persisted ``BacktestMetric.expectancy_inr``
feeds the Phase 3 promotion gate's strategy-expectancy stats.

BACKTEST_FIDELITY (Workstream S2)
---------------------------------
By default (``BacktestConfig.use_live_stack=True``) candidate selection runs
through the *live* selection stack — leg assembly, scoring, vetoes, EV hurdle,
IV-regime gate and FLOOR sizing — via ``app.backtesting.live_stack``; see that
module's BACKTEST_FIDELITY note for the deterministic equivalents used where
live services are unavailable point-in-time. ``enable_quant_filters=False``
selects the legacy parallel selector (kept for A/B comparison and unit tests
of fill mechanics).

Headline expectancy is reported from *stitched out-of-sample* walk-forward
folds (sequential, non-overlapping, embargo >= trade horizon); full-sample
numbers are labelled in-sample and are never the values fed to promotion
gates. Short-vol exits are evaluated intrabar against the underlying bar
high/low and modelled delta at the adverse extreme, mirroring live exit
discipline (strike-touch / delta-0.30 / 50%-credit / 2x-credit rules);
intrabar fills use adverse marks (buybacks at the bar high, sales at the bar
low), and when stop and target both trigger inside one bar the stop wins
(conservative). The delta path inside a bar is approximated by evaluating
BSM delta at the bar's adverse extreme — the exact intrabar path is unknown
from 5-minute bars.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import date, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.backtesting.charges import (
    IndianCostModelConfig,
    calculate_option_exercise_stt,
    calculate_option_trade_charges,
    calculate_trade_charges,
)
from app.backtesting.data_loader import (
    HistoricalDataset,
    HistoricalOptionBar,
    PointInTimeWindow,
    generate_synthetic_historical_dataset,
)
from app.backtesting.live_stack import atm_iv_at_bar, evaluate_live_candidate, resolve_lot_size
from app.backtesting.validation import (
    SimulatedBacktestTrade,
    compute_backtest_metrics,
    compute_deflated_sharpe_ratio,
    run_monte_carlo_resampling,
)
from app.brokers.angel_one.margin import compute_expiry_day_elm_inr
from app.brokers.base import MarginLegRequest
from app.core.config import get_settings
from app.core.time_utils import NSE_INTRADAY_SQUAREOFF, to_ist, utc_now
from app.greeks.bsm import compute_option_greeks
from app.indicators.engine import calculate_indicators
from app.models.backtest import (
    BacktestMetric,
    BacktestParameter,
    BacktestReport,
    BacktestRun,
    BacktestTrade,
)
from app.regimes.classifier import classify_market_regime
from app.risk.exit_discipline import evaluate_premium_exit_discipline
from app.risk.profit_gates import is_short_vol_strategy
from app.strategies.registry import STRATEGY_BY_CODE


@dataclass(slots=True)
class BacktestConfig:
    strategy_code: str = "LONG_CALL_MOMENTUM"
    underlying_name: str = "NIFTY"
    start_date: date = date(2026, 11, 2)
    end_date: date = date(2026, 11, 13)
    initial_capital_inr: Decimal = Decimal("50000.00")
    stop_loss_pct: Decimal = Decimal("0.22")
    target_pct: Decimal = Decimal("0.45")
    slippage_bps: Decimal = Decimal("15.0")
    max_participation_pct: Decimal = Decimal("0.10")
    trailing_sl_pct: Decimal | None = None
    holding_mode: str = "INTRADAY"
    asset_class: str = "OPTIONS"
    enable_quant_filters: bool = True
    use_config_stops: bool = False
    # S2: run candidate selection through the live stack (see live_stack.py).
    # Effective only when enable_quant_filters is True; False keeps the legacy
    # parallel selector for A/B comparison.
    use_live_stack: bool = True
    # Risk policy equivalents of the live RiskProfile. Defaults mirror the
    # live default profile exactly (0.50% risk, 40% exposure); raise risk_pct
    # to research small-account profiles (live sleeve caps still apply).
    risk_pct: Decimal = Decimal("0.50")
    max_exposure_pct: Decimal = Decimal("40.00")


def _round_to_tick(price: Decimal, tick: Decimal = Decimal("0.05")) -> Decimal:
    return ((price / tick).quantize(Decimal("1")) * tick).quantize(Decimal("0.01"))


# --- Bar timing / quote-carry / participation helpers (H5/H6/M5) ----------

STALE_QUOTE_MAX_BARS = 6  # 30 minutes of 5m bars without a quote


def _bar_duration_minutes(bars: list[Any]) -> int:
    """Bar length in minutes inferred from bar spacing (start-stamped bars)."""
    if len(bars) >= 2:
        deltas = [
            (bars[i + 1].candle_ts_utc - bars[i].candle_ts_utc).total_seconds() / 60.0
            for i in range(min(len(bars) - 1, 20))
        ]
        positive = sorted(d for d in deltas if d > 0)
        if positive:
            return max(1, int(positive[len(positive) // 2]))
    return 5


def _bar_end_ist(sim_ist: Any, bar_minutes: int) -> Any:
    """Bar END time (H5): start-stamped 5m bars end 5 minutes after start.

    Square-off/cutoff checks must use bar end — the 15:25 bar closes at
    15:30, so a start-time check against 15:30 never fires intraday.
    """
    return sim_ist + timedelta(minutes=bar_minutes)


def _participation_lots(volume: int, lot_size: int, max_participation_pct: Decimal) -> int:
    """Lots fillable under the participation cap (M5).

    Zero or insufficient volume fills nothing — no forced one-lot fill
    in contracts that did not trade.
    """
    if volume <= 0 or lot_size <= 0:
        return 0
    return int(volume * float(max_participation_pct)) // lot_size


def _missing_quote_action(
    *,
    sim_date: date,
    expiry_date: date,
    stale_bars: int,
    bar_end_time: time,
    is_last_bar: bool,
) -> str:
    """What to do when an open leg has no quote on this bar (H6).

    Pre-expiry: carry the last mark up to the staleness limit, then exit
    at the last mark (STALE_EXIT) — never settle at intrinsic early.
    On expiry day: carry until the square-off bar, then settle at the
    expiry-day close. After expiry: settle at the expiry-day close.
    """
    if sim_date > expiry_date:
        return "SETTLE"
    if sim_date == expiry_date:
        # At dataset end on expiry day the last expiry-day close is the
        # settlement price available; settle there rather than dropping
        # the open position from the record.
        if is_last_bar:
            return "SETTLE"
        return "SETTLE" if bar_end_time >= NSE_INTRADAY_SQUAREOFF else "CARRY"
    if is_last_bar:
        return "DATASET_EXIT"
    return "STALE_EXIT" if stale_bars > STALE_QUOTE_MAX_BARS else "CARRY"


def _target_fill_prices(
    legs: list[dict[str, Any]],
    favourable_prices: list[Decimal],
    favourable_mtm: Decimal,
    desired_mtm: Decimal,
) -> list[Decimal]:
    """Limit-fill prices at the target level (H11).

    Scales each leg's favourable excursion from entry by
    desired/favourable MTM (MTM is linear in leg prices), so the basket
    fills at the target level instead of at the combined per-leg best
    ticks, which never print simultaneously.
    """
    if favourable_mtm <= Decimal("0") or desired_mtm <= Decimal("0"):
        return favourable_prices
    factor = desired_mtm / favourable_mtm
    if factor >= Decimal("1"):
        return favourable_prices
    return [
        _round_to_tick(max(Decimal("0.05"), leg["entry_price"] + (fav - leg["entry_price"]) * factor))
        for leg, fav in zip(legs, favourable_prices, strict=True)
    ]


def _clone_cfg(cfg: BacktestConfig, *, stop_loss_pct: Decimal, target_pct: Decimal) -> BacktestConfig:
    return BacktestConfig(
        strategy_code=cfg.strategy_code,
        underlying_name=cfg.underlying_name,
        start_date=cfg.start_date,
        end_date=cfg.end_date,
        initial_capital_inr=cfg.initial_capital_inr,
        stop_loss_pct=stop_loss_pct,
        target_pct=target_pct,
        slippage_bps=cfg.slippage_bps,
        max_participation_pct=cfg.max_participation_pct,
        trailing_sl_pct=cfg.trailing_sl_pct,
        holding_mode=cfg.holding_mode,
        asset_class=cfg.asset_class,
        enable_quant_filters=cfg.enable_quant_filters,
        use_config_stops=cfg.use_config_stops,
        use_live_stack=cfg.use_live_stack,
        risk_pct=cfg.risk_pct,
        max_exposure_pct=cfg.max_exposure_pct,
    )


def _embargo_bars_for(cfg: BacktestConfig) -> int:
    """Embargo >= trade horizon: max holding minutes in 5m bars + exit buffer.

    Swing horizons are capped at 375 bars (5 trading days) so folds remain
    feasible on realistic dataset sizes.
    """
    spec = STRATEGY_BY_CODE.get(cfg.strategy_code.strip().upper())
    hold_mins = int(spec.max_holding_minutes) if (spec is not None and spec.max_holding_minutes) else 270
    embargo = max(12, math.ceil(hold_mins / 5) + 12)
    if cfg.holding_mode.upper() == "SWING" or cfg.strategy_code.startswith("SWING_"):
        return min(375, max(embargo, 75))
    return embargo


def _walk_forward_splits(
    n_bars: int,
    embargo_bars: int,
    *,
    max_folds: int = 3,
    min_fit_bars: int = 40,
    min_test_bars: int = 30,
) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """Sequential non-overlapping walk-forward splits: [fit][embargo][test] repeated.

    Each fold's fit window starts after the previous fold's test window ends,
    so no test bar ever appears in any fit window (stitched OOS is fully
    out-of-sample). Fit and test windows have equal length.
    """
    for n_folds in range(max_folds, 0, -1):
        block = (n_bars - n_folds * embargo_bars) // (2 * n_folds)
        if block < min_fit_bars or block < min_test_bars:
            continue
        splits: list[tuple[tuple[int, int], tuple[int, int]]] = []
        for fold_idx in range(n_folds):
            fit_start = fold_idx * (2 * block + embargo_bars)
            fit_end = fit_start + block
            test_start = fit_end + embargo_bars
            test_end = test_start + block
            if test_end > n_bars:
                break
            splits.append(((fit_start, fit_end), (test_start, test_end)))
        if splits:
            return splits
    return []


def _intrabar_short_vol_exit(
    *,
    legs: list[dict[str, Any]],
    opt_by_symbol: dict[str, HistoricalOptionBar],
    current_bar: Any,
    sim_ts: Any,
    entry_charges: Decimal,
    active_sl_floor: Decimal,
    target_inr: Decimal,
    strategy_code: str,
) -> tuple[str, list[Decimal]] | None:
    """Intrabar short-vol exit check mirroring live premium exit discipline.

    Evaluates the 2x-credit stop, strike-touch and delta-0.30 rules at the
    bar's adverse extreme (underlying high/low + adverse option marks) and
    the 50%-credit target at the favourable extreme. Stop-side triggers win
    over target triggers inside the same bar (conservative). Delta is
    modelled with BSM at the adverse extreme using the bar's timestamp —
    the exact intrabar delta path is unknowable from 5-minute bars.
    Returns (exit_reason, leg_exit_prices) or None.
    """
    adverse_prices: list[Decimal] = []
    favourable_prices: list[Decimal] = []
    adverse_mtm = Decimal("0.00")
    favourable_mtm = Decimal("0.00")
    net_credit = Decimal("0.00")
    for leg in legs:
        opt_bar = opt_by_symbol.get(leg["trading_symbol"])
        if opt_bar is None:
            return None
        qty = Decimal(leg["quantity"])
        if leg["side"] == "SELL":
            adverse = max(opt_bar.high_price, opt_bar.ask_price)
            favourable = min(opt_bar.low_price, opt_bar.bid_price)
            net_credit += leg["entry_price"] * qty
        else:
            adverse = min(opt_bar.low_price, opt_bar.bid_price)
            favourable = max(opt_bar.high_price, opt_bar.ask_price)
            net_credit -= leg["entry_price"] * qty
        adverse_prices.append(adverse)
        favourable_prices.append(favourable)
        adverse_mtm += (
            (adverse - leg["entry_price"]) if leg["side"] == "BUY" else (leg["entry_price"] - adverse)
        ) * qty
        favourable_mtm += (
            (favourable - leg["entry_price"]) if leg["side"] == "BUY" else (leg["entry_price"] - favourable)
        ) * qty

    if net_credit <= Decimal("0") and not is_short_vol_strategy(strategy_code=strategy_code):
        return None

    legs_meta = [
        {
            "side": leg["side"],
            "option_type": leg["option_type"],
            "strike_price": leg["strike_price"],
            "expiry_date": None,  # delta handled below with point-in-time TTE
            "quantity": leg["quantity"],
            "entry_price": leg["entry_price"],
            "current_price": adverse_prices[idx],
        }
        for idx, leg in enumerate(legs)
    ]
    now_ist = to_ist(sim_ts)
    adverse_net = (adverse_mtm - entry_charges).quantize(Decimal("0.01"))

    # Stop-side discipline at both underlying extremes (2x-credit stop, strike touch).
    touch_hit = False
    for extreme_spot in (current_bar.high_price, current_bar.low_price):
        reason = evaluate_premium_exit_discipline(
            strategy_code=strategy_code,
            legs_meta=legs_meta,
            spot_price=extreme_spot,
            net_pnl_inr=adverse_net,
            now_ist=now_ist,
            is_short_vol_override=True,
        )
        if reason == "2X_CREDIT_LOSS_EXIT":
            return "2X_CREDIT_LOSS_EXIT", adverse_prices
        if reason == "SHORT_STRIKE_TOUCH_EXIT":
            touch_hit = True
    if adverse_mtm <= active_sl_floor:
        return ("TRAILING_SL" if active_sl_floor >= Decimal("0.00") else "STOP_LOSS"), adverse_prices
    if touch_hit:
        return "SHORT_STRIKE_TOUCH_EXIT", adverse_prices

    # Modelled delta breach at the adverse extreme (point-in-time TTE).
    for idx, leg in enumerate(legs):
        if leg["side"] != "SELL" or leg["option_type"] not in {"CE", "PE"}:
            continue
        extreme_spot = current_bar.high_price if leg["option_type"] == "CE" else current_bar.low_price
        greeks = compute_option_greeks(
            spot_price=extreme_spot,
            strike_price=leg["strike_price"],
            expiry_date=leg["expiry_date"],
            option_type=leg["option_type"],
            market_price=max(Decimal("0.05"), adverse_prices[idx]),
            as_of_utc=sim_ts,
        )
        if abs(greeks.delta) > Decimal("0.30"):
            return "SHORT_LEG_DELTA_BREACH_EXIT", adverse_prices

    # Target-side discipline: the favourable extreme only triggers; fills
    # execute at the target level (limit semantics, H11), not at the
    # combined per-leg best ticks.
    favourable_net = (favourable_mtm - entry_charges).quantize(Decimal("0.01"))
    reason = evaluate_premium_exit_discipline(
        strategy_code=strategy_code,
        legs_meta=legs_meta,
        spot_price=current_bar.close_price,
        net_pnl_inr=favourable_net,
        now_ist=now_ist,
        is_short_vol_override=True,
    )
    if reason == "CREDIT_50PCT_PROFIT_EXIT":
        # Discipline triggers on net PnL (MTM - entry charges) >= 50% of
        # credit, so the gross MTM fill level is 50% credit + entry charges.
        desired_mtm = (net_credit * Decimal("0.50") + entry_charges).quantize(Decimal("0.01"))
        return "CREDIT_50PCT_PROFIT_EXIT", _target_fill_prices(
            legs, favourable_prices, favourable_mtm, desired_mtm
        )
    if favourable_mtm >= target_inr:
        return "TARGET_HIT", _target_fill_prices(legs, favourable_prices, favourable_mtm, target_inr)
    return None


def _max_oi_strike_idx(
    opts: list[tuple[Decimal, HistoricalOptionBar]],
    spot: Decimal,
    *,
    above_spot: bool,
) -> int | None:
    best_idx: int | None = None
    best_oi = -1
    for idx, (strike, bar) in enumerate(opts):
        if above_spot and strike <= spot:
            continue
        if (not above_spot) and strike >= spot:
            continue
        if bar.open_interest > best_oi:
            best_oi = bar.open_interest
            best_idx = idx
    return best_idx


def _estimate_max_pain_strike(visible_opts: list[HistoricalOptionBar]) -> Decimal | None:
    strikes = sorted({o.strike_price for o in visible_opts})
    if not strikes:
        return None
    best_strike: Decimal | None = None
    min_pain: Decimal | None = None
    for candidate in strikes:
        pain = Decimal("0.00")
        for opt in visible_opts:
            oi = Decimal(max(0, opt.open_interest))
            if oi <= 0:
                continue
            intrinsic = (
                max(Decimal("0.00"), candidate - opt.strike_price)
                if opt.option_type == "CE"
                else max(Decimal("0.00"), opt.strike_price - candidate)
            )
            pain += intrinsic * oi
        if min_pain is None or pain < min_pain:
            min_pain = pain
            best_strike = candidate
    return best_strike


def _select_legs_for_strategy(
    *,
    strategy_code: str,
    regime_name: str,
    spot: Decimal,
    visible_opts: list[HistoricalOptionBar],
    indicators: Any | None = None,
    enable_quant_filters: bool = True,
    sim_ist: Any | None = None,
) -> list[tuple[str, HistoricalOptionBar]]:
    """Select option legs cleanly across single-leg and multi-leg defined-risk strategies."""
    # Prefer near-expiry contracts for intraday/standard setups; far expiry used for calendars
    exps = sorted({o.expiry_date for o in visible_opts})
    near_opts = [o for o in visible_opts if o.expiry_date == exps[0]] if exps else list(visible_opts)
    ces = sorted({o.strike_price: o for o in near_opts if o.option_type == "CE"}.items())
    pes = sorted({o.strike_price: o for o in near_opts if o.option_type == "PE"}.items())
    if not ces or not pes:
        return []

    ce_atm_idx = min(range(len(ces)), key=lambda idx: abs(ces[idx][0] - spot))
    pe_atm_idx = min(range(len(pes)), key=lambda idx: abs(pes[idx][0] - spot))

    st_dir = (
        getattr(indicators, "supertrend_direction", "UNAVAILABLE")
        if indicators is not None
        else "UNAVAILABLE"
    )
    adx_val = float(indicators.adx_14) if (indicators is not None and indicators.adx_14 is not None) else 20.0
    rsi_val = float(indicators.rsi_14) if (indicators is not None and indicators.rsi_14 is not None) else 50.0
    pdi_val = (
        float(indicators.plus_di_14)
        if (indicators is not None and getattr(indicators, "plus_di_14", None) is not None)
        else None
    )
    mdi_val = (
        float(indicators.minus_di_14)
        if (indicators is not None and getattr(indicators, "minus_di_14", None) is not None)
        else None
    )
    macd_h = (
        float(indicators.macd_histogram)
        if (indicators is not None and indicators.macd_histogram is not None)
        else None
    )
    vol_ratio = (
        float(indicators.volume_ratio)
        if (indicators is not None and indicators.volume_ratio is not None)
        else 1.0
    )
    vwap_ref = (indicators.vwap or indicators.ema_20) if indicators is not None else None
    vwap_up = getattr(indicators, "vwap_upper_1sd", None) if indicators is not None else None
    vwap_dn = getattr(indicators, "vwap_lower_1sd", None) if indicators is not None else None
    ema20_ref = indicators.ema_20 if indicators is not None else None
    bb_up = indicators.bb_upper if indicators is not None else None
    bb_low = indicators.bb_lower if indicators is not None else None

    apply_filters = enable_quant_filters and indicators is not None
    vwap_cross_12 = int(getattr(indicators, "vwap_cross_count_12", 0) or 0) if indicators is not None else 0
    chop_raw = getattr(indicators, "choppiness_index", None) if indicators is not None else None
    chop_val = float(chop_raw) if chop_raw is not None else None
    is_chop_blocked = bool(
        apply_filters
        and (
            (vwap_cross_12 >= 3 and adx_val < 24.0)
            or (chop_val is not None and chop_val >= 61.8 and adx_val < 22.0)
        )
    )
    is_midday_chop = bool(
        apply_filters
        and (is_chop_blocked or (sim_ist is not None and time(11, 45) <= sim_ist.time() < time(13, 15)))
    )
    di_bull = pdi_val is None or mdi_val is None or pdi_val >= mdi_val
    di_bear = pdi_val is None or mdi_val is None or mdi_val >= pdi_val
    bull_ok = (not apply_filters) or (st_dir != "BEARISH" and di_bull and (macd_h is None or macd_h >= -1.0))
    bear_ok = (not apply_filters) or (st_dir != "BULLISH" and di_bear and (macd_h is None or macd_h <= 1.0))
    ema_dist_pct = (
        abs(spot - ema20_ref) / max(Decimal("1"), spot) if ema20_ref is not None else Decimal("0.00")
    )
    not_chasing_ema = (not apply_filters) or ema20_ref is None or ema_dist_pct <= Decimal("0.012")
    not_stretched_up = (not apply_filters) or vwap_up is None or spot <= vwap_up * Decimal("1.002")
    not_stretched_dn = (not apply_filters) or vwap_dn is None or spot >= vwap_dn * Decimal("0.998")

    if strategy_code == "LONG_CALL_MOMENTUM" and regime_name == "BULLISH_TREND":
        if apply_filters and (
            is_midday_chop or adx_val < 19.0 or not (52.0 <= rsi_val <= 76.0) or not not_stretched_up
        ):
            return []
        return [("BUY", ces[ce_atm_idx][1])] if (bull_ok and not_chasing_ema) else []
    if strategy_code == "LONG_PUT_MOMENTUM" and regime_name == "BEARISH_TREND":
        if apply_filters and (
            is_midday_chop or adx_val < 19.0 or not (24.0 <= rsi_val <= 48.0) or not not_stretched_dn
        ):
            return []
        return [("BUY", pes[pe_atm_idx][1])] if (bear_ok and not_chasing_ema) else []
    if strategy_code == "VWAP_CPR_PULLBACK" and regime_name in {"BULLISH_TREND", "BEARISH_TREND"}:
        if apply_filters and (
            is_midday_chop
            or adx_val < 19.0
            or (ema20_ref is not None and ema_dist_pct > Decimal("0.0085"))
        ):
            return []
        if (
            regime_name == "BULLISH_TREND"
            and bull_ok
            and (not apply_filters or (50.0 <= rsi_val <= 74.0))
            and not_stretched_up
        ):
            if (not apply_filters) or vwap_ref is None or spot >= vwap_ref * Decimal("0.997"):
                return [("BUY", ces[max(0, ce_atm_idx - 1)][1])]
        if (
            regime_name == "BEARISH_TREND"
            and bear_ok
            and (not apply_filters or (26.0 <= rsi_val <= 50.0))
            and not_stretched_dn
        ):
            if (not apply_filters) or vwap_ref is None or spot <= vwap_ref * Decimal("1.003"):
                return [("BUY", pes[min(len(pes) - 1, pe_atm_idx + 1)][1])]
        return []
    if strategy_code == "GAMMA_SQUEEZE_MOMENTUM" and regime_name in {
        "BULLISH_TREND",
        "BEARISH_TREND",
        "HIGH_VOLATILITY",
    }:
        if apply_filters and (is_midday_chop or vol_ratio < 1.05 or adx_val < 19.0):
            return []
        if regime_name == "BULLISH_TREND" or (regime_name == "HIGH_VOLATILITY" and st_dir == "BULLISH"):
            return [("BUY", ces[ce_atm_idx][1])] if bull_ok else []
        if regime_name == "BEARISH_TREND" or (regime_name == "HIGH_VOLATILITY" and st_dir == "BEARISH"):
            return [("BUY", pes[pe_atm_idx][1])] if bear_ok else []
        return []
    if strategy_code == "EXPIRY_GAMMA_BLAST" and exps:
        dte_days = max(0, (exps[0] - sim_ist.date()).days) if sim_ist is not None else 0
        if dte_days > 2:
            return []
        if apply_filters and sim_ist is not None:
            t_bar = sim_ist.time()
            in_after = time(12, 30) <= t_bar <= time(14, 45)
            in_open = dte_days == 0 and time(9, 20) <= t_bar <= time(10, 30)
            if not (in_after or in_open):
                return []
            exempt_chop = dte_days <= 1 and in_after
            if is_midday_chop and not exempt_chop:
                return []
            if vol_ratio < 1.25:
                return []

        eff_dir: str | None = None
        if regime_name == "BULLISH_TREND" or (
            regime_name in {"HIGH_VOLATILITY", "SIDEWAYS_RANGE"} and st_dir == "BULLISH"
        ):
            eff_dir = "BULLISH"
        elif regime_name == "BEARISH_TREND" or (
            regime_name in {"HIGH_VOLATILITY", "SIDEWAYS_RANGE"} and st_dir == "BEARISH"
        ):
            eff_dir = "BEARISH"
        if eff_dir is None:
            return []

        acc_count = 0
        mp_k = _estimate_max_pain_strike(near_opts)
        if mp_k is not None and (
            (eff_dir == "BULLISH" and spot > mp_k) or (eff_dir == "BEARISH" and spot < mp_k)
        ):
            acc_count += 1
        call_wall_idx = _max_oi_strike_idx(ces, spot, above_spot=True)
        put_wall_idx = _max_oi_strike_idx(pes, spot, above_spot=False)
        if (
            eff_dir == "BULLISH" and call_wall_idx is not None and ces[call_wall_idx][0] <= spot * Decimal("1.008")
        ) or (
            eff_dir == "BEARISH" and put_wall_idx is not None and pes[put_wall_idx][0] >= spot * Decimal("0.992")
        ):
            acc_count += 1
        cpr_w = (getattr(indicators, "cpr", None) or {}) if indicators is not None else {}
        cpr_w_val = float(cpr_w["cpr_width_pct"]) if cpr_w.get("cpr_width_pct") is not None else None
        bb_w_val = (
            float((bb_up - bb_low) / max(Decimal("1"), spot) * Decimal("100"))
            if (bb_up is not None and bb_low is not None)
            else None
        )
        if (cpr_w_val is not None and cpr_w_val <= 0.45) or (bb_w_val is not None and bb_w_val <= 0.85):
            acc_count += 1
        if apply_filters and acc_count < 2:
            return []

        if eff_dir == "BULLISH" and bull_ok:
            pick_idx = min(len(ces) - 1, ce_atm_idx + 1) if len(ces) > 1 else ce_atm_idx
            return [("BUY", ces[pick_idx][1])]
        if eff_dir == "BEARISH" and bear_ok:
            pick_idx = max(0, pe_atm_idx - 1) if len(pes) > 1 else pe_atm_idx
            return [("BUY", pes[pick_idx][1])]
        return []
    if strategy_code in {"VWAP_BREAKOUT_SCALP", "ORB_GAMMA_SCALP"} and regime_name in {
        "BULLISH_TREND",
        "BEARISH_TREND",
    }:
        if apply_filters and (is_midday_chop or vol_ratio < 0.85 or adx_val < 18.0):
            return []
        if regime_name == "BULLISH_TREND" and bull_ok and not_stretched_up:
            return [("BUY", ces[ce_atm_idx][1])]
        if regime_name == "BEARISH_TREND" and bear_ok and not_stretched_dn:
            return [("BUY", pes[pe_atm_idx][1])]
        return []
    if strategy_code == "LOW_IV_BB_SQUEEZE_STRADDLE" and regime_name in {
        "SIDEWAYS_RANGE",
        "HIGH_VOLATILITY",
    }:
        if apply_filters:
            if adx_val > 24.0:
                return []
            if bb_up is not None and bb_low is not None:
                bb_w = (bb_up - bb_low) / max(Decimal("1"), spot)
                if bb_w > Decimal("0.018"):
                    return []
        return [("BUY", ces[ce_atm_idx][1]), ("BUY", pes[pe_atm_idx][1])]
    if strategy_code in {"BULL_CALL_SPREAD", "SWING_BULL_CALL_SPREAD"} and regime_name == "BULLISH_TREND":
        if bull_ok and ce_atm_idx + 2 < len(ces) and (not apply_filters or (rsi_val >= 48.0 and not is_midday_chop)):
            return [("BUY", ces[ce_atm_idx][1]), ("SELL", ces[ce_atm_idx + 2][1])]
    if strategy_code in {"BEAR_PUT_SPREAD", "SWING_BEAR_PUT_SPREAD"} and regime_name == "BEARISH_TREND":
        if bear_ok and pe_atm_idx - 2 >= 0 and (not apply_filters or (rsi_val <= 52.0 and not is_midday_chop)):
            return [("BUY", pes[pe_atm_idx][1]), ("SELL", pes[pe_atm_idx - 2][1])]
    if strategy_code == "OI_WALL_CREDIT_SPREAD":
        if apply_filters and regime_name == "SIDEWAYS_RANGE" and adx_val > 24.0:
            return []
        # Avoid 0-DTE pin/penny distortion by rotating to next expiry when on expiry day
        active_opts = near_opts
        if exps and sim_ist is not None and sim_ist.date() == exps[0] and len(exps) >= 2:
            active_opts = [o for o in visible_opts if o.expiry_date == exps[1]] or near_opts
        o_ces = sorted({o.strike_price: o for o in active_opts if o.option_type == "CE"}.items())
        o_pes = sorted({o.strike_price: o for o in active_opts if o.option_type == "PE"}.items())
        if o_ces and o_pes:
            o_ce_atm = min(range(len(o_ces)), key=lambda idx: abs(o_ces[idx][0] - spot))
            o_pe_atm = min(range(len(o_pes)), key=lambda idx: abs(o_pes[idx][0] - spot))
            if regime_name in {"BULLISH_TREND", "SIDEWAYS_RANGE"} and bull_ok:
                wall_idx = _max_oi_strike_idx(o_pes, spot, above_spot=False)
                short_idx = min(max(2, wall_idx if wall_idx is not None else o_pe_atm - 3), max(2, o_pe_atm - 2))
                long_idx = max(0, short_idx - 2)
                if 0 <= long_idx < short_idx < len(o_pes):
                    return [("SELL", o_pes[short_idx][1]), ("BUY", o_pes[long_idx][1])]
            elif regime_name == "BEARISH_TREND" and bear_ok:
                wall_idx = _max_oi_strike_idx(o_ces, spot, above_spot=True)
                short_idx = max(
                    min(len(o_ces) - 3, wall_idx if wall_idx is not None else o_ce_atm + 3),
                    min(len(o_ces) - 3, o_ce_atm + 2),
                )
                long_idx = min(len(o_ces) - 1, short_idx + 2)
                if 0 <= short_idx < long_idx < len(o_ces):
                    return [("SELL", o_ces[short_idx][1]), ("BUY", o_ces[long_idx][1])]
        return []
    if (
        strategy_code == "BULL_PUT_SPREAD"
        and regime_name in {"BULLISH_TREND", "SIDEWAYS_RANGE"}
        and pe_atm_idx - 4 >= 0
        and bull_ok
    ):
        if apply_filters and regime_name == "SIDEWAYS_RANGE" and adx_val > 26.0:
            return []
        return [("SELL", pes[pe_atm_idx - 2][1]), ("BUY", pes[pe_atm_idx - 4][1])]
    if (
        strategy_code == "BEAR_CALL_SPREAD"
        and regime_name in {"BEARISH_TREND", "SIDEWAYS_RANGE"}
        and ce_atm_idx + 4 < len(ces)
        and bear_ok
    ):
        if apply_filters and regime_name == "SIDEWAYS_RANGE" and adx_val > 26.0:
            return []
        return [("SELL", ces[ce_atm_idx + 2][1]), ("BUY", ces[ce_atm_idx + 4][1])]
    if (
        strategy_code in {"IRON_CONDOR", "SWING_THETA_CONDOR", "DEFINED_RISK_STRANGLE"}
        and regime_name in {"SIDEWAYS_RANGE", "HIGH_VOLATILITY"}
    ):
        if apply_filters and (
            adx_val > 23.0
            or (sim_ist is not None and not (time(9, 55) <= sim_ist.time() < time(13, 30)))
        ):
            return []
        active_opts = near_opts
        if exps and sim_ist is not None and sim_ist.date() == exps[0] and len(exps) >= 2:
            active_opts = [o for o in visible_opts if o.expiry_date == exps[1]] or near_opts
        c_ces = sorted({o.strike_price: o for o in active_opts if o.option_type == "CE"}.items())
        c_pes = sorted({o.strike_price: o for o in active_opts if o.option_type == "PE"}.items())
        if c_ces and c_pes:
            c_ce_atm = min(range(len(c_ces)), key=lambda idx: abs(c_ces[idx][0] - spot))
            c_pe_atm = min(range(len(c_pes)), key=lambda idx: abs(c_pes[idx][0] - spot))
            off = 2
            if c_pe_atm - (off + 2) >= 0 and c_ce_atm + (off + 2) < len(c_ces):
                return [
                    ("SELL", c_pes[c_pe_atm - off][1]),
                    ("BUY", c_pes[c_pe_atm - (off + 2)][1]),
                    ("SELL", c_ces[c_ce_atm + off][1]),
                    ("BUY", c_ces[c_ce_atm + (off + 2)][1]),
                ]
    if (
        strategy_code in {"MAX_PAIN_IRON_FLY", "EXPIRY_ZERO_DTE_DECAY"}
        and regime_name in (
            {"SIDEWAYS_RANGE", "BULLISH_TREND", "BEARISH_TREND"}
            if strategy_code == "EXPIRY_ZERO_DTE_DECAY"
            else {"SIDEWAYS_RANGE"}
        )
    ):
        if apply_filters and (
            adx_val > (26.0 if strategy_code == "EXPIRY_ZERO_DTE_DECAY" else 23.0)
            or (sim_ist is not None and not (time(9, 55) <= sim_ist.time() < time(13, 30)))
        ):
            return []
        active_opts = near_opts
        if exps and sim_ist is not None and sim_ist.date() == exps[0] and len(exps) >= 2:
            active_opts = [o for o in visible_opts if o.expiry_date == exps[1]] or near_opts
        f_ces = sorted({o.strike_price: o for o in active_opts if o.option_type == "CE"}.items())
        f_pes = sorted({o.strike_price: o for o in active_opts if o.option_type == "PE"}.items())
        if f_ces and f_pes:
            mp_k = _estimate_max_pain_strike(active_opts)
            anchor = mp_k if (mp_k is not None and abs(mp_k - spot) <= spot * Decimal("0.01")) else spot
            c_ce = min(range(len(f_ces)), key=lambda i: abs(f_ces[i][0] - anchor))
            c_pe = min(range(len(f_pes)), key=lambda i: abs(f_pes[i][0] - anchor))
            if c_pe - 3 >= 0 and c_ce + 3 < len(f_ces):
                return [
                    ("SELL", f_pes[c_pe][1]),
                    ("SELL", f_ces[c_ce][1]),
                    ("BUY", f_pes[c_pe - 3][1]),
                    ("BUY", f_ces[c_ce + 3][1]),
                ]
    if strategy_code == "CALENDAR_IV_TERM_SPREAD":
        if len(exps) >= 2:
            near_ce = [o for o in visible_opts if o.expiry_date == exps[0] and o.option_type == "CE"]
            far_ce = [o for o in visible_opts if o.expiry_date == exps[-1] and o.option_type == "CE"]
            if near_ce and far_ce:
                n_atm = min(near_ce, key=lambda o: abs(o.strike_price - spot))
                f_atm = min(far_ce, key=lambda o: abs(o.strike_price - n_atm.strike_price))
                if f_atm.strike_price == n_atm.strike_price and f_atm.ask_price > n_atm.bid_price + Decimal("5.00"):
                    return [("SELL", n_atm), ("BUY", f_atm)]
        return []
    if strategy_code == "PAIR_RELATIVE_STRENGTH_SPREAD" and regime_name in {
        "BULLISH_TREND",
        "BEARISH_TREND",
    }:
        if regime_name == "BULLISH_TREND" and bull_ok and ce_atm_idx + 2 < len(ces):
            return [("BUY", ces[ce_atm_idx][1]), ("SELL", ces[ce_atm_idx + 2][1])]
        if regime_name == "BEARISH_TREND" and bear_ok and pe_atm_idx - 2 >= 0:
            return [("BUY", pes[pe_atm_idx][1]), ("SELL", pes[pe_atm_idx - 2][1])]
    if (
        strategy_code == "IRON_BUTTERFLY"
        and regime_name == "SIDEWAYS_RANGE"
        and pe_atm_idx - 3 >= 0
        and ce_atm_idx + 3 < len(ces)
    ):
        if apply_filters and adx_val > 24.0:
            return []
        return [
            ("SELL", pes[pe_atm_idx][1]),
            ("SELL", ces[ce_atm_idx][1]),
            ("BUY", pes[pe_atm_idx - 3][1]),
            ("BUY", ces[ce_atm_idx + 3][1]),
        ]
    if strategy_code == "BROKEN_WING_BUTTERFLY" and regime_name in {
        "BULLISH_TREND",
        "BEARISH_TREND",
        "HIGH_VOLATILITY",
    }:
        if apply_filters and adx_val < 22.0:
            return []
        if regime_name == "BEARISH_TREND" and bear_ok and ce_atm_idx + 4 < len(ces):
            return [
                ("BUY", ces[ce_atm_idx + 1][1]),
                ("SELL", ces[ce_atm_idx + 2][1]),
                ("SELL", ces[ce_atm_idx + 2][1]),
                ("BUY", ces[ce_atm_idx + 4][1]),
            ]
        if pe_atm_idx - 4 >= 0 and (regime_name != "BEARISH_TREND" and bull_ok):
            return [
                ("BUY", pes[pe_atm_idx - 1][1]),
                ("SELL", pes[pe_atm_idx - 2][1]),
                ("SELL", pes[pe_atm_idx - 2][1]),
                ("BUY", pes[pe_atm_idx - 4][1]),
            ]
        return []
    if strategy_code == "SKEWED_IV_CREDIT_SPREAD" and regime_name in {
        "SIDEWAYS_RANGE",
        "HIGH_VOLATILITY",
        "BULLISH_TREND",
        "BEARISH_TREND",
    }:
        if apply_filters and adx_val > 25.0:
            return []
        pe_otm = pes[max(0, pe_atm_idx - 2)][1]
        ce_otm = ces[min(len(ces) - 1, ce_atm_idx + 2)][1]
        pe_iv = float(getattr(pe_otm, "implied_volatility", 0) or 0)
        ce_iv = float(getattr(ce_otm, "implied_volatility", 0) or 0)
        prefer_put_skew = (pe_iv >= ce_iv and pe_iv > 0) or regime_name == "BULLISH_TREND"
        if prefer_put_skew and bull_ok and pe_atm_idx - 4 >= 0:
            return [("SELL", pes[pe_atm_idx - 2][1]), ("BUY", pes[pe_atm_idx - 4][1])]
        if bear_ok and ce_atm_idx + 4 < len(ces):
            return [("SELL", ces[ce_atm_idx + 2][1]), ("BUY", ces[ce_atm_idx + 4][1])]
        return []
    if strategy_code == "MEAN_REVERSION_VWAP_CONDOR" and regime_name in {"SIDEWAYS_RANGE", "HIGH_VOLATILITY"}:
        if apply_filters and adx_val > 22.0:
            return []
        active_opts = near_opts
        if exps and sim_ist is not None and sim_ist.date() == exps[0] and len(exps) >= 2:
            active_opts = [o for o in visible_opts if o.expiry_date == exps[1]] or near_opts
        m_ces = sorted({o.strike_price: o for o in active_opts if o.option_type == "CE"}.items())
        m_pes = sorted({o.strike_price: o for o in active_opts if o.option_type == "PE"}.items())
        if m_ces and m_pes:
            m_ce_atm = min(range(len(m_ces)), key=lambda idx: abs(m_ces[idx][0] - spot))
            m_pe_atm = min(range(len(m_pes)), key=lambda idx: abs(m_pes[idx][0] - spot))
            if m_pe_atm - 4 >= 0 and m_ce_atm + 4 < len(m_ces):
                return [
                    ("SELL", m_pes[m_pe_atm - 2][1]),
                    ("BUY", m_pes[m_pe_atm - 4][1]),
                    ("SELL", m_ces[m_ce_atm + 2][1]),
                    ("BUY", m_ces[m_ce_atm + 4][1]),
                ]
    return []


class EventDrivenBacktester:
    """Point-in-time event-driven options backtesting engine preventing look-ahead bias."""

    def __init__(self, cost_config: IndianCostModelConfig | None = None) -> None:
        self.cost_config = cost_config or IndianCostModelConfig()

    def _simulate_bars(
        self,
        dataset: HistoricalDataset,
        cfg: BacktestConfig,
        bars_subset: list[Any],
        *,
        pit: PointInTimeWindow | None = None,
        signals_cache: dict[Any, tuple[Any, Any]] | None = None,
        cache_prefix_bars: bool = False,
        mtm_points_out: list[dict[str, Any]] | None = None,
        live_diag_out: dict[str, Any] | None = None,
        strikes_cache: dict[Any, Any] | None = None,
        context_cache: dict[Any, Any] | None = None,
        surface_cache: dict[Any, Any] | None = None,
        iv_cache: dict[Any, Any] | None = None,
    ) -> list[SimulatedBacktestTrade]:
        pit = pit or PointInTimeWindow(dataset)
        if len(bars_subset) < 25:
            return []

        def _get_signal(bar_idx: int, bar_ts: Any, hist_window: list[Any]) -> tuple[Any, Any]:
            can_use_cache = cache_prefix_bars or bar_idx >= 60
            if can_use_cache and signals_cache is not None and bar_ts in signals_cache:
                return signals_cache[bar_ts]
            ind_val = calculate_indicators(hist_window, timeframe="5m")
            reg_val = classify_market_regime(ind_val)
            if can_use_cache and signals_cache is not None:
                signals_cache[bar_ts] = (ind_val, reg_val)
            return ind_val, reg_val

        open_pos: dict[str, Any] | None = None
        pending_entry: dict[str, Any] | None = None
        cooldown_remaining = 0
        trades: list[SimulatedBacktestTrade] = []
        realized_equity = cfg.initial_capital_inr
        is_swing_mode = (
            cfg.holding_mode.upper() == "SWING"
            or cfg.strategy_code.startswith("SWING_")
            or (cfg.strategy_code == "EQUITY_MOMENTUM")
        )
        is_linear_asset = cfg.strategy_code in {"FUTURES_MOMENTUM", "EQUITY_MOMENTUM"} or (
            cfg.asset_class.upper() in {"FUTURES", "EQUITY"}
        )
        # S2: live selection stack for options strategies (legacy selector kept
        # behind use_live_stack=False / enable_quant_filters=False).
        live_mode = cfg.use_live_stack and cfg.enable_quant_filters and not is_linear_asset
        iv_history: list[tuple[Any, Decimal]] = []
        entry_cutoff_ist = time(15, 5) if is_swing_mode else time(14, 0)
        bar_minutes = _bar_duration_minutes(bars_subset)
        # Last underlying close seen per IST date: the expiry-day entry is
        # the settlement price for post-expiry settlement (H6).
        close_by_date: dict[date, Decimal] = {}

        def _settlement_spot(expiry: date, fallback: Decimal) -> Decimal:
            if expiry in close_by_date:
                return close_by_date[expiry]
            prior = [d for d in close_by_date if d <= expiry]
            return close_by_date[max(prior)] if prior else fallback

        def _compute_unrealized(bar_ref: Any, opts_map: dict[str, HistoricalOptionBar]) -> Decimal:
            if open_pos is None:
                return Decimal("0.00")
            if open_pos.get("linear_asset"):
                qty_u = Decimal(int(open_pos["quantity"]))
                px_u: Decimal = bar_ref.close_price
                entry_disp_px: Decimal = open_pos["entry_display_px"]
                if open_pos["side"] == "BUY":
                    return ((px_u - entry_disp_px) * qty_u).quantize(Decimal("0.01"))
                return ((entry_disp_px - px_u) * qty_u).quantize(Decimal("0.01"))
            pnl_u: Decimal = -open_pos["entry_charges"]
            for leg in open_pos["legs"]:
                ob = opts_map.get(leg["trading_symbol"])
                mark = (
                    (ob.bid_price if leg["side"] == "BUY" else ob.ask_price)
                    if ob is not None
                    else leg.get("last_px", leg["entry_price"])
                )
                diff = (mark - leg["entry_price"]) if leg["side"] == "BUY" else (leg["entry_price"] - mark)
                pnl_u += diff * Decimal(leg["quantity"])
            return pnl_u.quantize(Decimal("0.01"))

        def _record_mtm(bar_ref: Any, bar_ts_ref: Any, opts_map: dict[str, HistoricalOptionBar]) -> None:
            if mtm_points_out is None:
                return
            unrealized = _compute_unrealized(bar_ref, opts_map)
            mtm_eq = (realized_equity + unrealized).quantize(Decimal("0.01"))
            mtm_points_out.append(
                {
                    "ts_utc": bar_ts_ref.isoformat(),
                    "realized_equity_inr": realized_equity.quantize(Decimal("0.01")),
                    "unrealized_pnl_inr": unrealized,
                    "equity_inr": mtm_eq,
                    "trade_count": len(trades),
                }
            )

        for idx in range(20, len(bars_subset)):
            if cooldown_remaining > 0 and open_pos is None and pending_entry is None:
                cooldown_remaining -= 1
            current_bar = bars_subset[idx]
            sim_ts = current_bar.candle_ts_utc
            sim_ist = to_ist(sim_ts)
            sim_end_ist = _bar_end_ist(sim_ist, bar_minutes)
            bar_end_time = sim_end_ist.time()
            close_by_date[sim_ist.date()] = current_bar.close_price

            hist_slice = bars_subset[max(0, idx - 60) : idx + 1]
            visible_opts = pit.visible_option_contracts(sim_ts)
            opt_by_symbol = {o.trading_symbol: o for o in visible_opts}
            opt_by_key = {(o.option_type, o.strike_price, o.expiry_date): o for o in visible_opts}
            if live_mode and visible_opts:
                if iv_cache is not None and sim_ts in iv_cache:
                    iv_now = iv_cache[sim_ts]
                else:
                    iv_now = atm_iv_at_bar(visible_opts, spot=current_bar.close_price, as_of_utc=sim_ts)
                    if iv_cache is not None:
                        iv_cache[sim_ts] = iv_now
                if iv_now is not None:
                    iv_history.append((sim_ts, iv_now))

            # 0. Next-bar fill execution (signal emitted at bar t close fills at bar t+1 open/quote)
            if pending_entry is not None and open_pos is None:
                pend = pending_entry
                pending_entry = None
                allow_fill_now = is_swing_mode or sim_ist.time() < NSE_INTRADAY_SQUAREOFF
                if allow_fill_now:
                    if pend.get("linear_asset"):
                        side_l = str(pend["side"])
                        fill_open = current_bar.open_price
                        atr = pend["atr"]
                        stop_d = max(Decimal("1.00"), _round_to_tick(atr * Decimal("1.5")))
                        tgt_d = max(Decimal("1.50"), _round_to_tick(atr * Decimal("2.6")))
                        slip_pts = _round_to_tick(fill_open * (cfg.slippage_bps / Decimal("10000")))
                        entry_l = (
                            (fill_open + slip_pts)
                            if side_l == "BUY"
                            else max(Decimal("0.05"), fill_open - slip_pts)
                        )
                        lot_sz = int(pend["lot_size"])
                        budget = cfg.initial_capital_inr * Decimal("0.01")
                        lots_l = max(1, min(10, math.floor(float(budget) / max(1.0, float(stop_d * Decimal(lot_sz))))))
                        qty_l = lots_l * lot_sz
                        asset_tag = str(pend["asset_tag"])
                        entry_chg = calculate_trade_charges(
                            side=side_l,
                            price=entry_l,
                            quantity=qty_l,
                            asset_class=asset_tag,
                            config=self.cost_config,
                        ).total_charges_inr
                        open_pos = {
                            "linear_asset": True,
                            "label": str(pend["label"]),
                            "side": side_l,
                            "quantity": qty_l,
                            "signal_ts": pend["signal_ts"],
                            "entry_ts": sim_ts,
                            "entry_display_px": entry_l,
                            "sl_price": max(Decimal("0.05"), entry_l - stop_d if side_l == "BUY" else entry_l + stop_d),
                            "target_price": max(
                                Decimal("0.05"), entry_l + tgt_d if side_l == "BUY" else entry_l - tgt_d
                            ),
                            "entry_charges": entry_chg,
                            "entry_slippage": slip_pts * Decimal(qty_l),
                            "elm_margin_inr": Decimal("0.00"),
                            "margin_required_inr": (entry_l * Decimal(qty_l) * Decimal("0.20")).quantize(
                                Decimal("0.01")
                            ),
                            "market_regime": str(pend["market_regime"]),
                            "bars_held": 0,
                            "lots": lots_l,
                            "max_loss_per_lot_inr": (stop_d * Decimal(lot_sz) + entry_chg / Decimal(lots_l)).quantize(
                                Decimal("0.01")
                            ),
                        }
                    else:
                        planned_legs: list[tuple[str, HistoricalOptionBar]] = pend["picked_legs"]
                        resolved_next: list[tuple[str, HistoricalOptionBar]] = []
                        missing_leg = False
                        for side_p, opt_p in planned_legs:
                            nxt = opt_by_symbol.get(opt_p.trading_symbol) or opt_by_key.get(
                                (opt_p.option_type, opt_p.strike_price, opt_p.expiry_date)
                            )
                            if nxt is None:
                                missing_leg = True
                                break
                            resolved_next.append((side_p, nxt))

                        if resolved_next and not missing_leg:
                            lot_sz = resolved_next[0][1].lot_size
                            # M5: zero/insufficient volume fills nothing.
                            min_part_lots = min(
                                _participation_lots(opt.volume, opt.lot_size, cfg.max_participation_pct)
                                for _, opt in resolved_next
                            )
                            # 2D-H7: recorded-data entry fills require genuine
                            # two-sided quotes on every leg. Synthetic datasets
                            # (already excluded from baselines) fill on their
                            # model quotes for verification purposes.
                            quotes_ok = dataset.is_synthetic or all(
                                opt.has_two_sided_quote for _, opt in resolved_next
                            )
                            # Reconstruct next-bar opening bid/ask quotes for honest sizing & fill simulation
                            leg_open_quotes: list[tuple[str, HistoricalOptionBar, Decimal, Decimal]] = []
                            for side_r, opt_r in resolved_next:
                                half_sp = max(Decimal("0.00"), (opt_r.ask_price - opt_r.bid_price) / Decimal("2"))
                                open_mid = (
                                    opt_r.open_price
                                    if opt_r.open_price > Decimal("0")
                                    else (opt_r.bid_price + opt_r.ask_price) / Decimal("2")
                                )
                                open_bid = max(Decimal("0.05"), _round_to_tick(open_mid - half_sp))
                                open_ask = max(open_bid, _round_to_tick(open_mid + half_sp))
                                leg_open_quotes.append((side_r, opt_r, open_bid, open_ask))

                            if pend.get("live_lots"):
                                # Live FLOOR sizing already decided lots at signal time;
                                # execution keeps only participation + margin caps.
                                exec_lots = min(int(pend["live_lots"]), min_part_lots)
                            else:
                                if len(leg_open_quotes) == 1:
                                    _, opt0, _, ask0 = leg_open_quotes[0]
                                    per_lot_risk_est = max(
                                        Decimal("250.00"),
                                        ask0 * cfg.stop_loss_pct * Decimal(lot_sz),
                                    )
                                else:
                                    ce_strikes = [
                                        opt.strike_price for _, opt, _, _ in leg_open_quotes if opt.option_type == "CE"
                                    ]
                                    pe_strikes = [
                                        opt.strike_price for _, opt, _, _ in leg_open_quotes if opt.option_type == "PE"
                                    ]
                                    max_width = max(
                                        (max(ce_strikes) - min(ce_strikes)) if len(ce_strikes) >= 2 else Decimal("0"),
                                        (max(pe_strikes) - min(pe_strikes)) if len(pe_strikes) >= 2 else Decimal("0"),
                                    )
                                    per_lot_risk_est = max(Decimal("1200.00"), max_width * Decimal(lot_sz))

                                risk_budget = cfg.initial_capital_inr * Decimal("0.015")
                                budget_lots = max(1, math.floor(float(risk_budget) / max(1.0, float(per_lot_risk_est))))
                                exec_lots = min(4, budget_lots, min_part_lots)
                            if not quotes_ok:
                                exec_lots = 0

                            # Apply SEBI/NSE expiry-day +2% ELM margin constraint for short index options
                            one_lot_margin_legs = [
                                MarginLegRequest(
                                    exchange="NFO",
                                    token=opt.trading_symbol,
                                    trading_symbol=opt.trading_symbol,
                                    side=side,
                                    quantity=lot_sz,
                                    price=o_ask if side == "BUY" else o_bid,
                                    underlying_name=cfg.underlying_name,
                                    option_type=opt.option_type,
                                    strike_price=opt.strike_price,
                                    expiry_date=opt.expiry_date,
                                    spot_price=current_bar.open_price,
                                )
                                for side, opt, o_bid, o_ask in leg_open_quotes
                            ]
                            elm_per_lot = compute_expiry_day_elm_inr(one_lot_margin_legs, today_ist=sim_ist.date())
                            base_margin_per_lot = sum(
                                (
                                    (o_ask * Decimal(lot_sz))
                                    if side == "BUY"
                                    else max(Decimal("5000.00"), o_bid * Decimal(lot_sz) * Decimal("3"))
                                    for side, _, o_bid, o_ask in leg_open_quotes
                                ),
                                Decimal("0.00"),
                            )
                            margin_per_lot = base_margin_per_lot + elm_per_lot
                            if margin_per_lot > Decimal("0"):
                                cap_lots = math.floor(float(realized_equity) / float(margin_per_lot))
                                if cap_lots < 1:
                                    exec_lots = 0
                                else:
                                    exec_lots = min(exec_lots, cap_lots)

                            qty = exec_lots * lot_sz
                            leg_records: list[dict[str, Any]] = []
                            entry_charges = Decimal("0.00")
                            entry_slip = Decimal("0.00")
                            valid_fill = exec_lots >= 1
                            net_cost_inr = Decimal("0.00")
                            if valid_fill:
                                for side, opt, o_bid, o_ask in leg_open_quotes:
                                    max_fill_qty = int(opt.volume * float(cfg.max_participation_pct))
                                    if qty > max_fill_qty:
                                        # Structure rejected rather than partially
                                        # filled leg-by-leg (M5).
                                        valid_fill = False
                                        break
                                    base_px = o_ask if side == "BUY" else o_bid
                                    bps_slip = _round_to_tick(base_px * (cfg.slippage_bps / Decimal("10000")))
                                    slip_pts = bps_slip
                                    exec_px = (
                                        (base_px + slip_pts)
                                        if side == "BUY"
                                        else max(Decimal("0.05"), base_px - slip_pts)
                                    )
                                    charges = calculate_option_trade_charges(
                                        side=side,
                                        price=exec_px,
                                        quantity=qty,
                                        config=self.cost_config,
                                    ).total_charges_inr
                                    entry_charges += charges
                                    entry_slip += slip_pts * Decimal(qty)
                                    net_cost_inr += (
                                        (exec_px * Decimal(qty)) if side == "BUY" else (-exec_px * Decimal(qty))
                                    )
                                    leg_records.append(
                                        {
                                            "trading_symbol": opt.trading_symbol,
                                            "option_type": opt.option_type,
                                            "strike_price": opt.strike_price,
                                            "expiry_date": opt.expiry_date,
                                            "side": side,
                                            "quantity": qty,
                                            "entry_price": exec_px,
                                            "last_px": exec_px,
                                        }
                                    )

                            if valid_fill and len(leg_records) >= 2 and net_cost_inr < Decimal("0"):
                                credit_per_share = abs(net_cost_inr) / Decimal(max(1, qty))
                                min_credit_req = Decimal("14.00") if len(leg_records) >= 4 else Decimal("8.00")
                                # Live-stack mode: the EV hurdle already enforces cost
                                # coverage; the legacy min-credit floor is redundant.
                                if (
                                    cfg.enable_quant_filters
                                    and not pend.get("live_lots")
                                    and credit_per_share < min_credit_req
                                ):
                                    valid_fill = False

                            if valid_fill and leg_records:
                                elm_total = (elm_per_lot * Decimal(exec_lots)).quantize(Decimal("0.01"))
                                total_margin_req = (margin_per_lot * Decimal(exec_lots)).quantize(Decimal("0.01"))
                                first = leg_records[0]
                                if len(leg_records) == 1:
                                    eff_sl_pct = (
                                        Decimal("0.25")
                                        if (cfg.strategy_code == "EXPIRY_GAMMA_BLAST" and not cfg.use_config_stops)
                                        else cfg.stop_loss_pct
                                    )
                                    eff_tgt_pct = (
                                        Decimal("0.55")
                                        if (cfg.strategy_code == "EXPIRY_GAMMA_BLAST" and not cfg.use_config_stops)
                                        else cfg.target_pct
                                    )
                                    init_sl = max(
                                        Decimal("0.05"),
                                        _round_to_tick(first["entry_price"] * (Decimal("1") - eff_sl_pct)),
                                    )
                                    init_tgt = _round_to_tick(first["entry_price"] * (Decimal("1") + eff_tgt_pct))
                                    if pend.get("live_lots") and not cfg.use_config_stops:
                                        # Live vol-stop pricing from signal time (absolute
                                        # prices, as live paper execution applies them).
                                        live_sl = pend.get("live_sl_price")
                                        live_tgt = pend.get("live_target_price")
                                        if live_sl is not None and Decimal("0.05") <= live_sl < first["entry_price"]:
                                            init_sl = _round_to_tick(live_sl)
                                        if live_tgt is not None and live_tgt > first["entry_price"]:
                                            init_tgt = _round_to_tick(live_tgt)
                                    open_pos = {
                                        "label": first["trading_symbol"],
                                        "legs": leg_records,
                                        "signal_ts": pend["signal_ts"],
                                        "entry_ts": sim_ts,
                                        "entry_display_px": first["entry_price"],
                                        "peak_px": first["entry_price"],
                                        "init_sl_price": init_sl,
                                        "sl_price": init_sl,
                                        "target_price": init_tgt,
                                        "entry_charges": entry_charges,
                                        "entry_slippage": entry_slip,
                                        "elm_margin_inr": elm_total,
                                        "margin_required_inr": total_margin_req,
                                        "market_regime": str(pend["market_regime"]),
                                        "be_triggered": False,
                                        "lots": exec_lots,
                                        # Premium-at-risk per lot (H7 basis).
                                        "max_loss_per_lot_inr": (
                                            pend.get("live_max_loss_per_lot")
                                            or (
                                                first["entry_price"] * Decimal(lot_sz)
                                                + entry_charges / Decimal(exec_lots)
                                            ).quantize(Decimal("0.01"))
                                        ),
                                    }
                                else:
                                    if pend.get("live_lots") and not cfg.use_config_stops:
                                        # Live exit discipline thresholds: credit baskets
                                        # take profit at 50% of credit and stop at 1x
                                        # credit adverse; debit baskets use the live
                                        # basket SL/target prices from signal time.
                                        if net_cost_inr < Decimal("0"):
                                            credit_inr = abs(net_cost_inr)
                                            sl_inr = credit_inr.quantize(Decimal("0.01"))
                                            target_inr = (credit_inr * Decimal("0.50")).quantize(Decimal("0.01"))
                                        else:
                                            debit_inr = max(Decimal("500.00"), net_cost_inr)
                                            live_sl_px = pend.get("live_sl_price")
                                            live_tgt_px = pend.get("live_target_price")
                                            live_net_px = pend.get("live_net_entry_price")
                                            if live_sl_px is not None and live_tgt_px is not None and live_net_px:
                                                sl_inr = max(
                                                    Decimal("1.00"),
                                                    (
                                                        (live_net_px - live_sl_px) * Decimal(qty)
                                                    ).quantize(Decimal("0.01")),
                                                )
                                                target_inr = max(
                                                    Decimal("1.00"),
                                                    (
                                                        (live_tgt_px - live_net_px) * Decimal(qty)
                                                    ).quantize(Decimal("0.01")),
                                                )
                                            else:
                                                sl_inr = (debit_inr * cfg.stop_loss_pct).quantize(Decimal("0.01"))
                                                target_inr = (debit_inr * cfg.target_pct).quantize(Decimal("0.01"))
                                    elif net_cost_inr < Decimal("0"):
                                        credit_inr = abs(net_cost_inr)
                                        ce_k = [
                                            leg["strike_price"]
                                            for leg in leg_records
                                            if leg["option_type"] == "CE"
                                        ]
                                        pe_k = [
                                            leg["strike_price"]
                                            for leg in leg_records
                                            if leg["option_type"] == "PE"
                                        ]
                                        width_pts = max(
                                            (max(ce_k) - min(ce_k)) if len(ce_k) >= 2 else Decimal("0"),
                                            (max(pe_k) - min(pe_k)) if len(pe_k) >= 2 else Decimal("0"),
                                        )
                                        max_width_inr = (
                                            width_pts * Decimal(qty)
                                            if width_pts > Decimal("0")
                                            else credit_inr * Decimal("3")
                                        )
                                        max_loss_inr = max(credit_inr, max_width_inr - credit_inr)
                                        sl_inr = min(
                                            max_loss_inr * Decimal("0.85"),
                                            max(credit_inr * Decimal("1.15"), Decimal("350.00") * Decimal(exec_lots)),
                                        ).quantize(Decimal("0.01"))
                                        target_frac = Decimal("0.35") if len(leg_records) >= 4 else Decimal("0.55")
                                        target_inr = max(
                                            min(credit_inr * Decimal("0.85"), Decimal("150.00") * Decimal(exec_lots)),
                                            (credit_inr * target_frac).quantize(Decimal("0.01")),
                                        )
                                    else:
                                        debit_inr = max(Decimal("500.00"), net_cost_inr)
                                        sl_inr = (debit_inr * cfg.stop_loss_pct).quantize(Decimal("0.01"))
                                        target_inr = (debit_inr * cfg.target_pct).quantize(Decimal("0.01"))
                                    lbl = (
                                        f"{cfg.strategy_code}:{first['trading_symbol']}"
                                        f"+{len(leg_records) - 1}"
                                    )
                                    # True max loss per lot for normalization:
                                    # live-stack payoff max loss when available,
                                    # else width-based (credit) / premium-at-risk
                                    # (debit) from the filled structure.
                                    if pend.get("live_max_loss_per_lot"):
                                        bt_max_loss_lot = pend["live_max_loss_per_lot"]
                                    elif net_cost_inr < Decimal("0"):
                                        ce_k2 = [
                                            leg["strike_price"]
                                            for leg in leg_records
                                            if leg["option_type"] == "CE"
                                        ]
                                        pe_k2 = [
                                            leg["strike_price"]
                                            for leg in leg_records
                                            if leg["option_type"] == "PE"
                                        ]
                                        width2 = max(
                                            (max(ce_k2) - min(ce_k2)) if len(ce_k2) >= 2 else Decimal("0"),
                                            (max(pe_k2) - min(pe_k2)) if len(pe_k2) >= 2 else Decimal("0"),
                                        )
                                        bt_max_loss_lot = (
                                            max(
                                                Decimal("1.00"),
                                                width2 * Decimal(lot_sz)
                                                - abs(net_cost_inr) / Decimal(exec_lots),
                                            )
                                            + entry_charges / Decimal(exec_lots)
                                        ).quantize(Decimal("0.01"))
                                    else:
                                        bt_max_loss_lot = (
                                            net_cost_inr / Decimal(exec_lots)
                                            + entry_charges / Decimal(exec_lots)
                                        ).quantize(Decimal("0.01"))
                                    open_pos = {
                                        "label": lbl,
                                        "legs": leg_records,
                                        "live_stack": bool(pend.get("live_lots")),
                                        "strategy_code": cfg.strategy_code,
                                        "signal_ts": pend["signal_ts"],
                                        "entry_ts": sim_ts,
                                        "entry_display_px": _round_to_tick(
                                            abs(net_cost_inr) / Decimal(first["quantity"])
                                        ),
                                        "peak_mtm_pnl": Decimal("0.00"),
                                        "sl_inr": sl_inr,
                                        "active_sl_floor": -sl_inr,
                                        "target_inr": target_inr,
                                        "entry_charges": entry_charges,
                                        "entry_slippage": entry_slip,
                                        "elm_margin_inr": elm_total,
                                        "margin_required_inr": total_margin_req,
                                        "market_regime": str(pend["market_regime"]),
                                        "lots": exec_lots,
                                        "max_loss_per_lot_inr": bt_max_loss_lot,
                                    }

            # 1. Manage open position (single-leg, multi-leg basket, or futures/equity linear)
            if open_pos is not None:
                if open_pos.get("linear_asset"):
                    open_pos["bars_held"] = int(open_pos.get("bars_held", 0)) + 1
                    side_l = str(open_pos["side"])
                    exit_reason_l: str | None = None
                    raw_exit_l = current_bar.close_price
                    if side_l == "BUY":
                        if current_bar.low_price <= open_pos["sl_price"]:
                            raw_exit_l = open_pos["sl_price"]
                            exit_reason_l = "STOP_LOSS"
                        elif current_bar.high_price >= open_pos["target_price"]:
                            raw_exit_l = open_pos["target_price"]
                            exit_reason_l = "TARGET_HIT"
                    else:
                        if current_bar.high_price >= open_pos["sl_price"]:
                            raw_exit_l = open_pos["sl_price"]
                            exit_reason_l = "STOP_LOSS"
                        elif current_bar.low_price <= open_pos["target_price"]:
                            raw_exit_l = open_pos["target_price"]
                            exit_reason_l = "TARGET_HIT"

                    if exit_reason_l is None:
                        if is_swing_mode and open_pos["bars_held"] >= 120:
                            exit_reason_l = "SWING_TIME_STOP"
                        elif (
                            not is_swing_mode and bar_end_time >= NSE_INTRADAY_SQUAREOFF
                        ) or idx == len(bars_subset) - 1:
                            exit_reason_l = "EOD_SQUAREOFF"

                    if exit_reason_l is not None:
                        slip_pts = (raw_exit_l * (cfg.slippage_bps / Decimal("10000"))).quantize(Decimal("0.05"))
                        exec_px = (
                            max(Decimal("0.05"), raw_exit_l - slip_pts) if side_l == "BUY" else (raw_exit_l + slip_pts)
                        )
                        qty_l = int(open_pos["quantity"])
                        asset_tag = (
                            "EQUITY"
                            if cfg.strategy_code == "EQUITY_MOMENTUM" or cfg.asset_class == "EQUITY"
                            else "FUTURES"
                        )
                        exit_chg = calculate_trade_charges(
                            side="SELL" if side_l == "BUY" else "BUY",
                            price=exec_px,
                            quantity=qty_l,
                            asset_class=asset_tag,
                            config=self.cost_config,
                        ).total_charges_inr
                        gross_l = (
                            (exec_px - open_pos["entry_display_px"]) * Decimal(qty_l)
                            if side_l == "BUY"
                            else (open_pos["entry_display_px"] - exec_px) * Decimal(qty_l)
                        )
                        total_chg = open_pos["entry_charges"] + exit_chg
                        total_slp = open_pos["entry_slippage"] + (slip_pts * Decimal(qty_l))
                        net_l = (gross_l - total_chg).quantize(Decimal("0.01"))
                        trades.append(
                            SimulatedBacktestTrade(
                                trading_symbol=open_pos["label"],
                                side=side_l,
                                quantity=qty_l,
                                signal_ts=open_pos.get("signal_ts"),
                                entry_ts=open_pos["entry_ts"],
                                exit_ts=sim_ts,
                                entry_price=open_pos["entry_display_px"],
                                exit_price=exec_px,
                                gross_pnl_inr=gross_l.quantize(Decimal("0.01")),
                                charges_inr=total_chg,
                                slippage_inr=total_slp.quantize(Decimal("0.01")),
                                net_pnl_inr=net_l,
                                elm_margin_inr=open_pos.get("elm_margin_inr", Decimal("0.00")),
                                margin_required_inr=open_pos.get("margin_required_inr", Decimal("0.00")),
                                market_regime=open_pos["market_regime"],
                                exit_reason=exit_reason_l,
                                lots=int(open_pos.get("lots") or 0),
                                max_loss_per_lot_inr=open_pos.get("max_loss_per_lot_inr", Decimal("0.00")),
                            )
                        )
                        realized_equity += net_l
                        open_pos = None
                        _record_mtm(current_bar, sim_ts, opt_by_symbol)
                        continue
                    _record_mtm(current_bar, sim_ts, opt_by_symbol)
                    continue

                open_pos["bars_held"] = int(open_pos.get("bars_held", 0)) + 1
                legs: list[dict[str, Any]] = open_pos["legs"]
                exit_reason: str | None = None
                leg_exit_prices: list[Decimal] = []

                if len(legs) == 1:
                    leg = legs[0]
                    opt_bar = opt_by_symbol.get(leg["trading_symbol"])
                    raw_exit_px: Decimal | None = None
                    is_last_bar = idx == len(bars_subset) - 1
                    if opt_bar is None:
                        # H6: missing quote pre-expiry carries the last mark
                        # (staleness-limited); settlement only on/after expiry
                        # at the expiry-day settlement price.
                        leg["stale_bars"] = int(leg.get("stale_bars") or 0) + 1
                        action = _missing_quote_action(
                            sim_date=sim_ist.date(),
                            expiry_date=leg["expiry_date"],
                            stale_bars=int(leg["stale_bars"]),
                            bar_end_time=bar_end_time,
                            is_last_bar=is_last_bar,
                        )
                        if action == "SETTLE":
                            settle_spot = _settlement_spot(leg["expiry_date"], current_bar.close_price)
                            raw_exit_px = (
                                max(Decimal("0.00"), settle_spot - leg["strike_price"])
                                if leg["option_type"] == "CE"
                                else max(Decimal("0.00"), leg["strike_price"] - settle_spot)
                            )
                            exit_reason = "EXPIRY_SETTLEMENT"
                        elif action == "STALE_EXIT":
                            raw_exit_px = leg.get("last_px", leg["entry_price"])
                            exit_reason = "STALE_QUOTE_EXIT"
                        elif action == "DATASET_EXIT":
                            raw_exit_px = leg.get("last_px", leg["entry_price"])
                            exit_reason = "END_OF_DATASET_SQUAREOFF"
                        # CARRY: no exit this bar; MTM uses last_px.
                    else:
                        leg["stale_bars"] = 0
                        leg["last_px"] = opt_bar.bid_price
                        # Check exits BEFORE updating trailing SL / breakeven to eliminate intrabar look-ahead bias.
                        gap_target = opt_bar.open_price >= open_pos["target_price"]
                        sl_crossed = opt_bar.low_price <= open_pos["sl_price"]
                        tgt_crossed = opt_bar.high_price >= open_pos["target_price"]
                        if tgt_crossed and gap_target:
                            raw_exit_px = max(open_pos["target_price"], opt_bar.open_price)
                            exit_reason = "TARGET_HIT"
                        elif sl_crossed:
                            raw_exit_px = min(open_pos["sl_price"], opt_bar.bid_price)
                            exit_reason = "TRAILING_SL" if open_pos.get("be_triggered") else "STOP_LOSS"
                        elif tgt_crossed:
                            raw_exit_px = max(open_pos["target_price"], opt_bar.bid_price)
                            exit_reason = "TARGET_HIT"
                        elif cfg.strategy_code == "EXPIRY_GAMMA_BLAST" and open_pos["bars_held"] >= 6:
                            raw_exit_px = opt_bar.bid_price
                            exit_reason = "GAMMA_BLAST_TIME_STOP"
                        elif (
                            cfg.strategy_code == "EXPIRY_GAMMA_BLAST"
                            and cfg.enable_quant_filters
                            and open_pos["bars_held"] >= 2
                        ):
                            ind_cur, _ = _get_signal(idx, sim_ts, hist_slice)
                            vwap_cur = getattr(ind_cur, "vwap", None)
                            if vwap_cur is not None and (
                                (leg["option_type"] == "CE" and current_bar.close_price < vwap_cur * Decimal("0.9985"))
                                or (
                                    leg["option_type"] == "PE"
                                    and current_bar.close_price > vwap_cur * Decimal("1.0015")
                                )
                            ):
                                raw_exit_px = opt_bar.bid_price
                                exit_reason = "GAMMA_BLAST_VWAP_INVALIDATION"
                        elif is_swing_mode and open_pos["bars_held"] >= 120:
                            raw_exit_px = opt_bar.bid_price
                            exit_reason = "SWING_TIME_STOP"
                        elif (not is_swing_mode) and bar_end_time >= NSE_INTRADAY_SQUAREOFF:
                            raw_exit_px = opt_bar.bid_price
                            exit_reason = "EOD_SQUAREOFF"
                        elif is_last_bar:
                            raw_exit_px = opt_bar.bid_price
                            exit_reason = "END_OF_DATASET_SQUAREOFF"
                        else:
                            # Bar survived without exit: update peak, +1R breakeven, profit lock, then trailing SL
                            peak = max(open_pos["peak_px"], opt_bar.high_price)
                            open_pos["peak_px"] = peak
                            if cfg.enable_quant_filters:
                                init_risk = max(
                                    Decimal("0.05"),
                                    open_pos["entry_display_px"] - open_pos.get("init_sl_price", open_pos["sl_price"]),
                                )
                                gain_r = (peak - open_pos["entry_display_px"]) / init_risk
                                if gain_r >= Decimal("1.2"):
                                    open_pos["runner_scaled"] = True
                                if gain_r >= Decimal("1.5"):
                                    lock_sl = _round_to_tick(open_pos["entry_display_px"] + init_risk * Decimal("0.50"))
                                    if lock_sl > open_pos["sl_price"]:
                                        open_pos["sl_price"] = lock_sl
                                    open_pos["be_triggered"] = True
                                elif gain_r >= Decimal("1.0") and open_pos["entry_display_px"] > open_pos["sl_price"]:
                                    open_pos["sl_price"] = open_pos["entry_display_px"]
                                    open_pos["be_triggered"] = True
                            is_gb = cfg.strategy_code == "EXPIRY_GAMMA_BLAST"
                            has_trail = bool(cfg.trailing_sl_pct and cfg.trailing_sl_pct > Decimal("0"))
                            use_cfg_trail = bool(cfg.use_config_stops and has_trail and cfg.trailing_sl_pct is not None)
                            if open_pos.get("runner_scaled"):
                                gb_trail = (
                                    cfg.trailing_sl_pct
                                    if (use_cfg_trail and cfg.trailing_sl_pct is not None)
                                    else Decimal("8.5")
                                )
                            else:
                                gb_trail = (
                                    cfg.trailing_sl_pct
                                    if (use_cfg_trail and cfg.trailing_sl_pct is not None)
                                    else Decimal("12.0")
                                )
                            eff_trail = (
                                min(cfg.trailing_sl_pct, gb_trail)
                                if (is_gb and has_trail and cfg.trailing_sl_pct is not None)
                                else (gb_trail if is_gb else cfg.trailing_sl_pct)
                            )
                            if (
                                open_pos.get("be_triggered")
                                and eff_trail is not None
                                and eff_trail > Decimal("0")
                            ):
                                trail_frac = (
                                    (eff_trail / Decimal("100"))
                                    if eff_trail >= Decimal("1")
                                    else eff_trail
                                )
                                trail_sl = max(Decimal("0.05"), _round_to_tick(peak * (Decimal("1") - trail_frac)))
                                if trail_sl > open_pos["sl_price"]:
                                    open_pos["sl_price"] = trail_sl
                    if exit_reason is not None and raw_exit_px is not None:
                        leg_exit_prices = [raw_exit_px]
                else:
                    # Multi-leg basket mark-to-market exit check (check SL/TP BEFORE ratcheting trailing floor)
                    mtm_pnl = Decimal("0.00")
                    expired_leg = False
                    stale_exit = False
                    cur_prices: list[Decimal] = []
                    is_last_bar = idx == len(bars_subset) - 1
                    for leg in legs:
                        opt_bar = opt_by_symbol.get(leg["trading_symbol"])
                        if opt_bar is None:
                            leg["stale_bars"] = int(leg.get("stale_bars") or 0) + 1
                            action = _missing_quote_action(
                                sim_date=sim_ist.date(),
                                expiry_date=leg["expiry_date"],
                                stale_bars=int(leg["stale_bars"]),
                                bar_end_time=bar_end_time,
                                is_last_bar=is_last_bar,
                            )
                            if action == "SETTLE":
                                # Settle at the expiry-day settlement price,
                                # not the first post-expiry bar's close (H6).
                                expired_leg = True
                                settle_spot = _settlement_spot(
                                    leg["expiry_date"], current_bar.close_price
                                )
                                px = (
                                    max(Decimal("0.00"), settle_spot - leg["strike_price"])
                                    if leg["option_type"] == "CE"
                                    else max(Decimal("0.00"), leg["strike_price"] - settle_spot)
                                )
                            else:
                                # Carry last mark; beyond the staleness limit
                                # the basket exits at last marks.
                                px = leg.get("last_px", leg["entry_price"])
                                if action == "STALE_EXIT":
                                    stale_exit = True
                        else:
                            leg["stale_bars"] = 0
                            px = opt_bar.bid_price if leg["side"] == "BUY" else opt_bar.ask_price
                            leg["last_px"] = px
                        cur_prices.append(px)
                        diff = (px - leg["entry_price"]) if leg["side"] == "BUY" else (leg["entry_price"] - px)
                        mtm_pnl += diff * Decimal(leg["quantity"])

                    active_sl_floor = open_pos.get("active_sl_floor", -open_pos["sl_inr"])

                    intrabar_exit: tuple[str, list[Decimal]] | None = None
                    if open_pos.get("live_stack") and not expired_leg:
                        intrabar_exit = _intrabar_short_vol_exit(
                            legs=legs,
                            opt_by_symbol=opt_by_symbol,
                            current_bar=current_bar,
                            sim_ts=sim_ts,
                            entry_charges=open_pos["entry_charges"],
                            active_sl_floor=active_sl_floor,
                            target_inr=open_pos["target_inr"],
                            strategy_code=str(open_pos.get("strategy_code") or cfg.strategy_code),
                        )

                    if expired_leg:
                        exit_reason = "EXPIRY_SETTLEMENT"
                    elif stale_exit:
                        exit_reason = "STALE_QUOTE_EXIT"
                    elif intrabar_exit is not None:
                        exit_reason, leg_exit_prices = intrabar_exit
                    elif mtm_pnl <= active_sl_floor:
                        exit_reason = "TRAILING_SL" if active_sl_floor >= Decimal("0.00") else "STOP_LOSS"
                    elif mtm_pnl >= open_pos["target_inr"]:
                        exit_reason = "TARGET_HIT"
                    elif cfg.strategy_code == "EXPIRY_GAMMA_BLAST" and open_pos["bars_held"] >= 6:
                        exit_reason = "GAMMA_BLAST_TIME_STOP"
                    elif is_swing_mode and open_pos["bars_held"] >= 120:
                        exit_reason = "SWING_TIME_STOP"
                    elif (not is_swing_mode) and bar_end_time >= NSE_INTRADAY_SQUAREOFF:
                        exit_reason = "EOD_SQUAREOFF"
                    elif is_last_bar:
                        exit_reason = "END_OF_DATASET_SQUAREOFF"
                    else:
                        open_pos["peak_mtm_pnl"] = max(open_pos.get("peak_mtm_pnl", Decimal("0.00")), mtm_pnl)
                        if cfg.enable_quant_filters:
                            init_risk_inr = open_pos["sl_inr"]
                            tgt_inr = open_pos["target_inr"]
                            if open_pos["peak_mtm_pnl"] >= tgt_inr * Decimal("0.85"):
                                floor_val = max(
                                    (tgt_inr * Decimal("0.55")).quantize(Decimal("0.01")),
                                    (open_pos["peak_mtm_pnl"] * Decimal("0.70")).quantize(Decimal("0.01")),
                                )
                            elif open_pos["peak_mtm_pnl"] >= tgt_inr * Decimal("0.60"):
                                floor_val = max(
                                    (tgt_inr * Decimal("0.25")).quantize(Decimal("0.01")),
                                    (open_pos["peak_mtm_pnl"] * Decimal("0.50")).quantize(Decimal("0.01")),
                                )
                            elif (
                                init_risk_inr > Decimal("0")
                                and open_pos["peak_mtm_pnl"] >= init_risk_inr * Decimal("0.90")
                            ):
                                floor_val = max(
                                    Decimal("50.00"),
                                    (tgt_inr * Decimal("0.05")).quantize(Decimal("0.01")),
                                )
                            elif (
                                init_risk_inr > Decimal("0")
                                and open_pos["peak_mtm_pnl"] >= init_risk_inr * Decimal("0.55")
                            ):
                                floor_val = -(init_risk_inr * Decimal("0.45")).quantize(Decimal("0.01"))
                            else:
                                floor_val = active_sl_floor
                            if floor_val > active_sl_floor:
                                open_pos["active_sl_floor"] = floor_val
                    if exit_reason is not None and not leg_exit_prices:
                        leg_exit_prices = cur_prices

                if exit_reason is not None and leg_exit_prices:
                    gross_pnl = Decimal("0.00")
                    total_charges = open_pos["entry_charges"]
                    total_slip = open_pos["entry_slippage"]
                    exercise_stt_total = Decimal("0.00")
                    for leg, raw_px in zip(legs, leg_exit_prices, strict=True):
                        slip_pts = (
                            Decimal("0.00")
                            if exit_reason == "EXPIRY_SETTLEMENT"
                            else _round_to_tick(raw_px * (cfg.slippage_bps / Decimal("10000")))
                        )
                        if leg["side"] == "BUY":
                            exec_px = (
                                raw_px
                                if exit_reason == "EXPIRY_SETTLEMENT"
                                else max(Decimal("0.05"), raw_px - slip_pts)
                            )
                            gross_pnl += (exec_px - leg["entry_price"]) * Decimal(leg["quantity"])
                            exit_side = "SELL"
                        else:
                            exec_px = raw_px if exit_reason == "EXPIRY_SETTLEMENT" else (raw_px + slip_pts)
                            gross_pnl += (leg["entry_price"] - exec_px) * Decimal(leg["quantity"])
                            exit_side = "BUY"
                        if exit_reason == "EXPIRY_SETTLEMENT":
                            if leg["side"] == "BUY" and exec_px > Decimal("0"):
                                ex_stt = calculate_option_exercise_stt(
                                    intrinsic_value=exec_px,
                                    quantity=leg["quantity"],
                                    config=self.cost_config,
                                )
                                exercise_stt_total += ex_stt
                                exit_charges = ex_stt
                            else:
                                exit_charges = Decimal("0.00")
                        else:
                            exit_charges = calculate_option_trade_charges(
                                side=exit_side,
                                price=exec_px,
                                quantity=leg["quantity"],
                                config=self.cost_config,
                            ).total_charges_inr
                        total_charges += exit_charges
                        total_slip += slip_pts * Decimal(leg["quantity"])

                    net_pnl = (gross_pnl - total_charges).quantize(Decimal("0.01"))
                    lead = legs[0]
                    if len(legs) == 1:
                        avg_exit_px = _round_to_tick(leg_exit_prices[0])
                    else:
                        net_exit_val = sum(
                            (
                                px * Decimal(leg["quantity"])
                                if leg["side"] == "BUY"
                                else -px * Decimal(leg["quantity"])
                                for leg, px in zip(legs, leg_exit_prices, strict=True)
                            ),
                            Decimal("0.00"),
                        )
                        avg_exit_px = _round_to_tick(abs(net_exit_val) / Decimal(lead["quantity"]))
                    trades.append(
                        SimulatedBacktestTrade(
                            trading_symbol=open_pos["label"],
                            side="BASKET" if len(legs) > 1 else lead["side"],
                            quantity=lead["quantity"],
                            signal_ts=open_pos.get("signal_ts"),
                            entry_ts=open_pos["entry_ts"],
                            exit_ts=sim_ts,
                            entry_price=open_pos["entry_display_px"],
                            exit_price=avg_exit_px,
                            gross_pnl_inr=gross_pnl.quantize(Decimal("0.01")),
                            charges_inr=total_charges,
                            slippage_inr=total_slip.quantize(Decimal("0.01")),
                            net_pnl_inr=net_pnl,
                            market_regime=open_pos["market_regime"],
                            exit_reason=exit_reason,
                            elm_margin_inr=open_pos.get("elm_margin_inr", Decimal("0.00")),
                            margin_required_inr=open_pos.get("margin_required_inr", Decimal("0.00")),
                            exercise_stt_inr=exercise_stt_total.quantize(Decimal("0.01")),
                            lots=int(open_pos.get("lots") or 0),
                            max_loss_per_lot_inr=open_pos.get("max_loss_per_lot_inr", Decimal("0.00")),
                        )
                    )
                    realized_equity += net_pnl
                    if exit_reason == "STOP_LOSS" and cfg.enable_quant_filters:
                        cooldown_remaining = 3
                    open_pos = None
                    _record_mtm(current_bar, sim_ts, opt_by_symbol)
                    continue

            # 2. Signal generation on closed bar t -> scheduled as pending_entry for bar t+1 open/quote fill
            if (
                open_pos is None
                and pending_entry is None
                and idx < len(bars_subset) - 1
                and cooldown_remaining == 0
                and time(9, 25) <= bar_end_time < entry_cutoff_ist
                and is_linear_asset
            ):
                ind, regime = _get_signal(idx, sim_ts, hist_slice)
                if regime.regime in {"BULLISH_TREND", "BEARISH_TREND"} and (
                    cfg.strategy_code != "EQUITY_MOMENTUM" or regime.regime == "BULLISH_TREND"
                ):
                    side_l = "BUY" if regime.regime == "BULLISH_TREND" else "SELL"
                    atr = ind.atr_14 or (current_bar.close_price * Decimal("0.004"))
                    lot_sz = (
                        1
                        if (cfg.strategy_code == "EQUITY_MOMENTUM" or cfg.asset_class == "EQUITY")
                        else resolve_lot_size(cfg.underlying_name, visible_opts)
                    )
                    asset_tag = (
                        "EQUITY"
                        if (cfg.strategy_code == "EQUITY_MOMENTUM" or cfg.asset_class == "EQUITY")
                        else "FUTURES"
                    )
                    pending_entry = {
                        "linear_asset": True,
                        "label": f"{cfg.underlying_name}-{'EQ' if asset_tag == 'EQUITY' else 'FUT'}",
                        "side": side_l,
                        "atr": atr,
                        "lot_size": lot_sz,
                        "asset_tag": asset_tag,
                        "signal_ts": sim_ts,
                        "signal_bar_idx": idx,
                        "market_regime": regime.regime,
                    }

            elif (
                open_pos is None
                and pending_entry is None
                and idx < len(bars_subset) - 1
                and cooldown_remaining == 0
                and time(9, 25) <= bar_end_time < entry_cutoff_ist
                and visible_opts
            ):
                ind, regime = _get_signal(idx, sim_ts, hist_slice)
                if live_mode:
                    decision = evaluate_live_candidate(
                        strategy_code=cfg.strategy_code,
                        regime=regime,
                        indicators=ind,
                        spot=current_bar.close_price,
                        visible_opts=visible_opts,
                        hist_bars=hist_slice,
                        sim_ts_utc=sim_ts,
                        capital_inr=cfg.initial_capital_inr,
                        risk_pct=cfg.risk_pct,
                        max_exposure_pct=cfg.max_exposure_pct,
                        iv_history=[(ts_iv, iv) for ts_iv, iv in iv_history if ts_iv < sim_ts],
                        prior_trade_pnls=[t.net_pnl_inr for t in trades],
                        underlying_name=cfg.underlying_name,
                        strikes_cache=strikes_cache,
                        context_cache=context_cache,
                        surface_cache=surface_cache,
                        daily_hist_bars=bars_subset[: idx + 1],
                        bar_minutes=bar_minutes,
                    )
                    if live_diag_out is not None:
                        live_diag_out["evaluations"] = int(live_diag_out.get("evaluations") or 0) + 1
                        decisions = live_diag_out.setdefault("decisions", {})
                        decisions[decision.decision] = int(decisions.get(decision.decision) or 0) + 1
                        vetoes = live_diag_out.setdefault("vetoes", {})
                        for v_reason in decision.veto_reasons:
                            vetoes[v_reason] = int(vetoes.get(v_reason) or 0) + 1
                    if decision.accepted and decision.picked_legs:
                        pending_entry = {
                            "linear_asset": False,
                            "picked_legs": decision.picked_legs,
                            "signal_ts": sim_ts,
                            "signal_bar_idx": idx,
                            "market_regime": regime.regime,
                            "live_lots": decision.lots,
                            "live_sl_price": decision.stop_loss_price,
                            "live_target_price": decision.target_price,
                            "live_net_entry_price": decision.net_entry_price,
                            "live_max_loss_per_lot": decision.max_loss_per_lot_inr,
                        }
                else:
                    picked_legs = _select_legs_for_strategy(
                        strategy_code=cfg.strategy_code,
                        regime_name=regime.regime,
                        spot=current_bar.close_price,
                        visible_opts=visible_opts,
                        indicators=ind,
                        enable_quant_filters=cfg.enable_quant_filters,
                        sim_ist=sim_ist,
                    )
                    if picked_legs:
                        pending_entry = {
                            "linear_asset": False,
                            "picked_legs": picked_legs,
                            "signal_ts": sim_ts,
                            "signal_bar_idx": idx,
                            "market_regime": regime.regime,
                        }

            _record_mtm(current_bar, sim_ts, opt_by_symbol)
        return trades

    def simulate(
        self,
        dataset: HistoricalDataset,
        cfg: BacktestConfig,
    ) -> tuple[list[SimulatedBacktestTrade], dict[str, Any], dict[str, Any]]:
        all_bars = sorted(dataset.underlying_bars, key=lambda b: b.candle_ts_utc)
        if len(all_bars) < 25:
            metrics = compute_backtest_metrics(
                trades=[],
                initial_capital_inr=cfg.initial_capital_inr,
                is_synthetic=dataset.is_synthetic,
            )
            metrics["expectancy_basis"] = "IN_SAMPLE_INSUFFICIENT_DATA_FOR_WF"
            return [], metrics, {
                "walk_forward": {},
                "monte_carlo": {},
                "sensitivity": [],
                "expectancy_basis": "IN_SAMPLE_INSUFFICIENT_DATA_FOR_WF",
                "live_stack_diagnostics": {"evaluations": 0, "decisions": {}, "vetoes": {}},
            }

        pit = PointInTimeWindow(dataset)
        all_signals_cache: dict[Any, tuple[Any, Any]] = {}
        strikes_cache: dict[Any, Any] = {}
        context_cache: dict[Any, Any] = {}
        surface_cache: dict[Any, Any] = {}
        iv_cache: dict[Any, Any] = {}
        mtm_points: list[dict[str, Any]] = []
        live_diag: dict[str, Any] = {"evaluations": 0, "decisions": {}, "vetoes": {}}
        trades = self._simulate_bars(
            dataset,
            cfg,
            all_bars,
            pit=pit,
            signals_cache=all_signals_cache,
            cache_prefix_bars=True,
            mtm_points_out=mtm_points,
            live_diag_out=live_diag,
            strikes_cache=strikes_cache,
            context_cache=context_cache,
            surface_cache=surface_cache,
            iv_cache=iv_cache,
        )

        first_spot = all_bars[0].close_price
        last_spot = all_bars[-1].close_price
        bench_ret = (
            ((last_spot - first_spot) / first_spot * Decimal("100")).quantize(Decimal("0.01"))
            if first_spot > 0
            else Decimal("0.00")
        )

        # Sequential non-overlapping walk-forward validation: [fit][embargo][test]
        # repeated, embargo >= trade horizon. Stitched OOS trades are fully
        # out-of-sample and carry the headline expectancy (see below).
        folds: list[dict[str, Any]] = []
        trial_sharpes: list[float] = []
        oos_stitched_trades: list[SimulatedBacktestTrade] = []
        embargo_bars = _embargo_bars_for(cfg)
        live_mode = cfg.use_live_stack and cfg.enable_quant_filters
        # Live-stack pricing derives stops/targets from the live formulas, so
        # there is no (SL, TP) parameter to select over; walk-forward then
        # validates pure out-of-sample expectancy of the live stack itself.
        param_grid: list[tuple[Decimal, Decimal]] = (
            [(cfg.stop_loss_pct, cfg.target_pct)]
            if (cfg.use_config_stops or live_mode)
            else [
                (cfg.stop_loss_pct, cfg.target_pct),
                (Decimal("0.20"), Decimal("0.45")),
                (Decimal("0.30"), Decimal("0.60")),
            ]
        )

        wf_splits = _walk_forward_splits(len(all_bars), embargo_bars)
        for fold_idx, ((fit_start, fit_end), (oos_start, oos_end)) in enumerate(wf_splits):
            fit_bars = all_bars[fit_start:fit_end]
            oos_bars = all_bars[oos_start:oos_end]

            best_fit_score = -1e18
            best_pair = param_grid[0]
            best_fit_m: dict[str, Any] = {"total_trades": 0, "net_pnl_inr": "0.00", "expectancy_inr": "0.00"}
            for sl_cand, tgt_cand in param_grid:
                cand_cfg = _clone_cfg(cfg, stop_loss_pct=sl_cand, target_pct=tgt_cand)
                fit_trades = self._simulate_bars(
                    dataset, cand_cfg, fit_bars, pit=pit, signals_cache=all_signals_cache, strikes_cache=strikes_cache,
                    context_cache=context_cache, surface_cache=surface_cache, iv_cache=iv_cache
                )
                fit_m = compute_backtest_metrics(
                    trades=fit_trades,
                    initial_capital_inr=cfg.initial_capital_inr,
                )
                dsr_trial = compute_deflated_sharpe_ratio(
                    [float(t.net_pnl_inr / cfg.initial_capital_inr) for t in fit_trades]
                )
                trial_sharpes.append(float(dsr_trial["observed_period_sharpe"]))
                score_val = float(fit_m["net_pnl_inr"]) + float(fit_m["expectancy_inr"]) * 2.0
                if score_val > best_fit_score:
                    best_fit_score = score_val
                    best_pair = (sl_cand, tgt_cand)
                    best_fit_m = fit_m

            oos_cfg = _clone_cfg(cfg, stop_loss_pct=best_pair[0], target_pct=best_pair[1])
            oos_mtm: list[dict[str, Any]] = []
            oos_trades = self._simulate_bars(
                dataset,
                oos_cfg,
                oos_bars,
                pit=pit,
                signals_cache=all_signals_cache,
                mtm_points_out=oos_mtm,
                strikes_cache=strikes_cache,
                context_cache=context_cache,
                surface_cache=surface_cache,
                iv_cache=iv_cache,
            )
            oos_stitched_trades.extend(oos_trades)
            oos_m = compute_backtest_metrics(
                trades=oos_trades,
                initial_capital_inr=cfg.initial_capital_inr,
                mtm_equity_points=oos_mtm,
                num_trials=max(1, len(param_grid)),
            )
            folds.append(
                {
                    "fold": fold_idx + 1,
                    "embargo_bars": embargo_bars,
                    "fit_range": (
                        f"{fit_bars[0].candle_ts_utc.isoformat()}..{fit_bars[-1].candle_ts_utc.isoformat()}"
                    ),
                    "test_range": (
                        f"{oos_bars[0].candle_ts_utc.isoformat()}..{oos_bars[-1].candle_ts_utc.isoformat()}"
                    ),
                    "selected_params": {"stop_loss_pct": str(best_pair[0]), "target_pct": str(best_pair[1])},
                    "in_sample": {
                        "trades": best_fit_m["total_trades"],
                        "net_pnl_inr": best_fit_m["net_pnl_inr"],
                    },
                    "out_of_sample": {
                        "trades": oos_m["total_trades"],
                        "net_pnl_inr": oos_m["net_pnl_inr"],
                        "sharpe_ratio": oos_m["sharpe_ratio"],
                    },
                }
            )

        full_metrics = compute_backtest_metrics(
            trades=trades,
            initial_capital_inr=cfg.initial_capital_inr,
            benchmark_return_pct=bench_ret,
            mtm_equity_points=mtm_points,
            num_trials=max(1, len(trial_sharpes)),
            trial_sharpes=trial_sharpes or None,
            is_synthetic=dataset.is_synthetic,
        )

        # Headline expectancy comes from stitched OOS folds only. Full-sample
        # numbers are labelled in-sample and never fed to promotion gates.
        if oos_stitched_trades:
            metrics = compute_backtest_metrics(
                trades=oos_stitched_trades,
                initial_capital_inr=cfg.initial_capital_inr,
                benchmark_return_pct=bench_ret,
                num_trials=max(1, len(trial_sharpes)),
                trial_sharpes=trial_sharpes or None,
                is_synthetic=dataset.is_synthetic,
            )
            expectancy_basis = "OOS_STITCHED"
        elif folds:
            metrics = full_metrics
            expectancy_basis = "IN_SAMPLE_NO_OOS_TRADES"
        else:
            metrics = full_metrics
            expectancy_basis = "IN_SAMPLE_INSUFFICIENT_DATA_FOR_WF"
        metrics["expectancy_basis"] = expectancy_basis
        oos_metrics = compute_backtest_metrics(
            trades=oos_stitched_trades,
            initial_capital_inr=cfg.initial_capital_inr,
            num_trials=max(1, len(trial_sharpes)),
            trial_sharpes=trial_sharpes or None,
        )
        monte_carlo = run_monte_carlo_resampling(trades, cfg.initial_capital_inr, iterations=300)
        monte_carlo["basis"] = "IN_SAMPLE_FULL"

        sensitivity: list[dict[str, Any]] = []
        if live_mode:
            sens_variants = [
                ("risk_pct", Decimal("1.00")),
                ("risk_pct", Decimal("3.00")),
            ]
        else:
            sens_variants = [("stop_loss_pct", Decimal("0.20")), ("stop_loss_pct", Decimal("0.30"))]
        for sens_kind, sens_val in sens_variants:
            if sens_kind == "stop_loss_pct" and sens_val == cfg.stop_loss_pct:
                continue
            if sens_kind == "risk_pct" and sens_val == cfg.risk_pct:
                continue
            alt_cfg = _clone_cfg(
                cfg,
                stop_loss_pct=sens_val if sens_kind == "stop_loss_pct" else cfg.stop_loss_pct,
                target_pct=cfg.target_pct,
            )
            if sens_kind == "risk_pct":
                alt_cfg.risk_pct = sens_val
            alt_trades = self._simulate_bars(
                dataset,
                alt_cfg,
                all_bars,
                pit=pit,
                signals_cache=all_signals_cache,
                cache_prefix_bars=True,
                strikes_cache=strikes_cache,
                context_cache=context_cache,
                surface_cache=surface_cache,
                iv_cache=iv_cache,
            )
            alt_metrics = compute_backtest_metrics(trades=alt_trades, initial_capital_inr=cfg.initial_capital_inr)
            sensitivity.append(
                {
                    sens_kind: str(sens_val),
                    "trades": len(alt_trades),
                    "net_pnl_inr": alt_metrics["net_pnl_inr"],
                    "profit_factor": alt_metrics["profit_factor"],
                }
            )

        reports = {
            "expectancy_basis": expectancy_basis,
            "in_sample_full": {
                "basis": "IN_SAMPLE_FULL",
                "trades": full_metrics["total_trades"],
                "net_pnl_inr": full_metrics["net_pnl_inr"],
                "expectancy_inr": full_metrics["expectancy_inr"],
                "profit_factor": full_metrics["profit_factor"],
            },
            "oos_stitched": {
                "basis": "OOS_STITCHED",
                "trades": oos_metrics["total_trades"],
                "net_pnl_inr": oos_metrics["net_pnl_inr"],
                "expectancy_inr": oos_metrics["expectancy_inr"],
                "profit_factor": oos_metrics["profit_factor"],
                "metrics": oos_metrics,
                # Sizing basis for per-lot / per-unit-max-loss expectancy
                # normalization at the live gates (C4/H12).
                "avg_lots_per_trade": (
                    str(
                        (
                            sum(Decimal(t.lots) for t in oos_stitched_trades)
                            / Decimal(len(oos_stitched_trades))
                        ).quantize(Decimal("0.0001"))
                    )
                    if oos_stitched_trades
                    else None
                ),
                "avg_max_loss_per_lot_inr": (
                    str(
                        (
                            sum(t.max_loss_per_lot_inr for t in oos_stitched_trades)
                            / Decimal(len(oos_stitched_trades))
                        ).quantize(Decimal("0.01"))
                    )
                    if oos_stitched_trades
                    else None
                ),
            },
            "live_stack_diagnostics": live_diag,
            "walk_forward": {
                "method": "SEQUENTIAL_NON_OVERLAPPING_EMBARGO_WF",
                "embargo_bars": embargo_bars if folds else 0,
                "num_trials_evaluated": max(1, len(trial_sharpes)),
                "in_sample": {
                    "trades": full_metrics["total_trades"],
                    "net_pnl_inr": full_metrics["net_pnl_inr"],
                },
                "out_of_sample": {"trades": oos_metrics["total_trades"], "net_pnl_inr": oos_metrics["net_pnl_inr"]},
                "rolling_folds": folds,
            },
            "deflated_sharpe": metrics.get("deflated_sharpe_details"),
            "monte_carlo": monte_carlo,
            "sensitivity": sensitivity,
            "sensitivity_basis": "IN_SAMPLE_FULL",
            "is_synthetic": dataset.is_synthetic,
            "benchmark_comparison": {
                "underlying_buy_hold_pct": str(bench_ret),
                "strategy_net_return_pct": str(
                    (Decimal(metrics["net_pnl_inr"]) / cfg.initial_capital_inr * Decimal("100")).quantize(
                        Decimal("0.01")
                    )
                ),
            },
        }
        return trades, metrics, reports

    async def run_and_persist(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        cfg: BacktestConfig,
        dataset: HistoricalDataset | None = None,
        allow_synthetic: bool = False,
    ) -> dict[str, Any]:
        settings = get_settings()
        if dataset is None:
            if allow_synthetic or settings.backtest_allow_synthetic_default:
                ds = generate_synthetic_historical_dataset(
                    underlying_name=cfg.underlying_name,
                    start_date=cfg.start_date,
                    end_date=cfg.end_date,
                )
            else:
                raise ValueError(
                    "Recorded option-chain dataset is required unless allow_synthetic=True is explicitly enabled."
                )
        else:
            ds = dataset
        is_syn = bool(ds.is_synthetic or ds.data_source == "SYNTHETIC_BSM_REPLAY")
        run = BacktestRun(
            user_id=user_id,
            underlying_name=cfg.underlying_name,
            data_source=ds.data_source,
            dataset_version=ds.dataset_version,
            software_version=settings.app_version,
            start_date=cfg.start_date,
            end_date=cfg.end_date,
            initial_capital_inr=cfg.initial_capital_inr,
            status="RUNNING",
            is_synthetic=is_syn,
        )
        db.add(run)
        await db.flush()

        trades, metrics, reports = self.simulate(ds, cfg)

        db.add(
            BacktestParameter(
                backtest_run_id=run.id,
                strategy_params={
                    "strategy_code": cfg.strategy_code,
                    "stop_loss_pct": str(cfg.stop_loss_pct),
                    "target_pct": str(cfg.target_pct),
                    "use_live_stack": cfg.use_live_stack,
                    "risk_pct": str(cfg.risk_pct),
                    "max_exposure_pct": str(cfg.max_exposure_pct),
                },
                cost_assumptions={
                    "brokerage_per_order_inr": str(self.cost_config.brokerage_per_order_inr),
                    "stt_sell_option_pct": str(self.cost_config.stt_sell_option_pct),
                    "stt_exercised_option_pct": str(self.cost_config.stt_exercised_option_pct),
                },
                execution_assumptions={
                    "fill_model": "NEXT_BAR_OPEN_QUOTE",
                    "slippage_bps": str(cfg.slippage_bps),
                    "intraday_squareoff_ist": "15:30",
                    "expiry_day_elm_pct": "0.02",
                    "is_synthetic": is_syn,
                },
                validation_config={
                    "walk_forward_method": "SEQUENTIAL_NON_OVERLAPPING_EMBARGO_WF",
                    "walk_forward_folds": len(reports["walk_forward"].get("rolling_folds") or []),
                    "expectancy_basis": reports.get("expectancy_basis"),
                    "headline_is_oos": reports.get("expectancy_basis") == "OOS_STITCHED",
                    "oos_trades": (reports.get("oos_stitched") or {}).get("trades"),
                    "avg_lots_per_trade": (reports.get("oos_stitched") or {}).get("avg_lots_per_trade"),
                    "avg_max_loss_per_lot_inr": (reports.get("oos_stitched") or {}).get(
                        "avg_max_loss_per_lot_inr"
                    ),
                    "full_sample_trades": (reports.get("in_sample_full") or {}).get("trades"),
                    "full_sample_expectancy_inr": (reports.get("in_sample_full") or {}).get(
                        "expectancy_inr"
                    ),
                    "full_sample_net_pnl_inr": (reports.get("in_sample_full") or {}).get("net_pnl_inr"),
                    "monte_carlo_method": reports["monte_carlo"].get("method", "BLOCK_BOOTSTRAP"),
                    "monte_carlo_iterations": 300,
                },
            )
        )
        for t in trades:
            db.add(
                BacktestTrade(
                    backtest_run_id=run.id,
                    trading_symbol=t.trading_symbol,
                    side=t.side,
                    quantity=t.quantity,
                    entry_ts=t.entry_ts,
                    exit_ts=t.exit_ts,
                    entry_price=t.entry_price,
                    exit_price=t.exit_price,
                    gross_pnl_inr=t.gross_pnl_inr,
                    charges_inr=t.charges_inr,
                    slippage_inr=t.slippage_inr,
                    net_pnl_inr=t.net_pnl_inr,
                    market_regime=t.market_regime,
                    exit_reason=t.exit_reason,
                )
            )
        # Gate safety (S2/C4): BacktestMetric feeds the promotion gate's
        # backtest-EV stats, so it must carry OOS-stitched numbers only —
        # never an in-sample fallback. Full-sample figures stay visible in
        # validation_config/reports. Qualification at the gates additionally
        # requires the OOS_STITCHED basis recorded in validation_config.
        gate_metrics = (reports.get("oos_stitched") or {}).get("metrics") or metrics
        db.add(
            BacktestMetric(
                backtest_run_id=run.id,
                total_trades=gate_metrics["total_trades"],
                net_pnl_inr=Decimal(gate_metrics["net_pnl_inr"]),
                win_rate_pct=Decimal(gate_metrics["win_rate_pct"]),
                profit_factor=Decimal(gate_metrics["profit_factor"]),
                expectancy_inr=Decimal(gate_metrics["expectancy_inr"]),
                max_drawdown_pct=Decimal(gate_metrics["max_drawdown_pct"]),
                sharpe_ratio=Decimal(gate_metrics["sharpe_ratio"]),
                deflated_sharpe_ratio=Decimal(metrics["deflated_sharpe_ratio"]),
                sortino_ratio=Decimal(metrics["sortino_ratio"]),
                avg_winner_inr=Decimal(metrics["avg_winner_inr"]),
                avg_loser_inr=Decimal(metrics["avg_loser_inr"]),
                max_consecutive_losses=metrics["max_consecutive_losses"],
                total_slippage_inr=Decimal(metrics["total_slippage_inr"]),
                total_charges_inr=Decimal(metrics["total_charges_inr"]),
                regime_breakdown=metrics["regime_breakdown"],
            )
        )
        db.add(
            BacktestReport(
                backtest_run_id=run.id,
                walk_forward_summary=reports["walk_forward"],
                monte_carlo_summary=reports["monte_carlo"],
                sensitivity_summary={"variants": reports["sensitivity"]},
                benchmark_comparison=reports["benchmark_comparison"],
                equity_curve=metrics["equity_curve"],
            )
        )
        run.status = "COMPLETED"
        run.completed_at = utc_now()
        await db.commit()

        return {
            "id": str(run.id),
            "status": run.status,
            "data_source": run.data_source,
            "is_synthetic": is_syn,
            "synthetic_warning": (
                "SYNTHETIC_BSM_REPLAY — Not valid for live strategy promotion" if is_syn else None
            ),
            "dataset_version": run.dataset_version,
            "software_version": run.software_version,
            "metrics": metrics,
            "reports": reports,
        }
