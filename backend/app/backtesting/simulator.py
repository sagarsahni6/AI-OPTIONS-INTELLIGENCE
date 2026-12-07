from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import date, time
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.backtesting.charges import (
    IndianCostModelConfig,
    calculate_option_trade_charges,
    calculate_trade_charges,
)
from app.backtesting.data_loader import (
    HistoricalDataset,
    HistoricalOptionBar,
    PointInTimeWindow,
    generate_synthetic_historical_dataset,
)
from app.backtesting.validation import (
    SimulatedBacktestTrade,
    compute_backtest_metrics,
    run_monte_carlo_resampling,
)
from app.core.config import get_settings
from app.core.time_utils import to_ist, utc_now
from app.indicators.engine import calculate_indicators
from app.models.backtest import (
    BacktestMetric,
    BacktestParameter,
    BacktestReport,
    BacktestRun,
    BacktestTrade,
)
from app.regimes.classifier import classify_market_regime


@dataclass(slots=True)
class BacktestConfig:
    strategy_code: str = "LONG_CALL_MOMENTUM"
    underlying_name: str = "NIFTY"
    start_date: date = date(2026, 11, 2)
    end_date: date = date(2026, 11, 13)
    initial_capital_inr: Decimal = Decimal("50000.00")
    stop_loss_pct: Decimal = Decimal("0.25")
    target_pct: Decimal = Decimal("0.50")
    slippage_bps: Decimal = Decimal("15.0")
    max_participation_pct: Decimal = Decimal("0.10")
    trailing_sl_pct: Decimal | None = None
    holding_mode: str = "INTRADAY"
    asset_class: str = "OPTIONS"
    enable_quant_filters: bool = True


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
) -> list[tuple[str, HistoricalOptionBar]]:
    """Select option legs cleanly across single-leg and multi-leg defined-risk strategies."""
    ces = sorted({o.strike_price: o for o in visible_opts if o.option_type == "CE"}.items())
    pes = sorted({o.strike_price: o for o in visible_opts if o.option_type == "PE"}.items())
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
    vol_ratio = (
        float(indicators.volume_ratio)
        if (indicators is not None and indicators.volume_ratio is not None)
        else 1.0
    )
    vwap_ref = (indicators.vwap or indicators.ema_20) if indicators is not None else None
    ema20_ref = indicators.ema_20 if indicators is not None else None
    bb_up = indicators.bb_upper if indicators is not None else None
    bb_low = indicators.bb_lower if indicators is not None else None

    apply_filters = enable_quant_filters and indicators is not None
    bull_ok = (not apply_filters) or (st_dir != "BEARISH")
    bear_ok = (not apply_filters) or (st_dir != "BULLISH")
    ema_dist_pct = (
        abs(spot - ema20_ref) / max(Decimal("1"), spot) if ema20_ref is not None else Decimal("0.00")
    )
    not_chasing_ema = (not apply_filters) or ema20_ref is None or ema_dist_pct <= Decimal("0.014")

    if strategy_code == "LONG_CALL_MOMENTUM" and regime_name == "BULLISH_TREND":
        return [("BUY", ces[ce_atm_idx][1])] if (bull_ok and not_chasing_ema) else []
    if strategy_code == "LONG_PUT_MOMENTUM" and regime_name == "BEARISH_TREND":
        return [("BUY", pes[pe_atm_idx][1])] if (bear_ok and not_chasing_ema) else []
    if strategy_code == "VWAP_CPR_PULLBACK" and regime_name in {"BULLISH_TREND", "BEARISH_TREND"}:
        if apply_filters and ema20_ref is not None and ema_dist_pct > Decimal("0.009"):
            return []
        if regime_name == "BULLISH_TREND" and bull_ok:
            if (not apply_filters) or vwap_ref is None or spot >= vwap_ref * Decimal("0.996"):
                return [("BUY", ces[max(0, ce_atm_idx - 1)][1])]
        if regime_name == "BEARISH_TREND" and bear_ok:
            if (not apply_filters) or vwap_ref is None or spot <= vwap_ref * Decimal("1.004"):
                return [("BUY", pes[min(len(pes) - 1, pe_atm_idx + 1)][1])]
        return []
    if strategy_code == "GAMMA_SQUEEZE_MOMENTUM" and regime_name in {
        "BULLISH_TREND",
        "BEARISH_TREND",
        "HIGH_VOLATILITY",
    }:
        if apply_filters and vol_ratio < 0.90:
            return []
        if regime_name == "BULLISH_TREND" or (regime_name == "HIGH_VOLATILITY" and st_dir == "BULLISH"):
            return [("BUY", ces[ce_atm_idx][1])]
        if regime_name == "BEARISH_TREND" or (regime_name == "HIGH_VOLATILITY" and st_dir == "BEARISH"):
            return [("BUY", pes[pe_atm_idx][1])]
        return []
    if strategy_code in {"VWAP_BREAKOUT_SCALP", "ORB_GAMMA_SCALP"} and regime_name in {
        "BULLISH_TREND",
        "BEARISH_TREND",
    }:
        if apply_filters and vol_ratio < 0.70:
            return []
        if regime_name == "BULLISH_TREND" and bull_ok:
            return [("BUY", ces[ce_atm_idx][1])]
        if regime_name == "BEARISH_TREND" and bear_ok:
            return [("BUY", pes[pe_atm_idx][1])]
        return []
    if strategy_code == "LOW_IV_BB_SQUEEZE_STRADDLE" and regime_name in {
        "SIDEWAYS_RANGE",
        "HIGH_VOLATILITY",
    }:
        if apply_filters:
            if adx_val > 25.0:
                return []
            if bb_up is not None and bb_low is not None:
                bb_w = (bb_up - bb_low) / max(Decimal("1"), spot)
                if bb_w > Decimal("0.018"):
                    return []
        return [("BUY", ces[ce_atm_idx][1]), ("BUY", pes[pe_atm_idx][1])]
    if strategy_code in {"BULL_CALL_SPREAD", "SWING_BULL_CALL_SPREAD"} and regime_name == "BULLISH_TREND":
        if bull_ok and ce_atm_idx + 2 < len(ces):
            return [("BUY", ces[ce_atm_idx][1]), ("SELL", ces[ce_atm_idx + 2][1])]
    if strategy_code in {"BEAR_PUT_SPREAD", "SWING_BEAR_PUT_SPREAD"} and regime_name == "BEARISH_TREND":
        if bear_ok and pe_atm_idx - 2 >= 0:
            return [("BUY", pes[pe_atm_idx][1]), ("SELL", pes[pe_atm_idx - 2][1])]
    if strategy_code == "OI_WALL_CREDIT_SPREAD":
        if regime_name in {"BULLISH_TREND", "SIDEWAYS_RANGE"} and bull_ok:
            wall_idx = _max_oi_strike_idx(pes, spot, above_spot=False)
            short_idx = wall_idx if wall_idx is not None else (pe_atm_idx - 1)
            long_idx = max(0, short_idx - 2)
            if 0 <= long_idx < short_idx < len(pes):
                return [("SELL", pes[short_idx][1]), ("BUY", pes[long_idx][1])]
        elif regime_name == "BEARISH_TREND" and bear_ok:
            wall_idx = _max_oi_strike_idx(ces, spot, above_spot=True)
            short_idx = wall_idx if wall_idx is not None else (ce_atm_idx + 1)
            long_idx = min(len(ces) - 1, short_idx + 2)
            if 0 <= short_idx < long_idx < len(ces):
                return [("SELL", ces[short_idx][1]), ("BUY", ces[long_idx][1])]
        return []
    if (
        strategy_code == "BULL_PUT_SPREAD"
        and regime_name in {"BULLISH_TREND", "SIDEWAYS_RANGE"}
        and pe_atm_idx - 3 >= 0
        and bull_ok
    ):
        return [("SELL", pes[pe_atm_idx - 1][1]), ("BUY", pes[pe_atm_idx - 3][1])]
    if (
        strategy_code == "BEAR_CALL_SPREAD"
        and regime_name in {"BEARISH_TREND", "SIDEWAYS_RANGE"}
        and ce_atm_idx + 3 < len(ces)
        and bear_ok
    ):
        return [("SELL", ces[ce_atm_idx + 1][1]), ("BUY", ces[ce_atm_idx + 3][1])]
    if (
        strategy_code in {"IRON_CONDOR", "SWING_THETA_CONDOR", "DEFINED_RISK_STRANGLE"}
        and regime_name in {"SIDEWAYS_RANGE", "HIGH_VOLATILITY"}
        and pe_atm_idx - 4 >= 0
        and ce_atm_idx + 4 < len(ces)
    ):
        off = 1 if strategy_code == "DEFINED_RISK_STRANGLE" else 2
        return [
            ("SELL", pes[pe_atm_idx - off][1]),
            ("BUY", pes[pe_atm_idx - 4][1]),
            ("SELL", ces[ce_atm_idx + off][1]),
            ("BUY", ces[ce_atm_idx + 4][1]),
        ]
    if (
        strategy_code in {"MAX_PAIN_IRON_FLY", "EXPIRY_ZERO_DTE_DECAY"}
        and regime_name in (
            {"SIDEWAYS_RANGE", "BULLISH_TREND", "BEARISH_TREND"}
            if strategy_code == "EXPIRY_ZERO_DTE_DECAY"
            else {"SIDEWAYS_RANGE"}
        )
    ):
        if apply_filters and adx_val > (26.0 if strategy_code == "EXPIRY_ZERO_DTE_DECAY" else 24.0):
            return []
        mp_k = _estimate_max_pain_strike(visible_opts)
        c_ce = min(range(len(ces)), key=lambda i: abs(ces[i][0] - (mp_k or spot)))
        c_pe = min(range(len(pes)), key=lambda i: abs(pes[i][0] - (mp_k or spot)))
        if c_pe - 2 >= 0 and c_ce + 2 < len(ces):
            return [
                ("SELL", pes[c_pe][1]),
                ("SELL", ces[c_ce][1]),
                ("BUY", pes[c_pe - 2][1]),
                ("BUY", ces[c_ce + 2][1]),
            ]
    if strategy_code == "CALENDAR_IV_TERM_SPREAD":
        exps = sorted({o.expiry_date for o in visible_opts})
        if len(exps) >= 2:
            near_ce = [o for o in visible_opts if o.expiry_date == exps[0] and o.option_type == "CE"]
            far_ce = [o for o in visible_opts if o.expiry_date == exps[-1] and o.option_type == "CE"]
            if near_ce and far_ce:
                n_atm = min(near_ce, key=lambda o: abs(o.strike_price - spot))
                f_atm = min(far_ce, key=lambda o: abs(o.strike_price - spot))
                return [("SELL", n_atm), ("BUY", f_atm)]
        if pe_atm_idx - 2 >= 0 and ce_atm_idx + 2 < len(ces):
            return [("SELL", ces[ce_atm_idx + 1][1]), ("BUY", ces[ce_atm_idx][1])]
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
        and pe_atm_idx - 2 >= 0
        and ce_atm_idx + 2 < len(ces)
    ):
        return [
            ("SELL", pes[pe_atm_idx][1]),
            ("SELL", ces[ce_atm_idx][1]),
            ("BUY", pes[pe_atm_idx - 2][1]),
            ("BUY", ces[ce_atm_idx + 2][1]),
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
    ) -> list[SimulatedBacktestTrade]:
        pit = PointInTimeWindow(dataset)
        if len(bars_subset) < 25:
            return []

        open_pos: dict[str, Any] | None = None
        trades: list[SimulatedBacktestTrade] = []
        is_swing_mode = (
            cfg.holding_mode.upper() == "SWING"
            or cfg.strategy_code.startswith("SWING_")
            or (cfg.strategy_code == "EQUITY_MOMENTUM")
        )
        is_linear_asset = cfg.strategy_code in {"FUTURES_MOMENTUM", "EQUITY_MOMENTUM"} or (
            cfg.asset_class.upper() in {"FUTURES", "EQUITY"}
        )

        for idx in range(20, len(bars_subset)):
            current_bar = bars_subset[idx]
            sim_ts = current_bar.candle_ts_utc
            sim_ist = to_ist(sim_ts)

            hist_slice = bars_subset[max(0, idx - 60) : idx + 1]
            visible_opts = pit.visible_option_contracts(sim_ts)
            opt_by_symbol = {o.trading_symbol: o for o in visible_opts}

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
                        elif (not is_swing_mode and sim_ist.time() >= time(15, 15)) or idx == len(bars_subset) - 1:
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
                                entry_ts=open_pos["entry_ts"],
                                exit_ts=sim_ts,
                                entry_price=open_pos["entry_display_px"],
                                exit_price=exec_px,
                                gross_pnl_inr=gross_l.quantize(Decimal("0.01")),
                                charges_inr=total_chg,
                                slippage_inr=total_slp.quantize(Decimal("0.01")),
                                net_pnl_inr=net_l,
                                market_regime=open_pos["market_regime"],
                                exit_reason=exit_reason_l,
                            )
                        )
                        open_pos = None
                        continue
                    continue

                open_pos["bars_held"] = int(open_pos.get("bars_held", 0)) + 1
                legs: list[dict[str, Any]] = open_pos["legs"]
                exit_reason: str | None = None
                leg_exit_prices: list[Decimal] = []

                if len(legs) == 1:
                    leg = legs[0]
                    opt_bar = opt_by_symbol.get(leg["trading_symbol"])
                    raw_exit_px: Decimal | None = None
                    if opt_bar is None:
                        intrinsic = (
                            max(Decimal("0.00"), current_bar.close_price - leg["strike_price"])
                            if leg["option_type"] == "CE"
                            else max(Decimal("0.00"), leg["strike_price"] - current_bar.close_price)
                        )
                        raw_exit_px = intrinsic
                        exit_reason = "EXPIRY_SETTLEMENT"
                    else:
                        peak = max(open_pos["peak_px"], opt_bar.high_price)
                        open_pos["peak_px"] = peak
                        if cfg.enable_quant_filters:
                            init_risk = max(
                                Decimal("0.05"),
                                open_pos["entry_display_px"] - open_pos.get("init_sl_price", open_pos["sl_price"]),
                            )
                            gain_r = (peak - open_pos["entry_display_px"]) / init_risk
                            if gain_r >= Decimal("1.5"):
                                lock_sl = (open_pos["entry_display_px"] + init_risk * Decimal("0.50")).quantize(
                                    Decimal("0.05")
                                )
                                if lock_sl > open_pos["sl_price"]:
                                    open_pos["sl_price"] = lock_sl
                            elif gain_r >= Decimal("1.0") and open_pos["entry_display_px"] > open_pos["sl_price"]:
                                open_pos["sl_price"] = open_pos["entry_display_px"]
                        if cfg.trailing_sl_pct is not None and cfg.trailing_sl_pct > Decimal("0"):
                            trail_sl = (peak * (Decimal("1") - cfg.trailing_sl_pct)).quantize(Decimal("0.05"))
                            if trail_sl > open_pos["sl_price"]:
                                open_pos["sl_price"] = trail_sl

                        if opt_bar.low_price <= open_pos["sl_price"]:
                            raw_exit_px = min(open_pos["sl_price"], opt_bar.bid_price)
                            exit_reason = "STOP_LOSS"
                        elif opt_bar.high_price >= open_pos["target_price"]:
                            raw_exit_px = max(open_pos["target_price"], opt_bar.bid_price)
                            exit_reason = "TARGET_HIT"
                        elif is_swing_mode and open_pos["bars_held"] >= 120:
                            raw_exit_px = opt_bar.bid_price
                            exit_reason = "SWING_TIME_STOP"
                        elif (not is_swing_mode) and sim_ist.time() >= time(15, 15):
                            raw_exit_px = opt_bar.bid_price
                            exit_reason = "EOD_SQUAREOFF"
                    if exit_reason is not None and raw_exit_px is not None:
                        leg_exit_prices = [raw_exit_px]
                else:
                    # Multi-leg basket mark-to-market exit check
                    mtm_pnl = Decimal("0.00")
                    missing_leg = False
                    cur_prices: list[Decimal] = []
                    for leg in legs:
                        opt_bar = opt_by_symbol.get(leg["trading_symbol"])
                        if opt_bar is None:
                            missing_leg = True
                            intrinsic = (
                                max(Decimal("0.00"), current_bar.close_price - leg["strike_price"])
                                if leg["option_type"] == "CE"
                                else max(Decimal("0.00"), leg["strike_price"] - current_bar.close_price)
                            )
                            px = intrinsic
                        else:
                            px = opt_bar.bid_price if leg["side"] == "BUY" else opt_bar.ask_price
                        cur_prices.append(px)
                        diff = (px - leg["entry_price"]) if leg["side"] == "BUY" else (leg["entry_price"] - px)
                        mtm_pnl += diff * Decimal(leg["quantity"])

                    open_pos["peak_mtm_pnl"] = max(open_pos.get("peak_mtm_pnl", Decimal("0.00")), mtm_pnl)
                    eff_sl_floor = -open_pos["sl_inr"]
                    if cfg.enable_quant_filters and open_pos["peak_mtm_pnl"] >= open_pos["sl_inr"]:
                        eff_sl_floor = Decimal("0.00")

                    if missing_leg:
                        exit_reason = "EXPIRY_SETTLEMENT"
                    elif mtm_pnl <= eff_sl_floor:
                        exit_reason = "TRAILING_SL" if eff_sl_floor >= Decimal("0.00") else "STOP_LOSS"
                    elif mtm_pnl >= open_pos["target_inr"]:
                        exit_reason = "TARGET_HIT"
                    elif is_swing_mode and open_pos["bars_held"] >= 120:
                        exit_reason = "SWING_TIME_STOP"
                    elif (not is_swing_mode) and sim_ist.time() >= time(15, 15):
                        exit_reason = "EOD_SQUAREOFF"
                    if exit_reason is not None:
                        leg_exit_prices = cur_prices

                if exit_reason is not None and leg_exit_prices:
                    gross_pnl = Decimal("0.00")
                    total_charges = open_pos["entry_charges"]
                    total_slip = open_pos["entry_slippage"]
                    for leg, raw_px in zip(legs, leg_exit_prices, strict=True):
                        slip_pts = (raw_px * (cfg.slippage_bps / Decimal("10000"))).quantize(Decimal("0.05"))
                        if leg["side"] == "BUY":
                            exec_px = max(Decimal("0.05"), raw_px - slip_pts)
                            gross_pnl += (exec_px - leg["entry_price"]) * Decimal(leg["quantity"])
                            exit_side = "SELL"
                        else:
                            exec_px = raw_px + slip_pts
                            gross_pnl += (leg["entry_price"] - exec_px) * Decimal(leg["quantity"])
                            exit_side = "BUY"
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
                    avg_exit_px = (sum(leg_exit_prices, Decimal("0.00")) / Decimal(len(leg_exit_prices))).quantize(
                        Decimal("0.05")
                    )
                    trades.append(
                        SimulatedBacktestTrade(
                            trading_symbol=open_pos["label"],
                            side="BASKET" if len(legs) > 1 else lead["side"],
                            quantity=lead["quantity"],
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
                        )
                    )
                    open_pos = None
                    continue

            # 2. Entry check before 14:45 IST (linear Futures/Equity or Options)
            if open_pos is None and time(9, 25) <= sim_ist.time() < time(14, 45) and is_linear_asset:
                ind = calculate_indicators(hist_slice, timeframe="5m")
                regime = classify_market_regime(ind)
                if regime.regime in {"BULLISH_TREND", "BEARISH_TREND"} and (
                    cfg.strategy_code != "EQUITY_MOMENTUM" or regime.regime == "BULLISH_TREND"
                ):
                    side_l = "BUY" if regime.regime == "BULLISH_TREND" else "SELL"
                    atr = ind.atr_14 or (current_bar.close_price * Decimal("0.004"))
                    stop_d = max(Decimal("1.00"), (atr * Decimal("1.5")).quantize(Decimal("0.05")))
                    tgt_d = max(Decimal("1.50"), (atr * Decimal("2.6")).quantize(Decimal("0.05")))
                    slip_pts = (current_bar.close_price * (cfg.slippage_bps / Decimal("10000"))).quantize(
                        Decimal("0.05")
                    )
                    entry_l = (
                        (current_bar.close_price + slip_pts)
                        if side_l == "BUY"
                        else max(Decimal("0.05"), current_bar.close_price - slip_pts)
                    )
                    lot_sz = 1 if (cfg.strategy_code == "EQUITY_MOMENTUM" or cfg.asset_class == "EQUITY") else 75
                    budget = cfg.initial_capital_inr * Decimal("0.01")
                    lots_l = max(1, min(10, math.floor(float(budget) / max(1.0, float(stop_d * Decimal(lot_sz))))))
                    qty_l = lots_l * lot_sz
                    asset_tag = (
                        "EQUITY"
                        if (cfg.strategy_code == "EQUITY_MOMENTUM" or cfg.asset_class == "EQUITY")
                        else "FUTURES"
                    )
                    entry_chg = calculate_trade_charges(
                        side=side_l,
                        price=entry_l,
                        quantity=qty_l,
                        asset_class=asset_tag,
                        config=self.cost_config,
                    ).total_charges_inr
                    open_pos = {
                        "linear_asset": True,
                        "label": f"{cfg.underlying_name}-{'EQ' if asset_tag == 'EQUITY' else 'FUT'}",
                        "side": side_l,
                        "quantity": qty_l,
                        "entry_ts": sim_ts,
                        "entry_display_px": entry_l,
                        "sl_price": max(Decimal("0.05"), entry_l - stop_d if side_l == "BUY" else entry_l + stop_d),
                        "target_price": max(Decimal("0.05"), entry_l + tgt_d if side_l == "BUY" else entry_l - tgt_d),
                        "entry_charges": entry_chg,
                        "entry_slippage": slip_pts * Decimal(qty_l),
                        "market_regime": regime.regime,
                        "bars_held": 0,
                    }
                    continue

            if open_pos is None and time(9, 25) <= sim_ist.time() < time(14, 45) and visible_opts:
                ind = calculate_indicators(hist_slice, timeframe="5m")
                regime = classify_market_regime(ind)
                picked_legs = _select_legs_for_strategy(
                    strategy_code=cfg.strategy_code,
                    regime_name=regime.regime,
                    spot=current_bar.close_price,
                    visible_opts=visible_opts,
                    indicators=ind,
                    enable_quant_filters=cfg.enable_quant_filters,
                )
                if picked_legs:
                    leg_records: list[dict[str, Any]] = []
                    entry_charges = Decimal("0.00")
                    entry_slip = Decimal("0.00")
                    valid_fill = True
                    net_cost_inr = Decimal("0.00")
                    for side, opt in picked_legs:
                        max_fill_qty = max(opt.lot_size, int(opt.volume * float(cfg.max_participation_pct)))
                        qty = min(opt.lot_size, (max_fill_qty // opt.lot_size) * opt.lot_size)
                        if qty < opt.lot_size:
                            valid_fill = False
                            break
                        base_px = opt.ask_price if side == "BUY" else opt.bid_price
                        spread_half = max(Decimal("0.00"), (opt.ask_price - opt.bid_price) / Decimal("2"))
                        bps_slip = (base_px * (cfg.slippage_bps / Decimal("10000"))).quantize(Decimal("0.05"))
                        slip_pts = max(bps_slip, spread_half.quantize(Decimal("0.05")))
                        exec_px = (base_px + slip_pts) if side == "BUY" else max(Decimal("0.05"), base_px - slip_pts)
                        charges = calculate_option_trade_charges(
                            side=side,
                            price=exec_px,
                            quantity=qty,
                            config=self.cost_config,
                        ).total_charges_inr
                        entry_charges += charges
                        entry_slip += slip_pts * Decimal(qty)
                        net_cost_inr += (exec_px * Decimal(qty)) if side == "BUY" else (-exec_px * Decimal(qty))
                        leg_records.append(
                            {
                                "trading_symbol": opt.trading_symbol,
                                "option_type": opt.option_type,
                                "strike_price": opt.strike_price,
                                "side": side,
                                "quantity": qty,
                                "entry_price": exec_px,
                            }
                        )

                    if valid_fill and leg_records:
                        first = leg_records[0]
                        if len(leg_records) == 1:
                            init_sl = (first["entry_price"] * (Decimal("1") - cfg.stop_loss_pct)).quantize(
                                Decimal("0.05")
                            )
                            open_pos = {
                                "label": first["trading_symbol"],
                                "legs": leg_records,
                                "entry_ts": sim_ts,
                                "entry_display_px": first["entry_price"],
                                "peak_px": first["entry_price"],
                                "init_sl_price": init_sl,
                                "sl_price": init_sl,
                                "target_price": (first["entry_price"] * (Decimal("1") + cfg.target_pct)).quantize(
                                    Decimal("0.05")
                                ),
                                "entry_charges": entry_charges,
                                "entry_slippage": entry_slip,
                                "market_regime": regime.regime,
                            }
                        else:
                            base_risk_inr = max(Decimal("1500.00"), abs(net_cost_inr))
                            open_pos = {
                                "label": f"{cfg.strategy_code}:{first['trading_symbol']}+{len(leg_records) - 1}",
                                "legs": leg_records,
                                "entry_ts": sim_ts,
                                "entry_display_px": (abs(net_cost_inr) / Decimal(first["quantity"])).quantize(
                                    Decimal("0.05")
                                ),
                                "peak_mtm_pnl": Decimal("0.00"),
                                "sl_inr": (base_risk_inr * cfg.stop_loss_pct).quantize(Decimal("0.01")),
                                "target_inr": (base_risk_inr * cfg.target_pct).quantize(Decimal("0.01")),
                                "entry_charges": entry_charges,
                                "entry_slippage": entry_slip,
                                "market_regime": regime.regime,
                            }
        return trades

    def simulate(
        self,
        dataset: HistoricalDataset,
        cfg: BacktestConfig,
    ) -> tuple[list[SimulatedBacktestTrade], dict[str, Any], dict[str, Any]]:
        all_bars = sorted(dataset.underlying_bars, key=lambda b: b.candle_ts_utc)
        if len(all_bars) < 25:
            metrics = compute_backtest_metrics(trades=[], initial_capital_inr=cfg.initial_capital_inr)
            return [], metrics, {"walk_forward": {}, "monte_carlo": {}, "sensitivity": []}

        trades = self._simulate_bars(dataset, cfg, all_bars)

        first_spot = all_bars[0].close_price
        last_spot = all_bars[-1].close_price
        bench_ret = (
            ((last_spot - first_spot) / first_spot * Decimal("100")).quantize(Decimal("0.01"))
            if first_spot > 0
            else Decimal("0.00")
        )
        metrics = compute_backtest_metrics(
            trades=trades,
            initial_capital_inr=cfg.initial_capital_inr,
            benchmark_return_pct=bench_ret,
        )

        # Rolling K-fold walk-forward simulation across time windows (bar-level OOS, no look-ahead)
        folds: list[dict[str, Any]] = []
        if len(all_bars) >= 150:
            chunk = len(all_bars) // 3
            for fold_idx in range(2):
                is_bars = all_bars[fold_idx * chunk : (fold_idx + 1) * chunk]
                oos_bars = all_bars[(fold_idx + 1) * chunk : (fold_idx + 2) * chunk]
                is_m = compute_backtest_metrics(
                    trades=self._simulate_bars(dataset, cfg, is_bars),
                    initial_capital_inr=cfg.initial_capital_inr,
                )
                oos_m = compute_backtest_metrics(
                    trades=self._simulate_bars(dataset, cfg, oos_bars),
                    initial_capital_inr=cfg.initial_capital_inr,
                )
                folds.append(
                    {
                        "fold": fold_idx + 1,
                        "in_sample": {"trades": is_m["total_trades"], "net_pnl_inr": is_m["net_pnl_inr"]},
                        "out_of_sample": {"trades": oos_m["total_trades"], "net_pnl_inr": oos_m["net_pnl_inr"]},
                    }
                )

        mid_idx = len(trades) // 2
        is_metrics = compute_backtest_metrics(trades=trades[:mid_idx], initial_capital_inr=cfg.initial_capital_inr)
        oos_metrics = compute_backtest_metrics(trades=trades[mid_idx:], initial_capital_inr=cfg.initial_capital_inr)
        monte_carlo = run_monte_carlo_resampling(trades, cfg.initial_capital_inr, iterations=300)

        sensitivity: list[dict[str, Any]] = []
        for sl_alt in (Decimal("0.20"), Decimal("0.30")):
            if sl_alt == cfg.stop_loss_pct:
                continue
            alt_cfg = BacktestConfig(
                strategy_code=cfg.strategy_code,
                underlying_name=cfg.underlying_name,
                start_date=cfg.start_date,
                end_date=cfg.end_date,
                initial_capital_inr=cfg.initial_capital_inr,
                stop_loss_pct=sl_alt,
                target_pct=cfg.target_pct,
                slippage_bps=cfg.slippage_bps,
                trailing_sl_pct=cfg.trailing_sl_pct,
                holding_mode=cfg.holding_mode,
                asset_class=cfg.asset_class,
                enable_quant_filters=cfg.enable_quant_filters,
            )
            alt_trades = self._simulate_bars(dataset, alt_cfg, all_bars)
            alt_metrics = compute_backtest_metrics(trades=alt_trades, initial_capital_inr=cfg.initial_capital_inr)
            sensitivity.append(
                {
                    "stop_loss_pct": str(sl_alt),
                    "trades": len(alt_trades),
                    "net_pnl_inr": alt_metrics["net_pnl_inr"],
                    "profit_factor": alt_metrics["profit_factor"],
                }
            )

        reports = {
            "walk_forward": {
                "in_sample": {"trades": is_metrics["total_trades"], "net_pnl_inr": is_metrics["net_pnl_inr"]},
                "out_of_sample": {"trades": oos_metrics["total_trades"], "net_pnl_inr": oos_metrics["net_pnl_inr"]},
                "rolling_folds": folds,
            },
            "monte_carlo": monte_carlo,
            "sensitivity": sensitivity,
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
    ) -> dict[str, Any]:
        settings = get_settings()
        ds = dataset or generate_synthetic_historical_dataset(
            underlying_name=cfg.underlying_name,
            start_date=cfg.start_date,
            end_date=cfg.end_date,
        )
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
                },
                cost_assumptions={"brokerage_per_order_inr": str(self.cost_config.brokerage_per_order_inr)},
                execution_assumptions={
                    "slippage_bps": str(cfg.slippage_bps),
                    "intraday_squareoff_ist": "15:15",
                },
                validation_config={"walk_forward_folds": 2, "monte_carlo_iterations": 300},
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
        db.add(
            BacktestMetric(
                backtest_run_id=run.id,
                total_trades=metrics["total_trades"],
                net_pnl_inr=Decimal(metrics["net_pnl_inr"]),
                win_rate_pct=Decimal(metrics["win_rate_pct"]),
                profit_factor=Decimal(metrics["profit_factor"]),
                expectancy_inr=Decimal(metrics["expectancy_inr"]),
                max_drawdown_pct=Decimal(metrics["max_drawdown_pct"]),
                sharpe_ratio=Decimal(metrics["sharpe_ratio"]),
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
            "dataset_version": run.dataset_version,
            "software_version": run.software_version,
            "metrics": metrics,
            "reports": reports,
        }
