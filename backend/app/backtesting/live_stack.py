"""Live-stack candidate evaluation for the backtester (Workstream S2).

BACKTEST_FIDELITY
-----------------
The backtester historically reimplemented leg selection in
``simulator._select_legs_for_strategy`` (ATM-index picking + private indicator
filters), so recorded backtest expectancy measured a different, more permissive
strategy than the one that trades live. This module routes backtest candidate
selection through the *same* code the live path uses:

* leg assembly — ``StrategyEngine._assemble_legs`` (delta-targeted picking,
  budget-fitted wings) on a point-in-time chain built from historical bars;
* contract liquidity — ``option_chain.analyzer.score_contract_liquidity``;
* max pain — ``option_chain.analyzer.calculate_max_pain_strike``;
* payoff/max-loss — ``analytics.payoff.analyze_strategy_payoff``;
* POP/EV — ``analytics.payoff.compute_surface_implied_pop_and_ev`` with the
  same TP/SL caps, physical-drift terms and fallback-EV formula as
  ``StrategyEngine.generate_candidates`` (fallback POP via the shared
  ``_compute_portfolio_greeks_and_pop``);
* scoring + vetoes + EV hurdle — ``strategies.scoring.score_strategy_candidate``;
* IV-regime gate — ``risk.profit_gates.evaluate_iv_regime_gate``;
* sizing — ``risk.sizing.calculate_multi_leg_size`` with the live sleeve-cap /
  0DTE-cap / IV-multiplier risk-pct pipeline (FLOOR on max loss; 0 lots =
  capital-infeasible, never forced);
* volatility estimators — ``volatility.metrics`` (HV, Parkinson, IV percentile).

Deterministic equivalents where live services are unavailable point-in-time
(each is a documented delta, not a silent divergence):

* Chain Greeks/IV: solved from historical mid prices with the same BSM module
  the live enriched chain uses (``greeks.bsm.compute_option_greeks``).
* GEX / gamma-flip / OI walls / PCR / 25Δ skew / term spread: computed from
  the visible historical chain with the live analyzer's conventions (GEX =
  gamma·OI·lot·spot²·0.01, CE positive / PE negative; flip = midpoint of the
  zero-straddling strike pair nearest spot; term spread = near − far ATM IV).
  The live GEX-v2 profile override and SVI surface fit are not replicated;
  the EV surface uses per-strike solved IVs.
* IV percentile: daily ATM-IV closes inside the dataset (live uses
  persisted VolatilitySnapshot rows on a daily basis); HV/Parkinson use
  daily bars resampled from the point-in-time window, requiring >=20
  days — the same bases as live (H10), never intraday bars.
* Gating EV uses risk-neutral drift exactly like live (H4); trend drift
  is recorded in diagnostics as a non-gating signal only. Slippage is
  round-trip with short-vol exit widening, charges are the single
  per-leg round-trip figure, and the EV hurdle applies to true max
  loss (premium-at-risk for long options) — all mirrored from live.
* Cost-coverage and calibrated-EV gates run here too; small-account
  credit floors / 25k routing / scalp-shadow proof and PIT-journal
  quarantine are ported from the live Phase-4 blockers.
* ΔOI flow, OI-buildup classification, wall headroom, VIX, FII/DII bias,
  constituent breadth, order-flow and MTF confluence have no historical-bar
  equivalent and are left unset (scoring treats them as neutral).
* Event blackout: no historical event calendar ships with datasets, so the
  short-vol 2-day event blackout cannot be ported honestly and remains a
  documented delta (deferred-for-integration).
* Adaptive-learning calibration points are driven by the live journal
  scoreboard; backtest uses 0. Quarantine uses the PIT backtest journal
  (negative expectancy at n>=10 quarantines the strategy/regime).
* Measured-expectancy override and scoring history: the expanding journal of
  *prior* backtest trades for the strategy stands in for the live
  journal/backtest lookup (override at n>=10, scoring history at n>=5,
  mirroring ``compute_strategy_expectancy_stats`` /
  ``_lookup_historical_performance`` thresholds).
* ML meta-model: disabled (``ml_model_active=False``); the live model is
  shadow-gated and has no point-in-time historical predictions.
* Charges/margin for candidate EV: live fast-estimate equivalents
  (``calculate_trade_charges`` and the defined-risk fast margin formula);
  simulated fills still use the backtest cost model + expiry ELM.
* PAIR_RELATIVE_STRENGTH_SPREAD needs a peer chain and sector rotation data;
  single-underlying datasets cannot supply it, so it is rejected with
  ``NO_PEER_CHAIN_IN_BACKTEST`` instead of being silently approximated.
* Risk policy: ``BacktestConfig.risk_pct`` / ``max_exposure_pct`` replace the
  live RiskProfile lookup (defaults mirror the live default profile:
  0.50% risk, 40% exposure; raise risk_pct for small-account research).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from app.analytics.payoff import (
    OptionLegSpec,
    analyze_strategy_payoff,
    compute_surface_implied_pop_and_ev,
    holding_years_act365,
)
from app.backtesting.charges import LegChargeSpec, calculate_round_trip_charges
from app.backtesting.data_loader import HistoricalOptionBar
from app.brokers.base import BrokerCandle
from app.core.config import DataProvenance, get_settings
from app.core.time_utils import IST, NSE_0DTE_ENTRY_CUTOFF, NSE_MARKET_CLOSE
from app.greeks.bsm import compute_option_greeks, time_to_expiry_years
from app.option_chain.analyzer import calculate_max_pain_strike, score_contract_liquidity
from app.risk.profit_gates import (
    SCALP_SHADOW_GATE_CODE,
    SMALL_ACCOUNT_25K_ALLOWED_CODES,
    SMALL_ACCOUNT_SCALP_CODES,
    evaluate_calibrated_expectancy_gate,
    evaluate_cost_coverage_gate,
    evaluate_iv_regime_gate,
    is_short_vol_strategy,
)
from app.risk.sizing import calculate_multi_leg_size
from app.strategies.base import StrategyLegBlueprint, StrategySpec
from app.strategies.engine import StrategyEngine
from app.strategies.gamma_blast import evaluate_gamma_blast
from app.strategies.registry import STRATEGY_BY_CODE
from app.strategies.scoring import QuantEdgeContext, score_strategy_candidate
from app.volatility.metrics import (
    compute_historical_volatility,
    compute_iv_percentile_and_rank,
    compute_parkinson_volatility,
)

# Current NSE/BSE index lot sizes (Jan 2026 revision). Historical bars carry
# their own lot_size; this map is only a fallback for linear assets.
DEFAULT_LOT_SIZES: dict[str, int] = {
    "NIFTY": 65,
    "BANKNIFTY": 30,
    "FINNIFTY": 60,
    "MIDCPNIFTY": 120,
    "NIFTYNXT50": 25,
    "SENSEX": 20,
}


def resolve_lot_size(underlying_name: str, visible_opts: list[HistoricalOptionBar] | None = None) -> int:
    """Lot size from the data itself when available, else the current exchange map.

    Unknown underlyings raise (M12): a silent 65 would mis-size every
    leg of a BANKNIFTY/SENSEX/stock backtest.
    """
    if visible_opts:
        for opt in visible_opts:
            if opt.lot_size and opt.lot_size > 0:
                return int(opt.lot_size)
    lot = DEFAULT_LOT_SIZES.get(underlying_name.strip().upper())
    if lot is None:
        raise ValueError(f"UNKNOWN_LOT_SIZE:{underlying_name}")
    return lot


class _StubBroker:
    """Minimal broker stand-in: backtest candidate evaluation never calls the broker."""

    adapter_name = "mock"


def resample_daily_bars(bars: list[Any]) -> list[BrokerCandle]:
    """Resample intraday bars to daily OHLC (H10 live HV basis)."""
    by_day: dict[date, list[Any]] = {}
    for bar in sorted(bars, key=lambda b: b.candle_ts_utc):
        by_day.setdefault(bar.candle_ts_utc.astimezone(IST).date(), []).append(bar)
    daily: list[BrokerCandle] = []
    for day in sorted(by_day):
        rows = by_day[day]
        daily.append(
            BrokerCandle(
                candle_ts_utc=rows[-1].candle_ts_utc,
                open_price=rows[0].open_price,
                high_price=max(r.high_price for r in rows),
                low_price=min(r.low_price for r in rows),
                close_price=rows[-1].close_price,
                volume=sum(int(r.volume or 0) for r in rows),
                provenance=DataProvenance.BACKTEST,
            )
        )
    return daily


def daily_iv_closes(
    iv_history: list[Any] | None, *, before_day: date | None = None
) -> list[Decimal]:
    """Daily ATM-IV closes from PIT IV history (H10).

    Accepts (timestamp, iv) pairs — collapsed to the last IV per IST day,
    excluding ``before_day`` (today's close is not history yet) — or a
    plain list of Decimals, treated as already-daily closes.
    """
    if not iv_history:
        return []
    if all(isinstance(v, Decimal) for v in iv_history):
        return list(iv_history)
    by_day: dict[date, Decimal] = {}
    for entry in iv_history:
        if isinstance(entry, Decimal):
            continue
        ts, iv = entry
        day = ts.astimezone(IST).date() if isinstance(ts, datetime) else None
        if day is None or (before_day is not None and day >= before_day):
            continue
        by_day[day] = iv
    return [by_day[d] for d in sorted(by_day)]


def _round_trip_charges(
    legs: list[StrategyLegBlueprint],
    *,
    spot: Decimal,
    hold_to_expiry: bool,
) -> Decimal:
    """Single per-leg round-trip charge figure, mirroring live (H1/H2)."""
    specs = [
        LegChargeSpec(
            side=leg.side,
            entry_price=leg.entry_price,
            quantity=leg.lot_size * max(1, leg.lots),
            option_type=leg.option_type if leg.option_type in {"CE", "PE"} else None,
            strike_price=leg.strike_price,
            spot_price=spot,
            hold_to_expiry=hold_to_expiry,
        )
        for leg in legs
    ]
    return calculate_round_trip_charges(specs, asset_class="OPTIONS").total_charges_inr


def build_pit_strikes(
    visible_opts: list[HistoricalOptionBar],
    *,
    spot: Decimal,
    expiry_dt: date,
    as_of_utc: datetime,
    cache: dict[tuple[datetime, date], list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Build live-format chain strike rows from point-in-time historical bars.

    Greeks/IV are solved from each bar's mid price with the same BSM module
    the live enriched chain uses, so delta-targeted leg assembly behaves
    identically to live. Per-strike net GEX follows the live analyzer's
    dealer convention (gamma·OI·lot·spot²·0.01, CE positive, PE negative).
    Results are cacheable per (timestamp, expiry): the same bar is evaluated
    repeatedly across walk-forward folds and sensitivity variants.
    """
    cache_key = (as_of_utc, expiry_dt)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    by_strike: dict[Decimal, dict[str, Any]] = {}
    for bar in visible_opts:
        if bar.expiry_date != expiry_dt:
            continue
        # Defensive PIT guard: never let a bar timestamped after the
        # evaluation instant into the chain, even if the caller passed
        # unfiltered contracts.
        bar_ts = bar.bar_ts_utc
        if bar_ts.tzinfo is None:
            bar_ts = bar_ts.replace(tzinfo=UTC)
        if bar_ts > as_of_utc:
            continue
        row = by_strike.setdefault(bar.strike_price, {"strike_price": bar.strike_price})
        mid = (bar.bid_price + bar.ask_price) / Decimal("2")
        if mid <= Decimal("0"):
            mid = bar.close_price
        greeks = compute_option_greeks(
            spot_price=spot,
            strike_price=bar.strike_price,
            expiry_date=bar.expiry_date,
            option_type=bar.option_type,
            market_price=mid if mid > Decimal("0") else None,
            as_of_utc=as_of_utc,
        )
        liq_score, _ = score_contract_liquidity(
            bid_price=bar.bid_price,
            ask_price=bar.ask_price,
            volume=int(bar.volume),
            open_interest=int(bar.open_interest),
        )
        row[bar.option_type] = {
            "token": bar.trading_symbol,
            "trading_symbol": bar.trading_symbol,
            "ltp": str(bar.close_price),
            "bid_price": str(bar.bid_price),
            "ask_price": str(bar.ask_price),
            "lot_size": int(bar.lot_size),
            "liquidity_score": str(liq_score),
            "delta": str(greeks.delta),
            "gamma": str(greeks.gamma),
            "theta": str(greeks.theta_per_day),
            "vega": str(greeks.vega_per_1pct),
            "prob_itm": str(greeks.prob_itm),
            "implied_volatility": (
                str(greeks.implied_volatility) if greeks.implied_volatility is not None else None
            ),
            "iv": str(greeks.implied_volatility) if greeks.implied_volatility is not None else None,
            "open_interest": int(bar.open_interest),
            "volume": int(bar.volume),
        }
    strikes = [by_strike[k] for k in sorted(by_strike)]
    if strikes:
        atm = min(strikes, key=lambda r: abs(Decimal(str(r["strike_price"])) - spot))
        atm["is_atm"] = True
    for row in strikes:
        strike_gex = Decimal("0.00")
        for opt in ("CE", "PE"):
            cell = row.get(opt)
            if not cell:
                continue
            gex_val = (
                Decimal(str(cell["gamma"]))
                * Decimal(int(cell["open_interest"]))
                * Decimal(int(cell["lot_size"]))
                * spot
                * spot
                * Decimal("0.01")
            ).quantize(Decimal("0.01"))
            if opt == "PE":
                gex_val = -gex_val
            cell["gex"] = str(gex_val)
            strike_gex += gex_val
        row["net_gex"] = str(strike_gex.quantize(Decimal("0.01")))
    if cache is not None:
        cache[cache_key] = strikes
    return strikes


def atm_iv_from_strikes(strikes: list[dict[str, Any]]) -> Decimal | None:
    for row in strikes:
        if row.get("is_atm"):
            ivs = []
            for opt in ("CE", "PE"):
                cell = row.get(opt) or {}
                raw = cell.get("implied_volatility")
                if raw is not None:
                    ivs.append(Decimal(str(raw)))
            if ivs:
                return (sum(ivs) / Decimal(len(ivs))).quantize(Decimal("0.01"))
    return None


def pit_chain_context(
    visible_opts: list[HistoricalOptionBar],
    *,
    spot: Decimal,
    expiry_dt: date,
    as_of_utc: datetime,
    cache: dict[tuple[datetime, date], list[dict[str, Any]]] | None = None,
    context_cache: dict[tuple[datetime, date], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Strikes + microstructure + max pain + ATM IV for one (bar, expiry), cached.

    Max pain is O(strikes²) with Decimal arithmetic; caching it alongside the
    strikes build keeps walk-forward folds from recomputing it per evaluation.
    """
    key = (as_of_utc, expiry_dt)
    if context_cache is not None and key in context_cache:
        return context_cache[key]
    strikes = build_pit_strikes(visible_opts, spot=spot, expiry_dt=expiry_dt, as_of_utc=as_of_utc, cache=cache)
    ctx = {
        "strikes": strikes,
        "micro": _chain_microstructure(strikes, spot),
        "max_pain": calculate_max_pain_strike(strikes),
        "atm_iv": atm_iv_from_strikes(strikes),
    }
    if context_cache is not None:
        context_cache[key] = ctx
    return ctx


def atm_iv_at_bar(
    visible_opts: list[HistoricalOptionBar], *, spot: Decimal, as_of_utc: datetime
) -> Decimal | None:
    """ATM IV for the near expiry at one bar (feeds the PIT IV-percentile history)."""
    if not visible_opts or spot <= Decimal("0"):
        return None
    near_expiry = min(o.expiry_date for o in visible_opts)
    atm_k = min(
        (o.strike_price for o in visible_opts if o.expiry_date == near_expiry),
        key=lambda k: abs(k - spot),
        default=None,
    )
    if atm_k is None:
        return None
    ivs: list[Decimal] = []
    for bar in visible_opts:
        if bar.expiry_date != near_expiry or bar.strike_price != atm_k:
            continue
        mid = (bar.bid_price + bar.ask_price) / Decimal("2")
        if mid <= Decimal("0"):
            mid = bar.close_price
        if mid <= Decimal("0"):
            continue
        greeks = compute_option_greeks(
            spot_price=spot,
            strike_price=bar.strike_price,
            expiry_date=bar.expiry_date,
            option_type=bar.option_type,
            market_price=mid,
            as_of_utc=as_of_utc,
        )
        if greeks.implied_volatility is not None:
            ivs.append(greeks.implied_volatility)
    if not ivs:
        return None
    return (sum(ivs) / Decimal(len(ivs))).quantize(Decimal("0.01"))


def _chain_microstructure(strikes: list[dict[str, Any]], spot: Decimal) -> dict[str, Any]:
    """GEX / flip / walls / PCR / skew with the live analyzer's conventions."""
    total_ce_oi = 0
    total_pe_oi = 0
    total_net_gex = Decimal("0.00")
    strike_gex_pairs: list[tuple[Decimal, Decimal]] = []
    call_oi_ranked: list[tuple[int, Decimal]] = []
    put_oi_ranked: list[tuple[int, Decimal]] = []
    call_25d: list[tuple[float, Decimal]] = []
    put_25d: list[tuple[float, Decimal]] = []
    for row in strikes:
        k = Decimal(str(row["strike_price"]))
        strike_gex = Decimal(str(row.get("net_gex") or "0.00"))
        total_net_gex += strike_gex
        strike_gex_pairs.append((k, strike_gex))
        for opt in ("CE", "PE"):
            cell = row.get(opt)
            if not cell:
                continue
            oi = int(cell.get("open_interest") or 0)
            if opt == "CE":
                total_ce_oi += oi
                call_oi_ranked.append((oi, k))
            else:
                total_pe_oi += oi
                put_oi_ranked.append((oi, k))
            if cell.get("delta") is not None and cell.get("implied_volatility") is not None:
                dist = abs(abs(float(cell["delta"])) - 0.25)
                iv_dec = Decimal(str(cell["implied_volatility"]))
                (call_25d if opt == "CE" else put_25d).append((dist, iv_dec))
    gamma_flip: Decimal | None = None
    best_flip_dist: Decimal | None = None
    for idx in range(len(strike_gex_pairs) - 1):
        k1, g1 = strike_gex_pairs[idx]
        k2, g2 = strike_gex_pairs[idx + 1]
        if (g1 <= 0 <= g2) or (g1 >= 0 >= g2):
            mid_k = ((k1 + k2) / Decimal("2")).quantize(Decimal("0.01"))
            flip_dist = abs(mid_k - spot)
            if best_flip_dist is None or flip_dist < best_flip_dist:
                best_flip_dist = flip_dist
                gamma_flip = mid_k
    call_oi_ranked.sort(key=lambda x: x[0], reverse=True)
    put_oi_ranked.sort(key=lambda x: x[0], reverse=True)
    pcr = (Decimal(total_pe_oi) / Decimal(total_ce_oi)) if total_ce_oi > 0 else None
    ce25 = min(call_25d, key=lambda x: x[0])[1] if call_25d else None
    pe25 = min(put_25d, key=lambda x: x[0])[1] if put_25d else None
    skew = (pe25 - ce25).quantize(Decimal("0.01")) if (pe25 is not None and ce25 is not None) else None
    return {
        "total_net_gex": total_net_gex.quantize(Decimal("0.01")),
        "gamma_flip_strike": gamma_flip,
        "oi_resistance_strike": call_oi_ranked[0][1] if call_oi_ranked else None,
        "oi_support_strike": put_oi_ranked[0][1] if put_oi_ranked else None,
        "oi_resistance_walls": [str(k) for _, k in call_oi_ranked[:3]],
        "oi_support_walls": [str(k) for _, k in put_oi_ranked[:3]],
        "pcr_oi": pcr.quantize(Decimal("0.0001")) if pcr is not None else None,
        "iv_skew_25d": skew,
    }


def _entry_rule_failures(
    *,
    spec: StrategySpec,
    legs: list[StrategyLegBlueprint],
    indicators: Any,
    quant_ctx: QuantEdgeContext,
    direction: str,
    spot: Decimal,
    strat_dte: int,
    gamma_blast_meta: dict[str, Any] | None,
) -> list[str]:
    """Entry-rule evaluation mirroring generate_candidates semantics exactly."""
    failures: list[str] = []
    rules = spec.entry_rules or {}
    if spec.min_dte_days > 0 and strat_dte < spec.min_dte_days:
        failures.append(f"ENTRY_MIN_DTE_{spec.min_dte_days}")
    if rules.get("max_dte_days") is not None and strat_dte > int(rules["max_dte_days"]):
        failures.append(f"ENTRY_MAX_DTE_{int(rules['max_dte_days'])}")
    if spec.strategy_code == "EXPIRY_GAMMA_BLAST" and gamma_blast_meta is not None:
        gb = gamma_blast_meta
        if rules.get("require_directional_breakout") and not gb.get("has_breakout"):
            failures.append("ENTRY_NO_DIRECTIONAL_BREAKOUT")
        if rules.get("min_accelerators") is not None and int(gb.get("accelerators_count") or 0) < int(
            rules["min_accelerators"]
        ):
            failures.append("ENTRY_GAMMA_BLAST_MIN_ACCELERATORS")
        if rules.get("require_gamma_blast_window") and not gb.get("time_window_ok"):
            failures.append("ENTRY_OUTSIDE_GAMMA_BLAST_WINDOW")
        if not gb.get("next_wall_clear", True):
            failures.append("ENTRY_NEXT_WALL_BLOCKED")
        if gb.get("vwap_stretch_ok") is False:
            failures.append("ENTRY_VWAP_STRETCHED")
        if gb.get("mtf_aligned") is False:
            failures.append("ENTRY_MTF_DIVERGENT")
        if gb.get("breadth_aligned") is False:
            failures.append("ENTRY_BREADTH_DIVERGENT")
        if gb.get("convexity_ok") is False:
            failures.append("ENTRY_POOR_GAMMA_THETA_CONVEXITY")
        if gb.get("rolling_oi_velocity_ok") is False:
            failures.append("ENTRY_STALE_OR_OPPOSING_ROLLING_OI")
    adx_f = float(indicators.adx_14) if getattr(indicators, "adx_14", None) is not None else 18.0
    rsi_f = float(indicators.rsi_14) if getattr(indicators, "rsi_14", None) is not None else 50.0
    vr_f = float(indicators.volume_ratio) if getattr(indicators, "volume_ratio", None) is not None else 1.0
    if rules.get("min_adx") is not None and adx_f < float(rules["min_adx"]):
        failures.append("ENTRY_LOW_ADX")
    if rules.get("max_adx") is not None and adx_f > float(rules["max_adx"]):
        failures.append("ENTRY_HIGH_ADX_FOR_RANGE")
    if direction == "BULLISH" and rules.get("rsi_max") is not None and rsi_f > float(rules["rsi_max"]):
        failures.append("ENTRY_RSI_OVERBOUGHT_CHASE")
    if direction == "BEARISH" and rules.get("rsi_min") is not None and rsi_f < float(rules["rsi_min"]):
        failures.append("ENTRY_RSI_OVERSOLD_CHASE")
    if rules.get("volume_ratio_min") is not None and vr_f < float(rules["volume_ratio_min"]):
        failures.append("ENTRY_LOW_VOLUME_EXPANSION")
    if rules.get("orb_breakout") and str((getattr(indicators, "orb", None) or {}).get("status") or "") not in {
        "ORB_BULLISH",
        "ORB_BEARISH",
    }:
        failures.append("ENTRY_NO_ORB_BREAKOUT")
    if rules.get("negative_gex") and quant_ctx.total_net_gex is not None and quant_ctx.total_net_gex >= Decimal("0"):
        failures.append("ENTRY_REQUIRES_NEGATIVE_GEX")
    vwap = getattr(indicators, "vwap", None)
    if rules.get("max_vwap_dist_pct") is not None and vwap and spot > 0:
        if abs(float(spot - vwap)) / float(spot) * 100.0 > float(rules["max_vwap_dist_pct"]):
            failures.append("ENTRY_EXTENDED_FROM_VWAP")
    bbw = getattr(indicators, "bb_width_pct", None)
    if rules.get("max_bb_width_pct") is not None and bbw is not None and float(bbw) > float(rules["max_bb_width_pct"]):
        failures.append("ENTRY_BB_NOT_COMPRESSED")
    if spec.strategy_code == "CALENDAR_IV_TERM_SPREAD":
        ts_val = float(quant_ctx.iv_term_spread) if quant_ctx.iv_term_spread is not None else 0.0
        if ts_val < float(rules.get("min_iv_term_spread", 1.0)):
            failures.append("ENTRY_TERM_SPREAD_BELOW_MIN")
        cal_debit = legs[1].entry_price - legs[0].entry_price if len(legs) == 2 else None
        if cal_debit is not None and cal_debit < Decimal(str(rules.get("min_net_debit", 5.0))):
            failures.append("ENTRY_CALENDAR_DEBIT_INVALID")
    if spec.strategy_code == "SKEWED_IV_CREDIT_SPREAD":
        skew_abs = abs(float(quant_ctx.iv_skew_25d)) if quant_ctx.iv_skew_25d is not None else 0.0
        if skew_abs < float(rules.get("min_abs_skew_25d", 2.0)):
            failures.append("ENTRY_SKEW_INSUFFICIENT")
    if spec.strategy_code == "MEAN_REVERSION_VWAP_CONDOR":
        vp_pos = str((getattr(indicators, "volume_profile", None) or {}).get("price_position") or "")
        if quant_ctx.vwap_cross_count_12 < 2 and vp_pos != "INSIDE_VA":
            failures.append("ENTRY_REQUIRES_VWAP_CHOP_OR_INSIDE_VA")
    for leg in legs:
        if leg.bid_price and leg.ask_price and leg.entry_price > 0:
            sp_pct = float((leg.ask_price - leg.bid_price) / leg.entry_price * Decimal("100"))
            if sp_pct > float(spec.max_spread_pct):
                failures.append("ENTRY_WIDE_BID_ASK_SPREAD")
                break
    return failures


@dataclass(slots=True)
class LiveCandidateDecision:
    accepted: bool
    decision: str  # CANDIDATE / WAIT / VETOED / CAPITAL_INFEASIBLE / NO_LEGS / REGIME_INELIGIBLE
    picked_legs: list[tuple[str, HistoricalOptionBar]] = field(default_factory=list)
    blueprints: list[StrategyLegBlueprint] = field(default_factory=list)
    direction: str = "NEUTRAL"
    quality_score: Decimal = Decimal("0.00")
    veto_reasons: list[str] = field(default_factory=list)
    expected_value_inr: Decimal | None = None
    prob_of_profit_pct: Decimal | None = None
    max_loss_per_lot_inr: Decimal = Decimal("0.00")
    max_profit_per_lot_inr: Decimal | None = None
    margin_per_lot_inr: Decimal = Decimal("0.00")
    lots: int = 0
    capital_feasible: bool = False
    atm_iv_pct: Decimal | None = None
    stop_loss_price: Decimal | None = None
    target_price: Decimal | None = None
    net_entry_price: Decimal | None = None
    is_short_vol: bool = False
    diagnostics: dict[str, Any] = field(default_factory=dict)


def _price_generic_candidate(
    *,
    spec: StrategySpec,
    legs: list[StrategyLegBlueprint],
    payoff_max_loss: Decimal | None,
    payoff_max_profit: Decimal | None,
    payoff_rr: Decimal | None,
    total_charges: Decimal,
    margin_total: Decimal,
    spot: Decimal,
    atr_val: Decimal,
    quant_ctx: QuantEdgeContext,
    direction: str,
    remaining_em_pts: Decimal | None,
) -> tuple[Decimal, Decimal, Decimal, Decimal | None, Decimal, Decimal, Decimal, Decimal]:
    """Mirror of the live per-structure SL/target/max-loss pricing conventions.

    Returns (net_entry, sl_px, tgt_px, max_profit_lot, max_loss_lot, rr,
    stop_risk_lot, premium_at_risk_lot). Long-option max loss is
    premium-at-risk (H7), mirroring live.
    """
    first_leg = legs[0]
    net_entry = sum(
        (
            (
                leg.entry_price * Decimal(max(1, leg.lots))
                if leg.side == "BUY"
                else -leg.entry_price * Decimal(max(1, leg.lots))
            )
            for leg in legs
        ),
        Decimal("0.00"),
    )
    if len(legs) == 1:
        delta_abs = abs(float(first_leg.delta)) if first_leg.delta is not None else 0.50
        spot_risk = min(spot * Decimal("0.0085"), max(spot * Decimal("0.0025"), atr_val * Decimal("1.2")))
        raw_opt_stop = (spot_risk * Decimal(str(max(0.25, delta_abs)))) / max(Decimal("1.00"), first_leg.entry_price)
        if spec.strategy_code == "EXPIRY_GAMMA_BLAST":
            vol_stop_frac = Decimal("0.25")
            target_rr_mult = Decimal("2.20")
        else:
            vol_stop_frac = min(Decimal("0.25"), max(Decimal("0.14"), raw_opt_stop))
            if spec.trading_style == "SCALPING":
                vol_stop_frac = min(Decimal("0.20"), vol_stop_frac)
            target_rr_mult = Decimal("1.52")
        tgt_mult = Decimal("1.00") + (vol_stop_frac * target_rr_mult)
        sl_px = max(Decimal("0.05"), (first_leg.entry_price * (Decimal("1") - vol_stop_frac)).quantize(Decimal("0.05")))
        tgt_px = (first_leg.entry_price * tgt_mult).quantize(Decimal("0.05"))
        if spec.strategy_code != "EXPIRY_GAMMA_BLAST" and spot > Decimal("0"):
            wall_room: Decimal | None = None
            if direction == "BULLISH" and quant_ctx.oi_resistance_strike and quant_ctx.oi_resistance_strike > spot:
                wall_room = quant_ctx.oi_resistance_strike - spot
            elif direction == "BEARISH" and quant_ctx.oi_support_strike and quant_ctx.oi_support_strike < spot:
                wall_room = spot - quant_ctx.oi_support_strike
            cap_room = wall_room
            if remaining_em_pts is not None and remaining_em_pts > Decimal("0"):
                em_cap = remaining_em_pts * Decimal("1.15")
                cap_room = min(cap_room, em_cap) if cap_room is not None else em_cap
            if cap_room is not None and cap_room > Decimal("0"):
                max_opt_gain = max(
                    first_leg.entry_price * Decimal("0.18"),
                    cap_room * Decimal(str(max(0.30, delta_abs))) * Decimal("0.92"),
                )
                capped_tgt = (first_leg.entry_price + max_opt_gain).quantize(Decimal("0.05"))
                if capped_tgt < tgt_px:
                    tgt_px = max(first_leg.entry_price + Decimal("0.10"), capped_tgt)
        stop_risk_lot = ((first_leg.entry_price - sl_px) * Decimal(first_leg.lot_size)) + total_charges
        premium_at_risk_lot = (first_leg.entry_price * Decimal(first_leg.lot_size)) + total_charges
        max_loss_lot = premium_at_risk_lot
        max_profit_lot = ((tgt_px - first_leg.entry_price) * Decimal(first_leg.lot_size)) - total_charges
        # Managed target/stop RR; sizing + EV hurdle use premium-at-risk.
        rr = (max_profit_lot / stop_risk_lot).quantize(Decimal("0.01")) if stop_risk_lot > 0 else Decimal("0")
        return net_entry, sl_px, tgt_px, max_profit_lot, max_loss_lot, rr, stop_risk_lot, premium_at_risk_lot
    if spec.strategy_code == "LOW_IV_BB_SQUEEZE_STRADDLE" and net_entry > Decimal("0"):
        sl_px = max(Decimal("0.05"), (net_entry * Decimal("0.68")).quantize(Decimal("0.05")))
        tgt_px = (net_entry * Decimal("1.55")).quantize(Decimal("0.05"))
        stop_risk_lot = ((net_entry - sl_px) * Decimal(first_leg.lot_size)) + total_charges
        premium_at_risk_lot = (net_entry * Decimal(first_leg.lot_size)) + total_charges
        max_loss_lot = premium_at_risk_lot
        max_profit_lot = ((tgt_px - net_entry) * Decimal(first_leg.lot_size)) - total_charges
        rr = (max_profit_lot / stop_risk_lot).quantize(Decimal("0.01")) if stop_risk_lot > 0 else Decimal("1.50")
        return net_entry, sl_px, tgt_px, max_profit_lot, max_loss_lot, rr, stop_risk_lot, premium_at_risk_lot
    if spec.strategy_code == "BROKEN_WING_BUTTERFLY":
        bwb_ref = max(Decimal("1.00"), abs(net_entry))
        max_loss_lot = payoff_max_loss or margin_total
        sl_px = max(Decimal("0.05"), (bwb_ref * Decimal("0.55")).quantize(Decimal("0.05")))
        tgt_px = (bwb_ref * Decimal("1.65")).quantize(Decimal("0.05"))
        return (
            net_entry, sl_px, tgt_px, payoff_max_profit, max_loss_lot,
            payoff_rr or Decimal("1.25"), max_loss_lot, max_loss_lot,
        )
    if spec.category == "DEFINED_RISK_SELLING" and net_entry < Decimal("0"):
        credit_px = abs(net_entry)
        sl_px = (credit_px * Decimal("2.00")).quantize(Decimal("0.05"))
        tgt_px = max(Decimal("0.05"), (credit_px * Decimal("0.45")).quantize(Decimal("0.05")))
        max_loss_lot = payoff_max_loss or margin_total
        return (
            net_entry, sl_px, tgt_px, payoff_max_profit, max_loss_lot,
            payoff_rr or Decimal("0.40"), max_loss_lot, max_loss_lot,
        )
    if spec.strategy_code == "EXPIRY_GAMMA_BLAST":
        debit_px = abs(net_entry)
        sl_px = max(Decimal("0.05"), (debit_px * Decimal("0.50")).quantize(Decimal("0.05")))
        tgt_px = max(Decimal("0.05"), (debit_px * Decimal("2.10")).quantize(Decimal("0.05")))
        max_loss_lot = payoff_max_loss or margin_total
        return (
            net_entry, sl_px, tgt_px, payoff_max_profit, max_loss_lot,
            payoff_rr or Decimal("1.50"), max_loss_lot, max_loss_lot,
        )
    debit_px = abs(net_entry)
    sl_px = max(Decimal("0.05"), (debit_px * Decimal("0.55")).quantize(Decimal("0.05")))
    tgt_px = max(Decimal("0.05"), (debit_px * Decimal("1.75")).quantize(Decimal("0.05")))
    max_loss_lot = payoff_max_loss or margin_total
    return (
        net_entry, sl_px, tgt_px, payoff_max_profit, max_loss_lot,
        payoff_rr or Decimal("1.10"), max_loss_lot, max_loss_lot,
    )


def _fast_margin(legs: list[StrategyLegBlueprint], payoff_max_loss: Decimal | None) -> Decimal:
    """Live fast-estimate margin equivalent (broker margin service unavailable PIT)."""
    buy_outlay = sum(
        (leg.entry_price * Decimal(leg.lot_size * max(1, leg.lots)) for leg in legs if leg.side == "BUY"),
        Decimal("0.00"),
    )
    if all(leg.side == "BUY" for leg in legs):
        return buy_outlay.quantize(Decimal("0.01"))
    est_margin = max(buy_outlay, payoff_max_loss or Decimal("0.00"))
    return max(Decimal("5000.00"), est_margin).quantize(Decimal("0.01"))


def evaluate_live_candidate(
    *,
    strategy_code: str,
    regime: Any,
    indicators: Any,
    spot: Decimal,
    visible_opts: list[HistoricalOptionBar],
    hist_bars: list[Any],
    sim_ts_utc: datetime,
    capital_inr: Decimal,
    risk_pct: Decimal,
    max_exposure_pct: Decimal = Decimal("40.00"),
    iv_history: list[Any] | None = None,
    prior_trade_pnls: list[Decimal] | None = None,
    underlying_name: str = "NIFTY",
    strikes_cache: dict[tuple[datetime, date], list[dict[str, Any]]] | None = None,
    context_cache: dict[tuple[datetime, date], dict[str, Any]] | None = None,
    surface_cache: dict[tuple[Any, ...], Any] | None = None,
    daily_hist_bars: list[Any] | None = None,
    bar_minutes: int = 5,
) -> LiveCandidateDecision:
    """Evaluate one strategy at one bar through the live selection stack."""
    settings = get_settings()
    spec = STRATEGY_BY_CODE.get(strategy_code.strip().upper())
    sim_ist = sim_ts_utc.astimezone(IST)
    # Decisions happen at bar close: cutoffs/remaining-move use bar END (H5).
    sim_end_ist = sim_ist + timedelta(minutes=bar_minutes)
    today_ist = sim_ist.date()
    if spec is None:
        return LiveCandidateDecision(accepted=False, decision="UNKNOWN_STRATEGY")
    if regime.regime not in spec.eligible_regimes:
        return LiveCandidateDecision(accepted=False, decision="REGIME_INELIGIBLE")
    if spec.strategy_code == "PAIR_RELATIVE_STRENGTH_SPREAD":
        return LiveCandidateDecision(
            accepted=False, decision="NO_LEGS", veto_reasons=["NO_PEER_CHAIN_IN_BACKTEST"]
        )
    if not visible_opts:
        return LiveCandidateDecision(accepted=False, decision="NO_LEGS")

    expiries = sorted({o.expiry_date for o in visible_opts})
    near_expiry = expiries[0]
    swing_expiry = next(
        (e for e in expiries if (e - today_ist).days >= 2),
        expiries[1] if len(expiries) > 1 else near_expiry,
    )
    use_swing = spec.trading_style == "SWING"
    expiry_dt = swing_expiry if use_swing else near_expiry
    main_ctx = pit_chain_context(
        visible_opts, spot=spot, expiry_dt=expiry_dt, as_of_utc=sim_ts_utc,
        cache=strikes_cache, context_cache=context_cache,
    )
    strikes = main_ctx["strikes"]
    if not strikes:
        return LiveCandidateDecision(accepted=False, decision="NO_LEGS")
    near_ctx = (
        main_ctx
        if expiry_dt == near_expiry
        else pit_chain_context(
            visible_opts, spot=spot, expiry_dt=near_expiry, as_of_utc=sim_ts_utc,
            cache=strikes_cache, context_cache=context_cache,
        )
    )
    near_strikes = near_ctx["strikes"]
    atm_iv = near_ctx["atm_iv"]
    # H10: HV/Parkinson on daily bars and IVP on daily ATM-IV closes,
    # requiring >=20 days — the live bases, not intraday noise.
    daily_bars = resample_daily_bars(daily_hist_bars if daily_hist_bars is not None else hist_bars)
    hv_20 = compute_historical_volatility(daily_bars, window=20, timeframe="1D")
    park_hv = compute_parkinson_volatility(daily_bars, window=20, timeframe="1D")
    ref_hv = park_hv or hv_20
    micro = main_ctx["micro"]

    iv_percentile: Decimal | None = None
    iv_status = "INSUFFICIENT_HISTORY"
    if atm_iv is not None and iv_history is not None:
        closes = daily_iv_closes(iv_history, before_day=today_ist)
        iv_percentile, _ivr, iv_status = compute_iv_percentile_and_rank(
            float(atm_iv), [float(v) for v in closes], min_history=20
        )
    term_spread: Decimal | None = None
    if len(expiries) >= 2:
        far_iv = pit_chain_context(
            visible_opts, spot=spot, expiry_dt=expiries[-1], as_of_utc=sim_ts_utc,
            cache=strikes_cache, context_cache=context_cache,
        )["atm_iv"]
        if far_iv is not None and atm_iv is not None:
            # Live convention: near-expiry ATM IV minus next-expiry ATM IV.
            term_spread = (atm_iv - far_iv).quantize(Decimal("0.01"))

    remaining_em_pts: Decimal | None = None
    if atm_iv is not None and spot > Decimal("0"):
        one_day_em = (spot * (atm_iv / Decimal("100")) / Decimal(str(math.sqrt(252.0)))).quantize(Decimal("0.01"))
        if sim_end_ist.weekday() < 5 and time(9, 15) <= sim_end_ist.time() <= NSE_MARKET_CLOSE:
            close_dt = datetime.combine(sim_end_ist.date(), NSE_MARKET_CLOSE, tzinfo=IST)
            rem_mins = max(15.0, (close_dt - sim_end_ist).total_seconds() / 60.0)
            rem_frac = max(0.22, min(1.0, rem_mins / 390.0))
            remaining_em_pts = (one_day_em * Decimal(str(math.sqrt(rem_frac)))).quantize(Decimal("0.01"))
        else:
            remaining_em_pts = one_day_em

    signal_dir = "NEUTRAL"
    if regime.bias in {"BULLISH", "BEARISH"}:
        signal_dir = regime.bias
    elif getattr(indicators, "breakout_signal", "") == "BULLISH_BREAKOUT":
        signal_dir = "BULLISH"
    elif getattr(indicators, "breakout_signal", "") == "BEARISH_BREAKDOWN":
        signal_dir = "BEARISH"

    quant_ctx = QuantEdgeContext(
        spot_price=spot,
        total_net_gex=micro["total_net_gex"],
        gamma_flip_strike=micro["gamma_flip_strike"],
        max_pain_strike=main_ctx["max_pain"],
        oi_resistance_strike=micro["oi_resistance_strike"],
        oi_support_strike=micro["oi_support_strike"],
        pcr_oi=micro["pcr_oi"],
        iv_skew_25d=micro["iv_skew_25d"],
        iv_term_spread=term_spread,
        iv_percentile=iv_percentile,
        iv_history_status=iv_status,
        parkinson_hv_pct=park_hv,
        adx_14=getattr(indicators, "adx_14", None),
        supertrend_direction=getattr(indicators, "supertrend_direction", None),
        vwap=getattr(indicators, "vwap", None),
        cpr=dict(getattr(indicators, "cpr", None) or {}),
        volume_profile=dict(getattr(indicators, "volume_profile", None) or {}),
        orb_status=str((getattr(indicators, "orb", None) or {}).get("status") or ""),
        expiry_dte_days=max(0, (expiry_dt - today_ist).days),
        macd_histogram=getattr(indicators, "macd_histogram", None),
        vwap_upper_1sd=getattr(indicators, "vwap_upper_1sd", None),
        vwap_lower_1sd=getattr(indicators, "vwap_lower_1sd", None),
        vwap_cross_count_12=int(getattr(indicators, "vwap_cross_count_12", 0) or 0),
        choppiness_index=getattr(indicators, "choppiness_index", None),
        remaining_expected_move_pts=remaining_em_pts,
        is_chop_regime=(
            regime.regime == "SIDEWAYS_RANGE"
            and int(getattr(indicators, "vwap_cross_count_12", 0) or 0) >= 3
        ),
    )

    risk_budget_inr = (capital_inr * risk_pct / Decimal("100")).quantize(Decimal("0.01"))
    max_exposure_inr = (capital_inr * max_exposure_pct / Decimal("100")).quantize(Decimal("0.01"))
    engine = StrategyEngine(_StubBroker())  # type: ignore[arg-type]
    chain_meta: dict[str, Any] = {
        "underlying_name": underlying_name.strip().upper(),
        "signal_direction": signal_dir,
        "spot_price": str(spot),
        "strikes": strikes,
        "expiry_date": expiry_dt.isoformat(),
        "total_net_gex": str(micro["total_net_gex"]),
        "gamma_flip_strike": str(micro["gamma_flip_strike"]) if micro["gamma_flip_strike"] else None,
        "max_pain_strike": str(quant_ctx.max_pain_strike) if quant_ctx.max_pain_strike else None,
        "oi_resistance_strike": str(micro["oi_resistance_strike"]) if micro["oi_resistance_strike"] else None,
        "oi_support_strike": str(micro["oi_support_strike"]) if micro["oi_support_strike"] else None,
        "oi_resistance_walls": micro["oi_resistance_walls"],
        "oi_support_walls": micro["oi_support_walls"],
        "pcr_oi": str(micro["pcr_oi"]) if micro["pcr_oi"] is not None else None,
        "iv_skew_25d": str(micro["iv_skew_25d"]) if micro["iv_skew_25d"] is not None else None,
        "greeks_flow": {},
        "wall_headroom": {},
    }
    vrp_val = (atm_iv - ref_hv).quantize(Decimal("0.01")) if (atm_iv is not None and ref_hv is not None) else None
    base_gamma_blast: dict[str, Any] | None = None
    if spec.strategy_code == "EXPIRY_GAMMA_BLAST":
        base_gamma_blast = evaluate_gamma_blast(
            chain=chain_meta,
            indicators=indicators,
            market_regime=regime.regime,
            direction=signal_dir,
            now_ist=sim_ist,
            iv_percentile=iv_percentile,
            iv_history_status=iv_status,
            vrp_pct=vrp_val,
            mtf_alignment_score=0,
            mtf_bias="",
            constituent_breadth_score=None,
            order_flow_ratio=0.0,
        )
        chain_meta["gamma_blast"] = base_gamma_blast

    direction = regime.bias if regime.bias in {"BULLISH", "BEARISH"} else "NEUTRAL"
    legs: list[StrategyLegBlueprint] = []
    payoff_legs: list[OptionLegSpec] = []
    payoff_breakevens: list[Decimal] = []
    total_charges = Decimal("40.00")
    stop_risk_lot = Decimal("0.00")
    premium_at_risk_lot = Decimal("0.00")
    margin_total = Decimal("0.00")
    net_entry = Decimal("0.00")
    sl_px = Decimal("0.05")
    tgt_px = Decimal("0.05")
    max_loss_lot = Decimal("0.00")
    max_profit_lot: Decimal | None = None
    rr = Decimal("1.00")
    atr_val = getattr(indicators, "atr_14", None) or Decimal("30.00")

    if spec.strategy_code == "CALENDAR_IV_TERM_SPREAD":
        if swing_expiry == near_expiry:
            return LiveCandidateDecision(accepted=False, decision="NO_LEGS", direction=direction, atm_iv_pct=atm_iv)
        far_strikes = pit_chain_context(
            visible_opts, spot=spot, expiry_dt=swing_expiry, as_of_utc=sim_ts_utc,
            cache=strikes_cache, context_cache=context_cache,
        )["strikes"]
        opt_t = "PE" if direction == "BEARISH" else "CE"
        front_row = StrategyEngine._pick_strike_row(near_strikes, 0)
        far_row = StrategyEngine._pick_strike_row(far_strikes, 0)
        if not (front_row and far_row):
            return LiveCandidateDecision(accepted=False, decision="NO_LEGS", direction=direction, atm_iv_pct=atm_iv)
        short_leg = StrategyEngine._build_leg(front_row, opt_t, "SELL", near_expiry)
        long_leg = StrategyEngine._build_leg(far_row, opt_t, "BUY", swing_expiry)
        if not (short_leg and long_leg):
            return LiveCandidateDecision(accepted=False, decision="NO_LEGS", direction=direction, atm_iv_pct=atm_iv)
        legs = [short_leg, long_leg]
        direction = "NEUTRAL"
        total_charges = _round_trip_charges(legs, spot=spot, hold_to_expiry=(near_expiry == today_ist))
        margin_total = _fast_margin(legs, None)
        raw_debit = long_leg.entry_price - short_leg.entry_price
        if raw_debit <= Decimal("0"):
            return LiveCandidateDecision(
                accepted=False, decision="NO_LEGS", direction=direction, atm_iv_pct=atm_iv,
                veto_reasons=["ENTRY_CALENDAR_DEBIT_INVALID"],
            )
        net_debit = max(Decimal("1.00"), raw_debit)
        net_entry = net_debit
        sl_px = max(Decimal("0.05"), (net_debit * Decimal("0.70")).quantize(Decimal("0.05")))
        tgt_px = (net_debit * Decimal("1.35")).quantize(Decimal("0.05"))
        stop_risk_lot = (max(Decimal("0.05"), net_debit - sl_px) * Decimal(long_leg.lot_size)) + total_charges
        premium_at_risk_lot = (net_debit * Decimal(long_leg.lot_size)) + total_charges
        max_loss_lot = premium_at_risk_lot
        max_profit_lot = (max(Decimal("0.05"), tgt_px - net_debit) * Decimal(long_leg.lot_size)) - total_charges
        rr = (max_profit_lot / max_loss_lot).quantize(Decimal("0.01")) if max_loss_lot > 0 else Decimal("0.00")
        payoff_breakevens = [short_leg.strike_price]
    else:
        direction, legs = engine._assemble_legs(
            spec,
            strikes,
            expiry_dt,
            regime.regime,
            regime.bias,
            chain_meta=chain_meta,
            risk_budget_inr=risk_budget_inr,
        )
        if not legs:
            return LiveCandidateDecision(accepted=False, decision="NO_LEGS", direction=direction, atm_iv_pct=atm_iv)
        total_charges = _round_trip_charges(legs, spot=spot, hold_to_expiry=(expiry_dt == today_ist))
        payoff_legs = [
            OptionLegSpec(
                option_type=leg.option_type,
                side=leg.side,
                strike=leg.strike_price,
                premium=leg.entry_price,
                quantity=leg.lot_size * max(1, leg.lots),
            )
            for leg in legs
        ]
        payoff = analyze_strategy_payoff(payoff_legs, estimated_charges_inr=total_charges)
        if not payoff.is_defined_risk:
            return LiveCandidateDecision(
                accepted=False,
                decision="VETOED",
                direction=direction,
                veto_reasons=["UNDEFINED_RISK_STRUCTURE"],
                atm_iv_pct=atm_iv,
            )
        margin_total = _fast_margin(legs, payoff.max_loss_inr)
        payoff_breakevens = payoff.breakevens
        (
            net_entry, sl_px, tgt_px, max_profit_lot, max_loss_lot, rr,
            stop_risk_lot, premium_at_risk_lot,
        ) = _price_generic_candidate(
            spec=spec,
            legs=legs,
            payoff_max_loss=payoff.max_loss_inr,
            payoff_max_profit=payoff.max_profit_inr,
            payoff_rr=payoff.reward_to_risk,
            total_charges=total_charges,
            margin_total=margin_total,
            spot=spot,
            atr_val=atr_val,
            quant_ctx=quant_ctx,
            direction=direction,
            remaining_em_pts=remaining_em_pts,
        )

    strat_dte = max(0, (legs[0].expiry_date - today_ist).days)
    spec_gamma_blast: dict[str, Any] | None = None
    if spec.strategy_code == "EXPIRY_GAMMA_BLAST":
        spec_gamma_blast = evaluate_gamma_blast(
            chain=chain_meta,
            indicators=indicators,
            market_regime=regime.regime,
            direction=direction,
            now_ist=sim_ist,
            iv_percentile=iv_percentile,
            iv_history_status=iv_status,
            vrp_pct=vrp_val,
            mtf_alignment_score=0,
            mtf_bias="",
            constituent_breadth_score=None,
            order_flow_ratio=0.0,
            selected_strike=legs[0].strike_price if legs else None,
        )
    entry_failures = _entry_rule_failures(
        spec=spec,
        legs=legs,
        indicators=indicators,
        quant_ctx=quant_ctx,
        direction=direction,
        spot=spot,
        strat_dte=strat_dte,
        gamma_blast_meta=spec_gamma_blast,
    )

    # Honest breakeven POP from IV (H3/H4): missing IV leaves POP None and
    # the scorer vetoes EXPECTANCY_UNAVAILABLE — no fabricated 50%.
    _pop_t_years = max(
        1e-4, time_to_expiry_years(legs[0].expiry_date, as_of_utc=sim_end_ist.astimezone(UTC))
    )
    _net_greeks, pop_pct = StrategyEngine._compute_portfolio_greeks_and_pop(
        legs,
        spec.strategy_code,
        payoff_legs=payoff_legs,
        spot_price=spot,
        vol_pct=float(atm_iv) if atm_iv is not None else None,
        t_expiry_years=_pop_t_years,
        estimated_charges_inr=total_charges,
    )
    # Round-trip slippage with short-vol exit widening, mirroring live (H4).
    _is_sv_slip = is_short_vol_strategy(
        strategy_code=spec.strategy_code,
        category=spec.category,
        side=legs[0].side if len(legs) == 1 else None,
        is_defined_risk=spec.is_defined_risk,
    )
    _exit_widen = settings.short_vol_exit_spread_widening_factor if _is_sv_slip else Decimal("1.00")
    _entry_slip = sum(
        (
            (leg.ask_price - leg.bid_price) * Decimal("0.50") * Decimal(leg.lot_size * max(1, leg.lots))
            for leg in legs
            if leg.ask_price is not None and leg.bid_price is not None and leg.ask_price > leg.bid_price
        ),
        Decimal("0.00"),
    )
    est_slippage_inr = (_entry_slip * (Decimal("1.00") + _exit_widen)).quantize(Decimal("0.01"))

    surface_stats = None
    # Gross managed TP/SL caps for every structure (surface + calibrated
    # gate + cost coverage share one gross win/loss definition, M11).
    sl_cap_inr = max_loss_lot
    tp_target_inr: Decimal | None = None
    qty_0 = Decimal(legs[0].lot_size * max(1, legs[0].lots))
    if len(legs) == 1:
        tp_target_inr = max(Decimal("1.00"), (tgt_px - legs[0].entry_price) * qty_0)
        sl_cap_inr = max(Decimal("1.00"), (legs[0].entry_price - sl_px) * qty_0)
    elif spec.category == "DEFINED_RISK_SELLING" and net_entry < Decimal("0"):
        tp_target_inr = max(Decimal("1.00"), abs(net_entry) * Decimal("0.50") * qty_0)
        sl_cap_inr = max(Decimal("1.00"), abs(net_entry) * Decimal("1.00") * qty_0)
    elif net_entry > Decimal("0"):
        raw_tp = (tgt_px - net_entry) * qty_0
        raw_sl = (net_entry - sl_px) * qty_0
        tp_target_inr = max(
            Decimal("1.00"), min(max_profit_lot, raw_tp) if max_profit_lot is not None else raw_tp
        )
        sl_cap_inr = max(Decimal("1.00"), min(max_loss_lot, raw_sl))
    else:
        tp_target_inr = max_profit_lot or (max_loss_lot * max(Decimal("0.50"), rr))
        sl_cap_inr = max_loss_lot
    iv_surf: dict[Decimal, float] = {}
    t_exp_yrs: float | None = None
    hold_mins = int(spec.max_holding_minutes or 180)
    trend_drift_diag: float | None = None
    if payoff_legs and all(ls.option_type in {"CE", "PE"} for ls in payoff_legs):
        for row_s in strikes:
            k_s = Decimal(str(row_s["strike_price"]))
            ivs_here = []
            for opt_k in ("CE", "PE"):
                cell = row_s.get(opt_k)
                if isinstance(cell, dict) and cell.get("implied_volatility") is not None:
                    ivs_here.append(float(cell["implied_volatility"]))
            if ivs_here and k_s > Decimal("0"):
                iv_surf[k_s] = sum(ivs_here) / len(ivs_here)
        active_expiry_dt = legs[0].expiry_date
        eff_now_utc = sim_end_ist.astimezone(UTC).replace(second=0, microsecond=0)
        # Single ACT/365 clock to the 15:30 expiry (M2), expiry day included.
        t_exp_yrs = max(1e-4, time_to_expiry_years(active_expiry_dt, as_of_utc=eff_now_utc))
        # Trend drift is a non-gating diagnostic only (H4): gating EV below
        # uses risk-neutral drift (physical_drift_annual=None), exactly
        # like the live engine.
        if direction in {"BULLISH", "BEARISH"} and atm_iv is not None:
            dir_sign = 1.0 if direction == "BULLISH" else -1.0
            regime_aligned = (direction == "BULLISH" and regime.bias == "BULLISH") or (
                direction == "BEARISH" and regime.bias == "BEARISH"
            )
            k_edge = 0.14 if regime_aligned else (-0.10 if regime.bias in {"BULLISH", "BEARISH"} else 0.0)
            t_hold_est = min(t_exp_yrs, holding_years_act365(hold_mins))
            trend_drift_diag = (
                0.068 + dir_sign * k_edge * max(0.05, float(atm_iv) / 100.0) / math.sqrt(max(1e-5, t_hold_est))
            )
        # H3 fail-closed: no surface and no ATM IV -> no surface EV.
        if iv_surf or atm_iv is not None:
            surface_key = (
                sim_ts_utc,
                spec.strategy_code,
                direction,
                tuple((leg.trading_symbol, leg.side, str(leg.entry_price), leg.lots) for leg in legs),
                str(total_charges),
                str(est_slippage_inr),
                str(sl_cap_inr),
                str(tp_target_inr),
            )
            if surface_cache is not None and surface_key in surface_cache:
                surface_stats = surface_cache[surface_key]
            else:
                surface_stats = compute_surface_implied_pop_and_ev(
                    legs=payoff_legs,
                    spot_price=spot,
                    t_expiry_years=t_exp_yrs,
                    surface_iv_by_strike=iv_surf,
                    fallback_iv_pct=float(atm_iv) if atm_iv is not None else None,
                    estimated_charges_inr=total_charges,
                    estimated_slippage_inr=est_slippage_inr,
                    stop_loss_inr=sl_cap_inr,
                    target_profit_inr=tp_target_inr,
                    max_holding_minutes=hold_mins,
                    physical_drift_annual=None,
                    realized_vol_pct=float(ref_hv) if (ref_hv is not None and ref_hv > Decimal("0")) else None,
                )
                if surface_cache is not None:
                    surface_cache[surface_key] = surface_stats
            pop_pct = surface_stats.surface_pop_pct

    be_dist_pts: Decimal | None = None
    if payoff_breakevens and spot > Decimal("0"):
        be_dist_pts = min(abs(be - spot) for be in payoff_breakevens).quantize(Decimal("0.01"))

    scoring_ev_inr: Decimal | None
    ev_inr: Decimal | None
    if surface_stats is not None:
        # Surface EV nets round-trip charges + slippage; scoring_ev re-adds
        # slippage for the scorer's own deduction (counted once net).
        ev_inr = surface_stats.managed_ev_inr
        scoring_ev_inr = (surface_stats.managed_ev_inr + est_slippage_inr).quantize(Decimal("0.01"))
    elif pop_pct is not None:
        pop_frac = pop_pct / Decimal("100")
        if spec.category == "DEFINED_RISK_SELLING" and net_entry < Decimal("0") and legs:
            est_win_inr = (abs(net_entry) * Decimal("0.55") * Decimal(legs[0].lot_size)) - total_charges
            est_stop_inr = (abs(net_entry) * Decimal("1.00") * Decimal(legs[0].lot_size)) + total_charges
        else:
            est_win_inr = max_profit_lot if max_profit_lot is not None else max_loss_lot
            est_stop_inr = max_loss_lot
        scoring_ev_inr = ((pop_frac * est_win_inr) - ((Decimal("1") - pop_frac) * est_stop_inr)).quantize(
            Decimal("0.01")
        )
        ev_inr = (scoring_ev_inr - est_slippage_inr).quantize(Decimal("0.01"))
    else:
        # No honest POP/EV (H4): unavailable, never a fabricated 50%.
        scoring_ev_inr = None
        ev_inr = None
    ev_source = "MANAGED_EXIT_DISTRIBUTION"

    # PIT journal equivalents of the live historical-performance lookups.
    hist_exp: Decimal | None = None
    hist_pf: Decimal | None = None
    prior = list(prior_trade_pnls or [])
    if len(prior) >= 5:
        window = prior[-50:]
        wins = sum((p for p in window if p > Decimal("0")), Decimal("0.00"))
        losses = abs(sum((p for p in window if p < Decimal("0")), Decimal("0.00")))
        hist_exp = (sum(window, Decimal("0.00")) / Decimal(len(window))).quantize(Decimal("0.01"))
        hist_pf = (wins / losses).quantize(Decimal("0.01")) if losses > Decimal("0") else Decimal("2.50")
    if len(prior) >= 10:
        measured_ev = (sum(prior, Decimal("0.00")) / Decimal(len(prior))).quantize(Decimal("0.01"))
        ev_inr = measured_ev
        scoring_ev_inr = (ev_inr + est_slippage_inr).quantize(Decimal("0.01"))
        ev_source = "BACKTEST_JOURNAL_PIT"

    hedge_rec = False
    hedge_reasons: list[str] = []
    if iv_status == "VALID" and iv_percentile is not None and float(iv_percentile) >= 60.0:
        hedge_rec = True
        hedge_reasons.append(f"IVP={iv_percentile}%>=60")
    if spot > Decimal("0") and direction in {"BULLISH", "BEARISH"}:
        if direction == "BULLISH" and quant_ctx.oi_resistance_strike and quant_ctx.oi_resistance_strike > spot:
            w_pct = float((quant_ctx.oi_resistance_strike - spot) / spot * Decimal("100"))
            if w_pct < 0.75:
                hedge_rec = True
                hedge_reasons.append(f"CALL_WALL_{w_pct:.2f}%<0.75%")
        elif direction == "BEARISH" and quant_ctx.oi_support_strike and quant_ctx.oi_support_strike < spot:
            w_pct = float((spot - quant_ctx.oi_support_strike) / spot * Decimal("100"))
            if w_pct < 0.75:
                hedge_rec = True
                hedge_reasons.append(f"PUT_WALL_{w_pct:.2f}%<0.75%")

    quant_ctx.expected_value_inr = scoring_ev_inr
    quant_ctx.prob_of_profit_pct = pop_pct
    quant_ctx.risk_budget_inr = risk_budget_inr
    quant_ctx.breakeven_distance_pts = be_dist_pts
    quant_ctx.estimated_slippage_inr = est_slippage_inr
    # C3 parity: hurdle denominator is true max loss; managed risk separate.
    managed_risk_lot = max_loss_lot
    if len(legs) > 1 and sl_cap_inr > Decimal("0"):
        managed_risk_lot = min(max_loss_lot, (sl_cap_inr + total_charges).quantize(Decimal("0.01")))
    quant_ctx.max_loss_per_lot_inr = max_loss_lot
    quant_ctx.managed_risk_per_lot_inr = managed_risk_lot
    quant_ctx.stop_risk_per_lot_inr = stop_risk_lot if stop_risk_lot > Decimal("0") else max_loss_lot
    quant_ctx.premium_at_risk_per_lot_inr = (
        premium_at_risk_lot if premium_at_risk_lot > Decimal("0") else max_loss_lot
    )
    small_capital = capital_inr < settings.small_account_capital_threshold_inr
    quant_ctx.min_expectancy_ratio = (
        settings.small_account_expectancy_ratio if small_capital else settings.min_expectancy_to_max_loss_ratio
    )
    # Cost-coverage + calibrated-EV gates, mirroring live (H4).
    _cost_passed, cost_ratio, _cost_detail = evaluate_cost_coverage_gate(
        round_trip_charges_inr=total_charges,
        slippage_estimate_inr=_entry_slip,
        target_profit_inr=tp_target_inr,
        round_trip_slippage_inr=est_slippage_inr,
    )
    quant_ctx.round_trip_cost_inr = (total_charges + est_slippage_inr).quantize(Decimal("0.01"))
    quant_ctx.target_profit_inr = tp_target_inr
    quant_ctx.cost_coverage_ratio = cost_ratio
    quant_ctx.cost_coverage_max_ratio = settings.cost_coverage_max_ratio
    cal_gate = evaluate_calibrated_expectancy_gate(
        features={
            "strategy_code": spec.strategy_code,
            "market_regime": regime.regime,
            "direction": direction,
            "prob_of_profit_pct": float(pop_pct) if pop_pct is not None else None,
            "expected_value_inr": float(scoring_ev_inr) if scoring_ev_inr is not None else None,
            "max_loss_per_lot_inr": float(max_loss_lot),
            "reward_to_risk": float(rr),
            "cost_coverage_ratio": float(cost_ratio) if cost_ratio is not None else None,
            "iv_percentile": float(iv_percentile) if iv_percentile is not None else None,
            "dte_days": strat_dte,
            "leg_count": len(legs),
        },
        win_inr=tp_target_inr or Decimal("0.00"),
        loss_inr=sl_cap_inr,
        round_trip_cost_inr=quant_ctx.round_trip_cost_inr,
        max_loss_inr=max_loss_lot,
        min_ratio=quant_ctx.min_expectancy_ratio,
    )
    quant_ctx.calibration_status = str(cal_gate["calibration_status"])
    quant_ctx.calibrated_probability = cal_gate["calibrated_probability"]
    quant_ctx.calibrated_ev_inr = cal_gate["calibrated_ev_inr"]
    # PIT-journal quarantine parity: negative measured expectancy at
    # n>=10 quarantines the strategy/regime, mirroring the live
    # learning-scoreboard quarantine.
    if len(prior) >= 10:
        prior_ev = (sum(prior, Decimal("0.00")) / Decimal(len(prior))).quantize(Decimal("0.01"))
        if prior_ev < Decimal("0"):
            quant_ctx.quarantined = True
            quant_ctx.quarantine_reason = f"QUARANTINED_{spec.strategy_code}_IN_{regime.regime}"
    quant_ctx.hedge_upgrade_recommended = hedge_rec
    quant_ctx.hedge_upgrade_reason = ", ".join(hedge_reasons) if hedge_reasons else None
    quant_ctx.gamma_blast_accelerators = (
        int(spec_gamma_blast["accelerators_count"]) if spec_gamma_blast is not None else 0
    )
    quant_ctx.gamma_blast_active = bool(spec_gamma_blast["active"]) if spec_gamma_blast is not None else False
    quant_ctx.gamma_blast_structure = (
        str(spec_gamma_blast["structure_mode"]) if spec_gamma_blast is not None else None
    )
    quant_ctx.gamma_blast_has_short_covering = bool(
        spec_gamma_blast is not None and "OI_WALL_SHORT_COVERING" in (spec_gamma_blast.get("accelerators_met") or [])
    )
    quant_ctx.gamma_blast_confirmation_pts = (
        float(spec_gamma_blast.get("confirmation_edge_pts") or 0.0) if spec_gamma_blast is not None else 0.0
    )
    quant_ctx.entry_rule_failures = entry_failures

    is_sv = is_short_vol_strategy(
        strategy_code=spec.strategy_code,
        category=spec.category,
        side=legs[0].side if len(legs) == 1 else None,
        is_defined_risk=spec.is_defined_risk,
    )
    iv_gate = evaluate_iv_regime_gate(
        is_short_vol=is_sv,
        iv_percentile=iv_percentile,
        iv_history_status=iv_status,
        require_valid_ivp_for_short_vol=False,
        full_min=settings.ivp_short_vol_full_min,
        half_min=settings.ivp_short_vol_half_min,
    )
    phase4_blockers: list[str] = []
    if not iv_gate["allowed"]:
        phase4_blockers.append(str(iv_gate["regime_band"]))
    if strat_dte == 0 and spec.asset_class == "OPTIONS" and sim_end_ist.time() > NSE_0DTE_ENTRY_CUTOFF:
        phase4_blockers.append("ZERO_DTE_AFTER_1330_CUTOFF")
    # Small-account selectivity parity (H4): credit floors, 25k routing,
    # scalp/0DTE shadow proof from the PIT journal.
    if small_capital:
        if spec.category == "DEFINED_RISK_SELLING" and net_entry < Decimal("0"):
            credit_floor = (
                settings.small_account_min_credit_4leg_inr
                if len(legs) >= 4
                else settings.small_account_min_credit_2leg_inr
            )
            if abs(net_entry) < credit_floor:
                phase4_blockers.append("SMALL_ACCOUNT_CREDIT_FLOOR")
        if capital_inr < settings.small_account_tier25k_threshold_inr:
            routed = (
                underlying_name.strip().upper() == "BANKNIFTY"
                or spec.strategy_code in SMALL_ACCOUNT_25K_ALLOWED_CODES
            )
            if not routed:
                phase4_blockers.append("SMALL_ACCOUNT_25K_STRUCTURE_NOT_ROUTED")
        is_scalp = spec.strategy_code in SMALL_ACCOUNT_SCALP_CODES or (spec.category or "").upper() == "SCALPING"
        is_0dte = spec.strategy_code == "EXPIRY_ZERO_DTE_DECAY" or strat_dte == 0
        if is_scalp or is_0dte:
            prior_ev_val = (
                (sum(prior, Decimal("0.00")) / Decimal(len(prior))).quantize(Decimal("0.01"))
                if prior
                else None
            )
            shadow_proven = len(prior) >= 30 and prior_ev_val is not None and prior_ev_val > Decimal("0")
            if not shadow_proven:
                phase4_blockers.append(SCALP_SHADOW_GATE_CODE)
    quant_ctx.phase4_blockers = phase4_blockers

    # Sizing before scoring (M10 parity): CANDIDATE requires capital.
    sleeve_cap_pct = settings.premium_risk_per_trade_pct if is_sv else settings.debit_risk_per_trade_pct
    p4_risk_pct = min(risk_pct, sleeve_cap_pct)
    if strat_dte == 0 and spec.asset_class == "OPTIONS":
        p4_risk_pct = min(p4_risk_pct, settings.zero_dte_risk_budget_pct)
    if iv_gate["allowed"] and Decimal("0.00") < iv_gate["size_multiplier"] < Decimal("1.00"):
        p4_risk_pct = max(Decimal("0.05"), (p4_risk_pct * iv_gate["size_multiplier"]).quantize(Decimal("0.01")))
    sizing = calculate_multi_leg_size(
        capital_inr=capital_inr,
        risk_pct=p4_risk_pct,
        max_loss_per_lot_inr=max_loss_lot,
        lot_size=legs[0].lot_size,
    )
    exposure_ok = margin_total <= max_exposure_inr and margin_total <= capital_inr
    capital_feasible = sizing.lots >= 1 and exposure_ok
    sizing_reason = sizing.reason
    if sizing.lots >= 1 and not exposure_ok:
        sizing_reason = f"MARGIN_{margin_total}_EXCEEDS_EXPOSURE_{max_exposure_inr}"
    quant_ctx.sizing_lots = sizing.lots
    quant_ctx.exposure_ok = exposure_ok

    score_res = score_strategy_candidate(
        spec=spec,
        market_regime=regime.regime,
        legs=legs,
        reward_to_risk=rr,
        atm_iv_pct=atm_iv,
        hv_20_pct=hv_20,
        historical_expectancy_inr=hist_exp,
        historical_profit_factor=hist_pf,
        mtf_alignment_score=0,
        order_flow_ratio=0.0,
        direction=direction,
        quant_context=quant_ctx,
    )
    veto_reasons = list(score_res.breakdown.get("veto_reasons") or [])

    accepted = score_res.status == "CANDIDATE" and capital_feasible
    if accepted:
        decision = "CANDIDATE"
    elif score_res.status == "WAIT_CAPITAL" or (not capital_feasible and score_res.status == "CANDIDATE"):
        decision = "CAPITAL_INFEASIBLE"
    elif veto_reasons:
        decision = "VETOED"
    else:
        decision = "WAIT"

    by_symbol = {o.trading_symbol: o for o in visible_opts}
    picked: list[tuple[str, HistoricalOptionBar]] = []
    for leg in legs:
        bar = by_symbol.get(leg.trading_symbol)
        if bar is None:
            accepted = False
            decision = "NO_LEGS"
            picked = []
            break
        picked.append((leg.side, bar))

    return LiveCandidateDecision(
        accepted=accepted,
        decision=decision,
        picked_legs=picked,
        blueprints=legs,
        direction=direction,
        quality_score=score_res.total_score,
        veto_reasons=veto_reasons,
        expected_value_inr=ev_inr,
        prob_of_profit_pct=pop_pct,
        max_loss_per_lot_inr=max_loss_lot.quantize(Decimal("0.01")),
        max_profit_per_lot_inr=max_profit_lot.quantize(Decimal("0.01")) if max_profit_lot is not None else None,
        margin_per_lot_inr=margin_total,
        lots=sizing.lots if accepted else 0,
        capital_feasible=capital_feasible,
        atm_iv_pct=atm_iv,
        stop_loss_price=sl_px,
        target_price=tgt_px,
        net_entry_price=abs(net_entry).quantize(Decimal("0.05")),
        is_short_vol=is_sv,
        diagnostics={
            "score_breakdown": score_res.breakdown,
            "ev_source": ev_source,
            "entry_rule_failures": entry_failures,
            "phase4_blockers": phase4_blockers,
            "iv_regime_band": iv_gate.get("regime_band"),
            "iv_percentile": str(iv_percentile) if iv_percentile is not None else None,
            "sizing_reason": sizing_reason,
            "effective_risk_pct": str(p4_risk_pct),
            "reward_to_risk": str(rr),
            "estimated_charges_inr": str(total_charges),
            "estimated_slippage_inr": str(est_slippage_inr),
            # Parity surface (H4): gating EV inputs for live/backtest
            # equivalence checks. Drift is risk-neutral (None); trend
            # drift is diagnostic only.
            "physical_drift_annual": None,
            "trend_drift_non_gating": trend_drift_diag,
            "surface_ev_inr": str(surface_stats.managed_ev_inr) if surface_stats is not None else None,
            "t_expiry_years": t_exp_yrs,
            "hold_mins": hold_mins,
            "fallback_iv_pct": float(atm_iv) if atm_iv is not None else None,
            "realized_vol_pct": float(ref_hv) if (ref_hv is not None and ref_hv > Decimal("0")) else None,
            "tp_target_inr": str(tp_target_inr) if tp_target_inr is not None else None,
            "sl_cap_inr": str(sl_cap_inr),
            "iv_surface": {str(k): v for k, v in iv_surf.items()},
            "managed_risk_per_lot_inr": str(managed_risk_lot),
            "stop_risk_per_lot_inr": str(quant_ctx.stop_risk_per_lot_inr),
            "premium_at_risk_per_lot_inr": str(quant_ctx.premium_at_risk_per_lot_inr),
            "cost_coverage_ratio": str(cost_ratio) if cost_ratio is not None else None,
        },
    )
