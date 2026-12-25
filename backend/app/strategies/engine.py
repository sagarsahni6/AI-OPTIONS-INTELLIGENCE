from __future__ import annotations

import asyncio
import math
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.ai.learning import compute_learning_scoreboard
from app.analytics.payoff import (
    OptionLegSpec,
    SurfacePopEvResult,
    analyze_strategy_payoff,
    compute_breakeven_pop_pct,
    compute_surface_implied_pop_and_ev,
    holding_years_act365,
)
from app.analytics.service import AnalyticsService
from app.backtesting.charges import (
    LegChargeSpec,
    calculate_option_exercise_stt,
    calculate_round_trip_charges,
    calculate_trade_charges,
)
from app.brokers.base import BrokerAdapter, BrokerOrderRequest, MarginLegRequest
from app.core.cache import shared_cache
from app.core.config import get_settings
from app.core.locks import acquire_sqlite_write_lock
from app.core.logging import get_logger
from app.core.time_utils import IST, NSE_0DTE_ENTRY_CUTOFF, NSE_MARKET_CLOSE, UTC, utc_now
from app.greeks.bsm import time_to_expiry_years
from app.intel.market_pulse import get_market_pulse
from app.intel.service import get_intel_context
from app.ml.features import extract_options_features_from_context
from app.ml.models import build_shadow_prediction_record, get_options_meta_model
from app.models.backtest import BacktestMetric, BacktestParameter, BacktestRun
from app.models.market import Instrument
from app.models.risk import RiskProfile
from app.models.strategy import StrategyCandidate, StrategyEvaluation, StrategyVersion
from app.models.trading import TradeJournal, TradeSignal
from app.option_chain.analyzer import score_contract_liquidity
from app.risk.profit_gates import (
    SCALP_SHADOW_GATE_CODE,
    SMALL_ACCOUNT_25K_ALLOWED_CODES,
    SMALL_ACCOUNT_SCALP_CODES,
    backtest_baseline_qualification,
    classify_strategy_sleeve,
    compute_regime_conditional_expectancy,
    compute_shadow_ledger_expectancy_stats,
    compute_strategy_expectancy_stats,
    evaluate_calibrated_expectancy_gate,
    evaluate_cost_coverage_gate,
    evaluate_iv_regime_gate,
    evaluate_short_vol_event_blackout,
    is_short_vol_strategy,
    is_small_account_profile,
    normalize_backtest_expectancy,
    resolve_ev_hurdle_ratio,
    sleeve_capped_risk_pct,
)
from app.risk.sizing import calculate_multi_leg_size
from app.strategies.base import GeneratedStrategyCandidate, StrategyLegBlueprint, StrategySpec
from app.strategies.gamma_blast import evaluate_gamma_blast
from app.strategies.registry import STRATEGY_CATALOG, sync_strategy_catalog
from app.strategies.scoring import QuantEdgeContext, score_strategy_candidate

logger = get_logger(__name__)


def evaluate_budget_fit(
    *,
    capital_inr: Decimal,
    risk_pct: Decimal,
    max_open_exposure_pct: Decimal,
    max_loss_per_lot_inr: Decimal | None,
    estimated_margin_per_lot_inr: Decimal | None,
) -> tuple[bool, str, Decimal, Decimal]:
    """Evaluate 1-lot risk & exposure feasibility against the user's RiskProfile budgets."""
    risk_budget = (capital_inr * risk_pct / Decimal("100")).quantize(Decimal("0.01"))
    max_exposure = (capital_inr * max_open_exposure_pct / Decimal("100")).quantize(Decimal("0.01"))
    reasons: list[str] = []
    if max_loss_per_lot_inr is not None and max_loss_per_lot_inr > risk_budget:
        reasons.append(f"1-lot max loss ₹{max_loss_per_lot_inr:.2f} > ₹{risk_budget} risk budget")
    if estimated_margin_per_lot_inr is not None and (
        estimated_margin_per_lot_inr > max_exposure or estimated_margin_per_lot_inr > capital_inr
    ):
        reasons.append(f"Margin ₹{estimated_margin_per_lot_inr:.2f} > ₹{max_exposure} exposure cap")
    if reasons:
        return False, " · ".join(reasons), risk_budget, max_exposure
    return True, f"Fits ₹{risk_budget} risk budget & ₹{max_exposure} exposure cap", risk_budget, max_exposure


class StrategyEngine:
    """Generates, prices, scores, and persists eligible defined-risk option strategies."""

    def __init__(self, broker: BrokerAdapter) -> None:
        self.broker = broker
        self.analytics = AnalyticsService(broker)

    async def _cached_total_charges(
        self,
        order: BrokerOrderRequest,
        *,
        asset_class: str = "OPTIONS",
        fast_estimate: bool = False,
    ) -> Decimal:
        if fast_estimate:
            return calculate_trade_charges(
                side=order.side,
                price=order.price,
                quantity=order.quantity,
                asset_class=asset_class,
            ).total_charges_inr
        px_bucket = str(order.price.quantize(Decimal("1")))
        adapter = getattr(self.broker, "adapter_name", "mock")
        key = f"strat:chg:{adapter}:{order.exchange}:{order.symbol_token}:{order.side}:{order.quantity}:{px_bucket}"
        cached = await shared_cache.get_json(key)
        if isinstance(cached, dict) and cached.get("total_charges_inr") is not None:
            return Decimal(str(cached["total_charges_inr"]))
        est = await self.broker.estimate_charges(order)
        await shared_cache.set_json(key, {"total_charges_inr": str(est.total_charges_inr)}, ttl_seconds=60)
        return est.total_charges_inr

    async def _round_trip_charges_for_legs(
        self,
        legs: list[StrategyLegBlueprint],
        *,
        asset_class: str = "OPTIONS",
        fast_estimate: bool = False,
        hold_to_expiry: bool = False,
        spot_price: Decimal | None = None,
        strategy_code: str = "",
    ) -> Decimal:
        """Single round-trip charge figure for a structure (H1/H2).

        Sums entry and expected-exit charges per leg order, each leg with
        its own side/price/quantity (brokerage once per leg order, STT
        only where the side attracts it). Exit orders are priced at the
        entry mark when no horizon mark is known; expiry holds add
        exercise STT on long legs' current intrinsic value. This one
        figure feeds payoff, surface EV, max loss and cost coverage.
        """
        if fast_estimate:
            specs = [
                LegChargeSpec(
                    side=leg.side,
                    entry_price=leg.entry_price,
                    quantity=leg.lot_size * max(1, leg.lots),
                    option_type=leg.option_type if leg.option_type in {"CE", "PE"} else None,
                    strike_price=leg.strike_price,
                    spot_price=spot_price,
                    hold_to_expiry=hold_to_expiry,
                )
                for leg in legs
            ]
            return calculate_round_trip_charges(specs, asset_class=asset_class).total_charges_inr
        total = Decimal("0.00")
        for leg in legs:
            qty = leg.lot_size * max(1, leg.lots)
            for order_side in (leg.side, "SELL" if leg.side == "BUY" else "BUY"):
                total += await self._cached_total_charges(
                    BrokerOrderRequest(
                        exchange=leg.exchange or "NFO",
                        trading_symbol=leg.trading_symbol,
                        symbol_token=leg.token,
                        side=order_side,
                        order_type="LIMIT",
                        quantity=qty,
                        price=leg.entry_price,
                        order_tag="STRAT_EST",
                        idempotency_key=f"est-rt-{strategy_code}-{leg.token}-{order_side}",
                    ),
                    asset_class=asset_class,
                    fast_estimate=False,
                )
            if hold_to_expiry and leg.side == "BUY" and leg.option_type in {"CE", "PE"} and spot_price is not None:
                intrinsic = (
                    max(Decimal("0.00"), spot_price - leg.strike_price)
                    if leg.option_type == "CE"
                    else max(Decimal("0.00"), leg.strike_price - spot_price)
                )
                total += calculate_option_exercise_stt(intrinsic_value=intrinsic, quantity=qty)
        return total.quantize(Decimal("0.01"))

    async def _cached_total_margin(
        self,
        legs: list[MarginLegRequest],
        *,
        asset_class: str = "OPTIONS",
        fast_estimate: bool = False,
        defined_risk_max_loss: Decimal | None = None,
    ) -> Decimal:
        if fast_estimate:
            if asset_class == "FUTURES":
                notional = sum((leg.price * Decimal(leg.quantity) for leg in legs), Decimal("0.00"))
                return (notional * Decimal("0.20")).quantize(Decimal("0.01"))
            if asset_class == "EQUITY" or all(leg.side.upper() == "BUY" for leg in legs):
                buy_outlay = sum(
                    (leg.price * Decimal(leg.quantity) for leg in legs if leg.side.upper() == "BUY"),
                    Decimal("0.00"),
                )
                return buy_outlay.quantize(Decimal("0.01"))
            buy_outlay = sum(
                (leg.price * Decimal(leg.quantity) for leg in legs if leg.side.upper() == "BUY"),
                Decimal("0.00"),
            )
            est_margin = max(buy_outlay, defined_risk_max_loss or Decimal("0.00"))
            return max(Decimal("5000.00"), est_margin).quantize(Decimal("0.01"))
        adapter = getattr(self.broker, "adapter_name", "mock")
        sig = "|".join(
            f"{leg.exchange}:{leg.token}:{leg.side}:{leg.quantity}:{leg.price.quantize(Decimal('1'))}"
            for leg in legs[:10]
        )
        key = f"strat:mgn:{adapter}:{sig}"
        cached = await shared_cache.get_json(key)
        if isinstance(cached, dict) and cached.get("total_margin_inr") is not None:
            return Decimal(str(cached["total_margin_inr"]))
        est = await self.broker.get_margin(legs)
        await shared_cache.set_json(key, {"total_margin_inr": str(est.total_margin_inr)}, ttl_seconds=60)
        return est.total_margin_inr

    @staticmethod
    def _pick_strike_row(strikes: list[dict[str, Any]], offset: int) -> dict[str, Any] | None:
        atm_idx = next((idx for idx, row in enumerate(strikes) if row.get("is_atm")), None)
        if atm_idx is None:
            return None
        target = atm_idx + offset
        if 0 <= target < len(strikes):
            return strikes[target]
        return None

    @staticmethod
    def _pick_strike_by_delta(
        strikes: list[dict[str, Any]],
        option_type: str,
        target_abs_delta: float,
        fallback_offset: int,
        *,
        min_strike: Decimal | None = None,
        max_strike: Decimal | None = None,
        min_liquidity_score: float = 40.0,
    ) -> dict[str, Any] | None:
        """Select strike closest to target |delta| (respecting liquidity & wing bounds), falling back safely."""
        preferred: list[tuple[float, dict[str, Any]]] = []
        relaxed: list[tuple[float, dict[str, Any]]] = []
        for row in strikes:
            leg = row.get(option_type)
            if not leg or leg.get("delta") is None:
                continue
            k = Decimal(str(row["strike_price"]))
            if min_strike is not None and k <= min_strike:
                continue
            if max_strike is not None and k >= max_strike:
                continue
            liq = float(leg.get("liquidity_score") or 0)
            if liq < 25.0:
                continue
            delta_dist = abs(abs(float(leg["delta"])) - target_abs_delta)
            if liq >= min_liquidity_score:
                preferred.append((delta_dist, row))
            else:
                relaxed.append((delta_dist, row))
        if preferred:
            preferred.sort(key=lambda pair: pair[0])
            return preferred[0][1]
        if relaxed:
            relaxed.sort(key=lambda pair: pair[0])
            return relaxed[0][1]
        fb = StrategyEngine._pick_strike_row(strikes, fallback_offset)
        if fb is not None:
            k_fb = Decimal(str(fb["strike_price"]))
            if (min_strike is None or k_fb > min_strike) and (max_strike is None or k_fb < max_strike):
                return fb
        # Bounded strike fallback when offset violates min/max strike
        bounded = [
            row
            for row in strikes
            if row.get(option_type)
            and (min_strike is None or Decimal(str(row["strike_price"])) > min_strike)
            and (max_strike is None or Decimal(str(row["strike_price"])) < max_strike)
        ]
        return bounded[0] if bounded else None

    @staticmethod
    def _build_leg(
        row: dict[str, Any],
        option_type: str,
        side: str,
        expiry_dt: date,
    ) -> StrategyLegBlueprint | None:
        leg = row.get(option_type)
        if not leg:
            return None
        ltp = Decimal(str(leg["ltp"]))
        bid = Decimal(str(leg["bid_price"])) if leg.get("bid_price") is not None else None
        ask = Decimal(str(leg["ask_price"])) if leg.get("ask_price") is not None else None
        entry_px = (ask if side == "BUY" and ask else bid if side == "SELL" and bid else ltp).quantize(Decimal("0.05"))
        if entry_px <= Decimal("0"):
            return None

        return StrategyLegBlueprint(
            token=str(leg["token"]),
            trading_symbol=str(leg["trading_symbol"]),
            option_type=option_type,
            side=side,
            strike_price=Decimal(str(row["strike_price"])),
            expiry_date=expiry_dt,
            lot_size=int(leg["lot_size"]),
            lots=1,
            entry_price=entry_px,
            bid_price=bid,
            ask_price=ask,
            liquidity_score=Decimal(str(leg.get("liquidity_score") or "50.0")),
            delta=Decimal(str(leg["delta"])) if leg.get("delta") is not None else None,
            gamma=Decimal(str(leg["gamma"])) if leg.get("gamma") is not None else None,
            theta=Decimal(str(leg["theta"])) if leg.get("theta") is not None else None,
            vega=Decimal(str(leg["vega"])) if leg.get("vega") is not None else None,
            prob_itm=Decimal(str(leg["prob_itm"])) if leg.get("prob_itm") is not None else None,
        )

    @staticmethod
    def _pick_strike_near_level(
        strikes: list[dict[str, Any]],
        target_level: Decimal,
        option_type: str,
        *,
        min_strike: Decimal | None = None,
        max_strike: Decimal | None = None,
    ) -> dict[str, Any] | None:
        """Select closest liquid strike near a structural target level (OI wall or Max Pain)."""
        candidates: list[tuple[Decimal, dict[str, Any]]] = []
        for row in strikes:
            leg = row.get(option_type)
            if not leg or float(leg.get("liquidity_score") or 0) < 25.0:
                continue
            k = Decimal(str(row["strike_price"]))
            if min_strike is not None and k <= min_strike:
                continue
            if max_strike is not None and k >= max_strike:
                continue
            candidates.append((abs(k - target_level), row))
        if not candidates:
            return None
        candidates.sort(key=lambda pair: pair[0])
        return candidates[0][1]

    def _fit_credit_spread_to_budget(
        self,
        strikes: list[dict[str, Any]],
        short_row: dict[str, Any],
        option_type: str,
        expiry_dt: date,
        direction: int,
        risk_budget_inr: Decimal | None,
        max_wing_pts: Decimal | None = None,
    ) -> tuple[StrategyLegBlueprint, StrategyLegBlueprint] | None:
        """Select the widest protective wing that fits inside per-trade risk budget."""
        if short_row not in strikes:
            return None
        short_idx = strikes.index(short_row)
        short_leg = self._build_leg(short_row, option_type, "SELL", expiry_dt)
        if short_leg is None:
            return None

        lot_dec = Decimal(max(1, short_leg.lot_size))
        fallback_pair: tuple[StrategyLegBlueprint, StrategyLegBlueprint] | None = None
        for step in (3, 2, 1):
            wing_idx = short_idx + (direction * step)
            if not (0 <= wing_idx < len(strikes)):
                continue
            long_leg = self._build_leg(strikes[wing_idx], option_type, "BUY", expiry_dt)
            if long_leg is None:
                continue
            if fallback_pair is None:
                fallback_pair = (short_leg, long_leg)
            # Keep tightening fallback to the tightest (lowest max-loss) valid wing rather than widest
            fallback_pair = (short_leg, long_leg)
            width = abs(short_leg.strike_price - long_leg.strike_price)
            if max_wing_pts is not None and width > max_wing_pts:
                continue
            net_credit = max(Decimal("0.00"), short_leg.entry_price - long_leg.entry_price)
            est_max_loss = max(Decimal("0.00"), (width - net_credit) * lot_dec)
            if risk_budget_inr is None or est_max_loss <= risk_budget_inr:
                return short_leg, long_leg
        if max_wing_pts is not None and fallback_pair is not None:
            fb_width = abs(fallback_pair[0].strike_price - fallback_pair[1].strike_price)
            if fb_width > max_wing_pts:
                return None
        return fallback_pair

    def _fit_iron_fly_to_budget(
        self,
        strikes: list[dict[str, Any]],
        center_row: dict[str, Any],
        expiry_dt: date,
        risk_budget_inr: Decimal | None,
        max_wing_pts: Decimal | None = None,
    ) -> list[StrategyLegBlueprint]:
        """Center a 4-leg butterfly/fly and tighten wings to fit risk budget if wider wings exceed budget."""
        if center_row not in strikes:
            return []
        c_idx = strikes.index(center_row)
        sp = self._build_leg(center_row, "PE", "SELL", expiry_dt)
        sc = self._build_leg(center_row, "CE", "SELL", expiry_dt)
        if sp is None or sc is None:
            return []

        lot_dec = Decimal(max(1, sp.lot_size))
        fallback: list[StrategyLegBlueprint] = []
        for step in (3, 2, 1):
            if c_idx - step < 0 or c_idx + step >= len(strikes):
                continue
            lp = self._build_leg(strikes[c_idx - step], "PE", "BUY", expiry_dt)
            lc = self._build_leg(strikes[c_idx + step], "CE", "BUY", expiry_dt)
            if lp is None or lc is None:
                continue
            legs = [sp, sc, lp, lc]
            if not fallback:
                fallback = legs
            # Keep tightening fallback to the tightest valid wing so max loss is minimized
            fallback = legs
            max_wing_w = max(
                abs(sp.strike_price - lp.strike_price),
                abs(lc.strike_price - sc.strike_price),
            )
            if max_wing_pts is not None and max_wing_w > max_wing_pts:
                continue
            net_credit = max(Decimal("0.00"), (sp.entry_price + sc.entry_price) - (lp.entry_price + lc.entry_price))
            est_max_loss = max(Decimal("0.00"), (max_wing_w - net_credit) * lot_dec)
            if risk_budget_inr is None or est_max_loss <= risk_budget_inr:
                return legs
        if max_wing_pts is not None and fallback:
            fb_w = max(
                abs(fallback[0].strike_price - fallback[2].strike_price),
                abs(fallback[3].strike_price - fallback[1].strike_price),
            )
            if fb_w > max_wing_pts:
                return []
        return fallback

    def _assemble_legs(
        self,
        spec: StrategySpec,
        strikes: list[dict[str, Any]],
        expiry_dt: date,
        regime_name: str,
        bias_name: str = "NEUTRAL",
        *,
        chain_meta: dict[str, Any] | None = None,
        risk_budget_inr: Decimal | None = None,
        max_wing_pts: Decimal | None = None,
    ) -> tuple[str, list[StrategyLegBlueprint]]:
        code = spec.strategy_code
        meta = chain_meta or {}
        if code == "LONG_CALL_MOMENTUM":
            r = self._pick_strike_by_delta(strikes, "CE", 0.52, 0)
            leg = self._build_leg(r, "CE", "BUY", expiry_dt) if r else None
            return "BULLISH", [leg] if leg else []

        if code == "LONG_PUT_MOMENTUM":
            r = self._pick_strike_by_delta(strikes, "PE", 0.52, 0)
            leg = self._build_leg(r, "PE", "BUY", expiry_dt) if r else None
            return "BEARISH", [leg] if leg else []

        if code == "VWAP_CPR_PULLBACK":
            opt = "PE" if (regime_name == "BEARISH_TREND" or bias_name == "BEARISH") else "CE"
            direction = "BULLISH" if opt == "CE" else "BEARISH"
            r = self._pick_strike_by_delta(strikes, opt, 0.56, 0)
            leg = self._build_leg(r, opt, "BUY", expiry_dt) if r else None
            return direction, [leg] if leg else []

        if code in {"VWAP_BREAKOUT_SCALP", "ORB_GAMMA_SCALP", "GAMMA_SQUEEZE_MOMENTUM"}:
            opt = "PE" if (regime_name == "BEARISH_TREND" or bias_name == "BEARISH") else "CE"
            direction = "BULLISH" if opt == "CE" else "BEARISH"
            r = self._pick_strike_by_delta(strikes, opt, 0.50, 0)
            sig_dir = str(meta.get("signal_direction") or "").upper()
            eff_dir = bias_name if bias_name in {"BULLISH", "BEARISH"} else sig_dir
            if regime_name == "BEARISH_TREND":
                eff_dir = "BEARISH"
            elif regime_name == "BULLISH_TREND":
                eff_dir = "BULLISH"
            if eff_dir not in {"BULLISH", "BEARISH"}:
                return "NEUTRAL", []
            opt = "PE" if eff_dir == "BEARISH" else "CE"
            r = self._pick_strike_by_delta(strikes, opt, 0.50, 0, min_liquidity_score=float(spec.min_liquidity_score))
            leg = self._build_leg(r, opt, "BUY", expiry_dt) if r else None
            return eff_dir, [leg] if leg else []

        if code == "EXPIRY_GAMMA_BLAST":
            gb_meta = meta.get("gamma_blast") or {}
            sig_dir = str(meta.get("signal_direction") or "").upper()
            gb_dir = str(gb_meta.get("direction") or "").upper()
            eff_dir = bias_name if bias_name in {"BULLISH", "BEARISH"} else sig_dir
            if eff_dir not in {"BULLISH", "BEARISH"} and gb_dir in {"BULLISH", "BEARISH"}:
                eff_dir = gb_dir
            if regime_name == "BEARISH_TREND":
                eff_dir = "BEARISH"
            elif regime_name == "BULLISH_TREND":
                eff_dir = "BULLISH"
            if eff_dir not in {"BULLISH", "BEARISH"}:
                return "NEUTRAL", []

            opt = "PE" if eff_dir == "BEARISH" else "CE"
            min_liq = float(spec.min_liquidity_score)
            if gb_meta.get("use_debit_spread_upgrade"):
                r_long = self._pick_strike_by_delta(strikes, opt, 0.45, 0, min_liquidity_score=min_liq)
                long_k = Decimal(str(r_long["strike_price"])) if r_long else None
                r_short = self._pick_strike_by_delta(
                    strikes,
                    opt,
                    0.15,
                    3 if opt == "CE" else -3,
                    min_strike=long_k if opt == "CE" else None,
                    max_strike=long_k if opt == "PE" else None,
                    min_liquidity_score=min_liq,
                )
                l1 = self._build_leg(r_long, opt, "BUY", expiry_dt) if r_long else None
                l2 = self._build_leg(r_short, opt, "SELL", expiry_dt) if r_short else None
                if l1 and l2:
                    return eff_dir, [l1, l2]

            # Prefer 0.40-0.48 delta single leg closest to 0.44 delta for peak gamma convexity
            in_band_pref: list[tuple[float, dict[str, Any]]] = []
            in_band_relaxed: list[tuple[float, dict[str, Any]]] = []
            for row in strikes:
                cell = row.get(opt)
                if not cell or cell.get("delta") is None:
                    continue
                liq = float(cell.get("liquidity_score") or 0)
                if liq < 25.0:
                    continue
                abs_d = abs(float(cell["delta"]))
                if 0.38 <= abs_d <= 0.50:
                    dist = abs(abs_d - 0.44)
                    if liq >= min_liq:
                        in_band_pref.append((dist, row))
                    else:
                        in_band_relaxed.append((dist, row))
            chosen_row: dict[str, Any] | None = None
            if in_band_pref:
                in_band_pref.sort(key=lambda pair: pair[0])
                chosen_row = in_band_pref[0][1]
            elif in_band_relaxed:
                in_band_relaxed.sort(key=lambda pair: pair[0])
                chosen_row = in_band_relaxed[0][1]
            else:
                chosen_row = self._pick_strike_by_delta(
                    strikes,
                    opt,
                    0.44,
                    1 if opt == "CE" else -1,
                    min_liquidity_score=min_liq,
                )
            leg = self._build_leg(chosen_row, opt, "BUY", expiry_dt) if chosen_row else None
            return eff_dir, [leg] if leg else []

        if code == "LOW_IV_BB_SQUEEZE_STRADDLE":
            center = self._pick_strike_row(strikes, 0)
            l1 = self._build_leg(center, "CE", "BUY", expiry_dt) if center else None
            l2 = self._build_leg(center, "PE", "BUY", expiry_dt) if center else None
            return "NEUTRAL", [l1, l2] if (l1 and l2) else []

        if code in {"BULL_CALL_SPREAD", "SWING_BULL_CALL_SPREAD"}:
            r_long = self._pick_strike_by_delta(strikes, "CE", 0.55, 0)
            long_k = Decimal(str(r_long["strike_price"])) if r_long else None
            r_short = self._pick_strike_by_delta(strikes, "CE", 0.30, 2, min_strike=long_k)
            l1 = self._build_leg(r_long, "CE", "BUY", expiry_dt) if r_long else None
            l2 = self._build_leg(r_short, "CE", "SELL", expiry_dt) if r_short else None
            return "BULLISH", [l1, l2] if (l1 and l2) else []

        if code in {"BEAR_PUT_SPREAD", "SWING_BEAR_PUT_SPREAD"}:
            r_long = self._pick_strike_by_delta(strikes, "PE", 0.55, 0)
            long_k = Decimal(str(r_long["strike_price"])) if r_long else None
            r_short = self._pick_strike_by_delta(strikes, "PE", 0.30, -2, max_strike=long_k)
            l1 = self._build_leg(r_long, "PE", "BUY", expiry_dt) if r_long else None
            l2 = self._build_leg(r_short, "PE", "SELL", expiry_dt) if r_short else None
            return "BEARISH", [l1, l2] if (l1 and l2) else []

        if code == "BULL_PUT_SPREAD":
            r_short = self._pick_strike_by_delta(strikes, "PE", 0.25, -1)
            pair = (
                self._fit_credit_spread_to_budget(
                    strikes, r_short, "PE", expiry_dt, -1, risk_budget_inr, max_wing_pts=max_wing_pts
                )
                if r_short
                else None
            )
            return "BULLISH", [pair[0], pair[1]] if pair else []

        if code == "BEAR_CALL_SPREAD":
            r_short = self._pick_strike_by_delta(strikes, "CE", 0.25, 1)
            pair = (
                self._fit_credit_spread_to_budget(
                    strikes, r_short, "CE", expiry_dt, 1, risk_budget_inr, max_wing_pts=max_wing_pts
                )
                if r_short
                else None
            )
            return "BEARISH", [pair[0], pair[1]] if pair else []

        if code == "OI_WALL_CREDIT_SPREAD":
            spot_dec = Decimal(str(meta.get("spot_price") or "0"))

            def _build_put_wall() -> tuple[str, list[StrategyLegBlueprint]]:
                wall_k = Decimal(str(meta["oi_support_strike"])) if meta.get("oi_support_strike") else None
                r_short = (
                    self._pick_strike_near_level(strikes, wall_k, "PE", max_strike=spot_dec if spot_dec > 0 else None)
                    if wall_k is not None
                    else None
                ) or self._pick_strike_by_delta(
                    strikes, "PE", 0.25, -1, min_liquidity_score=float(spec.min_liquidity_score)
                )
                pair = (
                    self._fit_credit_spread_to_budget(
                        strikes, r_short, "PE", expiry_dt, -1, risk_budget_inr, max_wing_pts=max_wing_pts
                    )
                    if r_short
                    else None
                )
                return ("BULLISH", [pair[0], pair[1]]) if pair else ("BULLISH", [])

            def _build_call_wall() -> tuple[str, list[StrategyLegBlueprint]]:
                wall_k = Decimal(str(meta["oi_resistance_strike"])) if meta.get("oi_resistance_strike") else None
                r_short = (
                    self._pick_strike_near_level(strikes, wall_k, "CE", min_strike=spot_dec if spot_dec > 0 else None)
                    if wall_k is not None
                    else None
                ) or self._pick_strike_by_delta(
                    strikes, "CE", 0.25, 1, min_liquidity_score=float(spec.min_liquidity_score)
                )
                pair = (
                    self._fit_credit_spread_to_budget(
                        strikes, r_short, "CE", expiry_dt, 1, risk_budget_inr, max_wing_pts=max_wing_pts
                    )
                    if r_short
                    else None
                )
                return ("BEARISH", [pair[0], pair[1]]) if pair else ("BEARISH", [])

            if regime_name == "BEARISH_TREND" or bias_name == "BEARISH":
                return _build_call_wall()
            if regime_name == "BULLISH_TREND" or bias_name == "BULLISH":
                return _build_put_wall()
            # In SIDEWAYS_RANGE, evaluate both Put and Call wall spreads and pick cleaner cushion/credit
            put_d, put_legs = _build_put_wall()
            call_d, call_legs = _build_call_wall()
            if put_legs and call_legs:
                put_dist = float(abs(spot_dec - put_legs[0].strike_price)) if spot_dec > 0 else 0.0
                call_dist = float(abs(call_legs[0].strike_price - spot_dec)) if spot_dec > 0 else 0.0
                put_credit = float(put_legs[0].entry_price - put_legs[1].entry_price)
                call_credit = float(call_legs[0].entry_price - call_legs[1].entry_price)
                return (
                    (call_d, call_legs)
                    if (call_dist * max(0.5, call_credit) > put_dist * max(0.5, put_credit))
                    else (put_d, put_legs)
                )
            return (put_d, put_legs) if put_legs else (call_d, call_legs)

        if code in {"IRON_CONDOR", "SWING_THETA_CONDOR"}:
            sp = self._pick_strike_by_delta(strikes, "PE", 0.20, -2)
            sc = self._pick_strike_by_delta(strikes, "CE", 0.20, 2)
            put_pair = (
                self._fit_credit_spread_to_budget(
                    strikes, sp, "PE", expiry_dt, -1, risk_budget_inr, max_wing_pts=max_wing_pts
                )
                if sp
                else None
            )
            call_pair = (
                self._fit_credit_spread_to_budget(
                    strikes, sc, "CE", expiry_dt, 1, risk_budget_inr, max_wing_pts=max_wing_pts
                )
                if sc
                else None
            )
            return "NEUTRAL", [*put_pair, *call_pair] if (put_pair and call_pair) else []

        if code == "DEFINED_RISK_STRANGLE":
            sp = self._pick_strike_by_delta(strikes, "PE", 0.25, -1)
            sc = self._pick_strike_by_delta(strikes, "CE", 0.25, 1)
            put_pair = (
                self._fit_credit_spread_to_budget(
                    strikes, sp, "PE", expiry_dt, -1, risk_budget_inr, max_wing_pts=max_wing_pts
                )
                if sp
                else None
            )
            call_pair = (
                self._fit_credit_spread_to_budget(
                    strikes, sc, "CE", expiry_dt, 1, risk_budget_inr, max_wing_pts=max_wing_pts
                )
                if sc
                else None
            )
            return "NEUTRAL", [*put_pair, *call_pair] if (put_pair and call_pair) else []

        if code == "IRON_BUTTERFLY":
            center = self._pick_strike_row(strikes, 0)
            legs = (
                self._fit_iron_fly_to_budget(strikes, center, expiry_dt, risk_budget_inr, max_wing_pts=max_wing_pts)
                if center
                else []
            )
            return "NEUTRAL", legs

        if code == "MAX_PAIN_IRON_FLY" or code == "EXPIRY_ZERO_DTE_DECAY":
            mp = Decimal(str(meta["max_pain_strike"])) if meta.get("max_pain_strike") else None
            center = (
                self._pick_strike_near_level(strikes, mp, "CE") if mp is not None else None
            ) or self._pick_strike_row(strikes, 0)
            legs = (
                self._fit_iron_fly_to_budget(strikes, center, expiry_dt, risk_budget_inr, max_wing_pts=max_wing_pts)
                if center
                else []
            )
            return "NEUTRAL", legs

        if code == "BROKEN_WING_BUTTERFLY":
            eff_dir = (
                bias_name
                if bias_name in {"BULLISH", "BEARISH"}
                else ("BEARISH" if regime_name == "BEARISH_TREND" else "BULLISH")
            )
            opt = "PE" if eff_dir == "BEARISH" else "CE"
            atm_idx = next((idx for idx, row in enumerate(strikes) if row.get("is_atm")), None)
            if atm_idx is None:
                return eff_dir, []
            step_dir = -1 if eff_dir == "BEARISH" else 1
            body_idx = atm_idx + (2 * step_dir)
            far_idx = atm_idx + (5 * step_dir)
            far_idx = max(0, min(len(strikes) - 1, far_idx))
            if not (0 <= body_idx < len(strikes)) or far_idx == body_idx:
                return eff_dir, []
            l_near = self._build_leg(strikes[atm_idx], opt, "BUY", expiry_dt)
            l_body = self._build_leg(strikes[body_idx], opt, "SELL", expiry_dt)
            l_far = self._build_leg(strikes[far_idx], opt, "BUY", expiry_dt)
            if l_near and l_body and l_far:
                l_body.lots = 2
                return eff_dir, [l_near, l_body, l_far]
            return eff_dir, []

        if code == "SKEWED_IV_CREDIT_SPREAD":
            skew_val = float(meta.get("iv_skew_25d") or 0.0)
            if regime_name == "BEARISH_TREND" or (regime_name != "BULLISH_TREND" and skew_val < -1.5):
                wall_k = Decimal(str(meta["oi_resistance_strike"])) if meta.get("oi_resistance_strike") else None
                spot_dec = Decimal(str(meta.get("spot_price") or "0"))
                r_short = (
                    self._pick_strike_near_level(strikes, wall_k, "CE", min_strike=spot_dec if spot_dec > 0 else None)
                    if wall_k is not None
                    else None
                ) or self._pick_strike_by_delta(strikes, "CE", 0.22, 1)
                pair = (
                    self._fit_credit_spread_to_budget(
                        strikes, r_short, "CE", expiry_dt, 1, risk_budget_inr, max_wing_pts=max_wing_pts
                    )
                    if r_short
                    else None
                )
                return ("BEARISH", [pair[0], pair[1]]) if pair else ("BEARISH", [])
            wall_k = Decimal(str(meta["oi_support_strike"])) if meta.get("oi_support_strike") else None
            spot_dec = Decimal(str(meta.get("spot_price") or "0"))
            r_short = (
                self._pick_strike_near_level(strikes, wall_k, "PE", max_strike=spot_dec if spot_dec > 0 else None)
                if wall_k is not None
                else None
            ) or self._pick_strike_by_delta(strikes, "PE", 0.22, -1)
            pair = (
                self._fit_credit_spread_to_budget(
                    strikes, r_short, "PE", expiry_dt, -1, risk_budget_inr, max_wing_pts=max_wing_pts
                )
                if r_short
                else None
            )
            return ("BULLISH", [pair[0], pair[1]]) if pair else ("BULLISH", [])

        if code == "MEAN_REVERSION_VWAP_CONDOR":
            spot_dec = Decimal(str(meta.get("spot_price") or "0"))
            sup_k = Decimal(str(meta["oi_support_strike"])) if meta.get("oi_support_strike") else None
            res_k = Decimal(str(meta["oi_resistance_strike"])) if meta.get("oi_resistance_strike") else None
            sp = (
                self._pick_strike_near_level(strikes, sup_k, "PE", max_strike=spot_dec if spot_dec > 0 else None)
                if sup_k is not None
                else None
            ) or self._pick_strike_by_delta(strikes, "PE", 0.18, -2)
            sc = (
                self._pick_strike_near_level(strikes, res_k, "CE", min_strike=spot_dec if spot_dec > 0 else None)
                if res_k is not None
                else None
            ) or self._pick_strike_by_delta(strikes, "CE", 0.18, 2)
            put_pair = (
                self._fit_credit_spread_to_budget(
                    strikes, sp, "PE", expiry_dt, -1, risk_budget_inr, max_wing_pts=max_wing_pts
                )
                if sp
                else None
            )
            call_pair = (
                self._fit_credit_spread_to_budget(
                    strikes, sc, "CE", expiry_dt, 1, risk_budget_inr, max_wing_pts=max_wing_pts
                )
                if sc
                else None
            )
            return "NEUTRAL", [*put_pair, *call_pair] if (put_pair and call_pair) else []

        return "NEUTRAL", []

    async def _lookup_historical_performance(
        self,
        db: AsyncSession,
        strategy_code: str,
        underlying_name: str,
    ) -> tuple[Decimal | None, Decimal | None]:
        """Lookup real closed journal or latest backtest expectancy & profit factor for strategy scoring."""
        journal_rows = (
            await db.scalars(
                select(TradeJournal)
                .where(
                    TradeJournal.strategy_code == strategy_code,
                    TradeJournal.underlying_name == underlying_name,
                    TradeJournal.outcome_status.in_(["WIN", "LOSS", "BREAKEVEN"]),
                )
                .order_by(desc(TradeJournal.exit_ts))
                .limit(50)
            )
        ).all()
        if len(journal_rows) >= 5:
            pnls = [r.net_pnl_inr for r in journal_rows]
            wins = sum((p for p in pnls if p > Decimal("0")), Decimal("0.00"))
            losses = abs(sum((p for p in pnls if p < Decimal("0")), Decimal("0.00")))
            exp = (sum(pnls, Decimal("0.00")) / Decimal(len(pnls))).quantize(Decimal("0.01"))
            pf = (wins / losses).quantize(Decimal("0.01")) if losses > Decimal("0") else Decimal("2.50")
            return exp, pf

        # Fallback to a qualified recorded backtest baseline (C4): synthetic
        # or model-generated runs, in-sample bases and <30 OOS trades never
        # supply scoring history or avert the EXPECTANCY_UNAVAILABLE veto.
        # Expectancy is normalized per lot before use.
        bt_runs = (
            await db.scalars(
                select(BacktestRun)
                .where(
                    BacktestRun.underlying_name == underlying_name,
                    BacktestRun.status == "COMPLETED",
                    BacktestRun.is_synthetic.is_(False),
                )
                .order_by(desc(BacktestRun.completed_at))
                .limit(10)
            )
        ).all()
        for run in bt_runs:
            param = await db.scalar(select(BacktestParameter).where(BacktestParameter.backtest_run_id == run.id))
            if param and (param.strategy_params or {}).get("strategy_code") == strategy_code:
                metric = await db.scalar(select(BacktestMetric).where(BacktestMetric.backtest_run_id == run.id))
                if metric is None:
                    continue
                qualified, _reason, _oos = backtest_baseline_qualification(
                    is_synthetic=bool(run.is_synthetic),
                    data_source=run.data_source,
                    total_trades=int(metric.total_trades or 0),
                    validation_config=param.validation_config or {},
                )
                if not qualified:
                    continue
                vc = param.validation_config or {}
                per_lot_ev = normalize_backtest_expectancy(
                    expectancy_per_trade_inr=Decimal(str(metric.expectancy_inr)),
                    avg_lots_per_trade=vc.get("avg_lots_per_trade"),
                )
                return per_lot_ev, metric.profit_factor
        return None, None

    @staticmethod
    def _compute_portfolio_greeks_and_pop(
        legs: list[StrategyLegBlueprint],
        strategy_code: str,
        *,
        payoff_legs: list[OptionLegSpec] | None = None,
        spot_price: Decimal | None = None,
        vol_pct: float | None = None,
        t_expiry_years: float | None = None,
        estimated_charges_inr: Decimal = Decimal("0.00"),
    ) -> tuple[dict[str, str], Decimal | None]:
        # Per-share Greeks scale by units held: lots * lot_size (H9). Omitting
        # lot_size understates portfolio Greeks by the lot-size factor (65x
        # on NIFTY) for every downstream hedge/risk consumer.
        net_delta = sum(
            (
                (leg.delta or Decimal("0"))
                * Decimal(leg.lots * leg.lot_size)
                * (1 if leg.side == "BUY" else -1)
                for leg in legs
            ),
            Decimal("0"),
        )
        net_gamma = sum(
            (
                (leg.gamma or Decimal("0"))
                * Decimal(leg.lots * leg.lot_size)
                * (1 if leg.side == "BUY" else -1)
                for leg in legs
            ),
            Decimal("0"),
        )
        net_theta = sum(
            (
                (leg.theta or Decimal("0"))
                * Decimal(leg.lots * leg.lot_size)
                * (1 if leg.side == "BUY" else -1)
                for leg in legs
            ),
            Decimal("0"),
        )
        net_vega = sum(
            (
                (leg.vega or Decimal("0"))
                * Decimal(leg.lots * leg.lot_size)
                * (1 if leg.side == "BUY" else -1)
                for leg in legs
            ),
            Decimal("0"),
        )

        # Breakeven-based P(profit) only. Structures whose expiry payoff cannot
        # be expressed on a single underlying/expiry (pairs, calendars) or that
        # lack the inputs for an honest estimate return None; gates treat a
        # missing POP/EV as unavailable rather than substituting a default.
        pop_pct: Decimal | None = None
        single_expiry = len({leg.expiry_date for leg in legs}) <= 1
        if (
            payoff_legs
            and single_expiry
            and strategy_code != "PAIR_RELATIVE_STRENGTH_SPREAD"
            and spot_price is not None
            and vol_pct is not None
            and t_expiry_years is not None
        ):
            pop_pct = compute_breakeven_pop_pct(
                legs=payoff_legs,
                spot_price=spot_price,
                vol_pct=vol_pct,
                t_expiry_years=t_expiry_years,
                estimated_charges_inr=estimated_charges_inr,
            )

        return {
            "net_delta": str(net_delta.quantize(Decimal("0.0001"))),
            "net_gamma": str(net_gamma.quantize(Decimal("0.000001"))),
            "net_theta_per_day": str(net_theta.quantize(Decimal("0.01"))),
            "net_vega_per_1pct": str(net_vega.quantize(Decimal("0.01"))),
        }, pop_pct

    async def generate_candidates(
        self,
        db: AsyncSession,
        *,
        underlying: str = "NIFTY",
        timeframe: str = "5m",
        capital_inr: Decimal | None = None,
        risk_pct: Decimal | None = None,
        asset_filter: str | None = None,
        now_ist: datetime | None = None,
        use_fast_cost_estimate: bool = False,
        versions_by_code: dict[str, StrategyVersion] | None = None,
        preloaded_context: dict[str, Any] | None = None,
        preloaded_pulse: dict[str, Any] | None = None,
        preloaded_intel: dict[str, Any] | None = None,
        preloaded_scoreboard: dict[str, Any] | None = None,
        user_id: uuid.UUID | None = None,
        execution_mode: str | None = None,
    ) -> dict[str, Any]:
        # execution_mode="PAPER" (scanner paper path only) enables the
        # paper-only EV>0 calibration; default None keeps live 15%/20%.
        # resolve_ev_hurdle_ratio re-checks runtime mode + live flag.
        versions_by_code = versions_by_code or await sync_strategy_catalog(db)
        u_name = underlying.strip().upper()
        t_gen0 = asyncio.get_running_loop().time()
        if preloaded_context is not None:
            regime = preloaded_context["regime"]
            indicators = preloaded_context["indicators"]
            chain = preloaded_context["chain"]
            vol = preloaded_context["volatility"]
            mtf = preloaded_context["mtf"]
            spot_inst = preloaded_context["spot_inst"]
            spot_quote = preloaded_context["spot_quote"]
            t_reg = t_ch = t_vol = t_mtf = t_spot = t_gen0
        else:
            regime, indicators = await self.analytics.get_market_regime(db, u_name, timeframe=timeframe)
            t_reg = asyncio.get_running_loop().time()
            chain = await self.analytics.get_enriched_option_chain(db, u_name)
            t_ch = asyncio.get_running_loop().time()
            vol = await self.analytics.get_volatility(db, u_name)
            t_vol = asyncio.get_running_loop().time()
            mtf = await self.analytics.get_mtf_confluence(db, u_name)
            t_mtf = asyncio.get_running_loop().time()

            spot_inst = await self.analytics.market_svc.get_instrument(db, u_name)
            spot_quote = await self.analytics.market_svc.get_quote_for_symbol(db, spot_inst.trading_symbol)
            t_spot = asyncio.get_running_loop().time()
        logger.info(
            "strategy_generate_stage_timing",
            symbol=u_name,
            regime_ms=int((t_reg - t_gen0) * 1000),
            chain_ms=int((t_ch - t_reg) * 1000),
            vol_ms=int((t_vol - t_ch) * 1000),
            mtf_ms=int((t_mtf - t_vol) * 1000),
            spot_ms=int((t_spot - t_mtf) * 1000),
        )
        of_ratio = float((spot_quote.get("order_flow") or {}).get("imbalance_ratio") or 0.0)

        if user_id is not None:
            profile = await db.scalar(select(RiskProfile).where(RiskProfile.user_id == user_id))
        else:
            # Single-operator fallback for internal scans without a user context.
            profile = await db.scalar(select(RiskProfile).order_by(RiskProfile.created_at).limit(1))
        eff_capital = capital_inr or (profile.capital_inr if profile else Decimal("50000.00"))
        _settings_sa = get_settings()
        small_account = is_small_account_profile(profile)
        # H-16(b): small-capital determination uses broker/paper equity,
        # never self-declared capital. Unknown equity fails closed
        # (gate applies).
        _gate_equity: Decimal | None = None
        if profile is not None:
            try:
                from app.risk.state import compute_live_risk_state

                _rs = await compute_live_risk_state(
                    db,
                    broker=self.broker,
                    user_id=profile.user_id,
                    execution_mode=_settings_sa.trading_mode.value,
                    profile=profile,
                    use_funds_cache=True,
                )
                _gate_equity = _rs.broker_equity_inr
            except Exception:
                _gate_equity = None
        small_capital = _gate_equity is None or _gate_equity < _settings_sa.small_account_capital_threshold_inr
        max_wing_pts = _settings_sa.small_account_max_wing_pts if small_account else None
        eff_risk_pct = risk_pct or (
            min(profile.risk_per_trade_pct, profile.max_risk_per_trade_pct) if profile else Decimal("0.50")
        )
        eff_max_exposure_pct = profile.max_open_exposure_pct if profile else Decimal("40.00")
        risk_budget_inr = (eff_capital * eff_risk_pct / Decimal("100")).quantize(Decimal("0.01"))
        max_exposure_inr = (eff_capital * eff_max_exposure_pct / Decimal("100")).quantize(Decimal("0.01"))

        def _dec_or_none(val: Any) -> Decimal | None:
            if val is None or val == "":
                return None
            try:
                return Decimal(str(val))
            except Exception:
                return None

        greeks_flow = chain.get("greeks_flow") or {}
        pulse: dict[str, Any] = {}
        if preloaded_pulse is not None:
            pulse = preloaded_pulse
        else:
            try:
                pulse = await get_market_pulse(db, self.broker)
            except Exception:
                pulse = {}
        cal_map: dict[str, float] = {}
        pair_cal_map: dict[tuple[str, str], dict[str, Any]] = {}
        quarantined_pairs: set[tuple[str, str]] = set()
        if get_settings().adaptive_learning_enabled:
            try:
                sb = (
                    preloaded_scoreboard
                    if preloaded_scoreboard is not None
                    else await compute_learning_scoreboard(db, lookback_days=45)
                )
                if sb.get("adaptive_ready"):
                    cal_map = dict(sb.get("calibration_by_strategy") or {})
                    for row in sb.get("by_strategy_regime") or []:
                        k = (str(row.get("strategy_code") or "").upper(), str(row.get("market_regime") or "").upper())
                        pair_cal_map[k] = row
                        if bool(row.get("quarantined")) or (
                            int(row.get("trades") or 0) >= 10
                            and (
                                float(row.get("profit_factor") or 1.0) < 0.85
                                or float(row.get("net_pnl_inr") or 0.0) < 0
                            )
                        ):
                            quarantined_pairs.add(k)
            except Exception:
                cal_map = {}

        fii_net_bias = "NEUTRAL"
        fii_flow_score: float | None = None
        fii_positioning_bucket: str | None = None
        fii_age_trading_days: int | None = None
        intel_tags: dict[str, Any] = {}
        try:
            intel_ctx = preloaded_intel if preloaded_intel is not None else await get_intel_context(db)
            fii_obj = intel_ctx.get("fii_dii") or {}
            if fii_obj.get("status") == "AVAILABLE":
                fii_net_bias = str(fii_obj.get("net_bias") or "NEUTRAL").upper()
                raw_flow = fii_obj.get("flow_score")
                fii_flow_score = float(raw_flow) if raw_flow is not None else None
            positioning = fii_obj.get("positioning") or {}
            if positioning.get("status") == "AVAILABLE":
                fii_positioning_bucket = str(positioning.get("bucket") or "") or None
            raw_age = fii_obj.get("age_trading_days")
            fii_age_trading_days = int(raw_age) if raw_age is not None else None
            intel_tags = {
                "fii_age_trading_days": fii_age_trading_days,
                "fii_flow_score": fii_flow_score,
                "fii_positioning_bucket": fii_positioning_bucket,
                "fii_positioning_net_zscore_60": positioning.get("net_zscore_60"),
                "fii_cum_5d_net_cr": fii_obj.get("cum_5d_net_cr"),
                "event_risk_active": bool(intel_ctx.get("event_risk_active")),
            }
        except Exception:
            fii_net_bias = "NEUTRAL"

        intraday_proxies: dict[str, Any] = {}
        try:
            from app.intel.intraday_proxies import compute_intraday_institutional_proxies

            intraday_proxies = await compute_intraday_institutional_proxies(db, underlying_name=u_name)
        except Exception:
            intraday_proxies = {}
        if intraday_proxies.get("status") == "AVAILABLE":
            intel_tags["intraday_oi_buildup"] = intraday_proxies.get("oi_buildup")
            intel_tags["futures_basis_pts"] = intraday_proxies.get("futures_basis_pts")
            intel_tags["atm_band_oi_change"] = intraday_proxies.get("atm_band_oi_change")

        strikes = chain.get("strikes") or []
        expiry_dt = date.fromisoformat(chain["expiry_date"])
        eff_now_ist = now_ist.astimezone(IST) if now_ist is not None else utc_now().astimezone(IST)
        today_ist = eff_now_ist.date()
        expiry_dte_days = max(0, (expiry_dt - today_ist).days)
        signal_dir = "NEUTRAL"
        if regime.bias in {"BULLISH", "BEARISH"}:
            signal_dir = regime.bias
        elif indicators.breakout_signal == "BULLISH_BREAKOUT" or (
            indicators.supertrend_direction == "BULLISH" and int(mtf.get("alignment_score") or 0) >= 25
        ):
            signal_dir = "BULLISH"
        elif indicators.breakout_signal == "BEARISH_BREAKDOWN" or (
            indicators.supertrend_direction == "BEARISH" and int(mtf.get("alignment_score") or 0) <= -25
        ):
            signal_dir = "BEARISH"
        chain = {**chain, "signal_direction": signal_dir}

        quant_ctx = QuantEdgeContext(
            spot_price=_dec_or_none(chain.get("spot_price")) or indicators.latest_close,
            total_net_gex=_dec_or_none(chain.get("total_net_gex")),
            gamma_flip_strike=_dec_or_none(chain.get("gamma_flip_strike")),
            max_pain_strike=_dec_or_none(chain.get("max_pain_strike")),
            oi_resistance_strike=_dec_or_none(chain.get("oi_resistance_strike")),
            oi_support_strike=_dec_or_none(chain.get("oi_support_strike")),
            pcr_oi=_dec_or_none(chain.get("pcr_oi")),
            iv_skew_25d=_dec_or_none(chain.get("iv_skew_25d")),
            iv_term_spread=_dec_or_none(chain.get("iv_term_spread")),
            net_call_oi_change=greeks_flow.get("net_call_oi_change"),
            net_put_oi_change=greeks_flow.get("net_put_oi_change"),
            dominant_positioning=str(greeks_flow.get("dominant_positioning") or ""),
            iv_percentile=_dec_or_none(vol.get("iv_percentile")),
            iv_history_status=str(vol.get("iv_history_status") or ""),
            parkinson_hv_pct=_dec_or_none(vol.get("parkinson_hv_pct")),
            adx_14=indicators.adx_14,
            supertrend_direction=indicators.supertrend_direction,
            vwap=indicators.vwap,
            cpr=dict(indicators.cpr or {}),
            volume_profile=dict(indicators.volume_profile or {}),
            orb_status=str((indicators.orb or {}).get("status") or ""),
            vix_level=_dec_or_none(pulse.get("vix_level")),
            vix_change_pct=_dec_or_none(pulse.get("vix_change_pct")),
            vix_provenance=str(pulse.get("vix_provenance") or "") or None,
            # Pulse breadth is already on the percent scale (-100..100)
            # that scoring thresholds use.
            constituent_breadth_score=(
                float(pulse["constituent_breadth_score"])
                if pulse.get("constituent_breadth_score") is not None
                else None
            ),
            breadth_provenance=str(pulse.get("breadth_provenance") or "") or None,
            expiry_dte_days=expiry_dte_days,
            macd_histogram=indicators.macd_histogram,
            vwap_upper_1sd=indicators.vwap_upper_1sd,
            vwap_lower_1sd=indicators.vwap_lower_1sd,
            fii_net_bias=fii_net_bias,
            fii_flow_score=fii_flow_score,
            fii_positioning_bucket=fii_positioning_bucket,
            fii_age_trading_days=fii_age_trading_days,
            intraday_oi_buildup=(
                str(intraday_proxies.get("oi_buildup")) if intraday_proxies.get("oi_buildup") else None
            ),
            futures_basis_pts=(
                float(intraday_proxies["futures_basis_pts"])
                if intraday_proxies.get("futures_basis_pts") is not None
                else None
            ),
            vwap_cross_count_12=getattr(indicators, "vwap_cross_count_12", 0),
            choppiness_index=getattr(indicators, "choppiness_index", None),
            is_chop_regime=(regime.regime == "SIDEWAYS_RANGE" and getattr(indicators, "vwap_cross_count_12", 0) >= 3),
        )

        avail_expiries = [date.fromisoformat(str(e)) for e in (chain.get("available_expiries") or [])]
        swing_expiry_dt = next(
            (e for e in avail_expiries if (e - today_ist).days >= 2),
            avail_expiries[1] if len(avail_expiries) > 1 else expiry_dt,
        )
        swing_chain = (
            await self.analytics.get_enriched_option_chain(
                db,
                u_name,
                expiry_date=swing_expiry_dt,
                include_term_structure=False,
                max_quote_strikes=21,
            )
            if swing_expiry_dt != expiry_dt
            else chain
        )
        t_sw = asyncio.get_running_loop().time()
        logger.info(
            "strategy_generate_swing_done",
            symbol=u_name,
            elapsed_ms=int((t_sw - t_gen0) * 1000),
            swing_expiry=swing_expiry_dt.isoformat(),
        )
        swing_chain = {**swing_chain, "signal_direction": signal_dir}
        swing_strikes = swing_chain.get("strikes") or strikes

        atm_iv = Decimal(vol["atm_iv_pct"]) if vol.get("atm_iv_pct") else None
        hv_20 = Decimal(vol["hv_20_pct"]) if vol.get("hv_20_pct") else None
        ref_hv = quant_ctx.parkinson_hv_pct or hv_20
        vrp_val = (atm_iv - ref_hv).quantize(Decimal("0.01")) if (atm_iv is not None and ref_hv is not None) else None
        base_gamma_blast = evaluate_gamma_blast(
            chain=chain,
            indicators=indicators,
            market_regime=regime.regime,
            direction=signal_dir,
            now_ist=eff_now_ist,
            iv_percentile=quant_ctx.iv_percentile,
            iv_history_status=quant_ctx.iv_history_status,
            vrp_pct=vrp_val,
            mtf_alignment_score=int(mtf.get("alignment_score") or 0),
            mtf_bias=str(mtf.get("bias") or ""),
            constituent_breadth_score=quant_ctx.constituent_breadth_score,
            order_flow_ratio=of_ratio,
        )
        chain = {**chain, "gamma_blast": base_gamma_blast}
        atr_val = indicators.atr_14 or Decimal("30.00")
        spot_dec = Decimal(str(chain.get("spot_price") or indicators.latest_close or "24500.00"))

        # Compute remaining-session expected move (for intraday time-left reality checks)
        remaining_em_pts: Decimal | None = None
        if atm_iv is not None and spot_dec > Decimal("0"):
            one_day_em = (spot_dec * (atm_iv / Decimal("100")) / Decimal(str(math.sqrt(252.0)))).quantize(
                Decimal("0.01")
            )
            exp_full = _dec_or_none(vol.get("expected_move_points"))
            base_em = min(one_day_em, exp_full) if (exp_full is not None and exp_full > Decimal("0")) else one_day_em
            if eff_now_ist.weekday() < 5 and time(9, 15) <= eff_now_ist.time() <= NSE_MARKET_CLOSE:
                close_dt = datetime.combine(eff_now_ist.date(), NSE_MARKET_CLOSE, tzinfo=IST)
                rem_mins = max(15.0, (close_dt - eff_now_ist).total_seconds() / 60.0)
                rem_frac = max(0.22, min(1.0, rem_mins / 390.0))
                remaining_em_pts = (base_em * Decimal(str(math.sqrt(rem_frac)))).quantize(Decimal("0.01"))
            else:
                remaining_em_pts = base_em
        quant_ctx.remaining_expected_move_pts = remaining_em_pts

        # Lookup active non-option instruments (FUT & EQ) for multi-asset strategies
        fut_inst = await db.scalar(
            select(Instrument)
            .where(
                Instrument.underlying_name == u_name,
                Instrument.instrument_type.in_(["FUTIDX", "FUTSTK"]),
                Instrument.is_active.is_(True),
            )
            .order_by(Instrument.expiry_date.asc())
            .limit(1)
        )
        eq_inst = await db.scalar(
            select(Instrument)
            .where(
                Instrument.underlying_name == u_name,
                Instrument.instrument_type == "EQ",
                Instrument.is_active.is_(True),
            )
            .limit(1)
        )

        generated: list[GeneratedStrategyCandidate] = []
        persisted_records: list[dict[str, Any]] = []
        pending_persist: list[dict[str, Any]] = []
        pending_ml: list[Any] = []
        normalized_filter = (asset_filter or "ALL").upper()

        for spec in STRATEGY_CATALOG:
            if not spec.is_defined_risk:
                continue
            if normalized_filter != "ALL" and spec.asset_class != normalized_filter:
                continue
            if regime.regime not in spec.eligible_regimes:
                continue

            legs: list[StrategyLegBlueprint] = []
            direction = regime.bias if regime.bias in {"BULLISH", "BEARISH"} else "NEUTRAL"
            payoff_breakevens: list[Decimal] = []
            margin_total = Decimal("0.00")
            # Round-trip charges (H1): entry + expected exit (+ exercise STT
            # on expiry holds), one figure for payoff/EV/max-loss/cost gate.
            total_charges = Decimal("40.00")
            stop_risk_lot = Decimal("0.00")
            premium_at_risk_lot = Decimal("0.00")
            max_loss_lot = Decimal("0.00")
            max_profit_lot: Decimal | None = None
            sl_px = Decimal("0.05")
            tgt_px = Decimal("0.05")
            net_entry = Decimal("0.00")
            rr = Decimal("1.00")
            payoff_legs: list[OptionLegSpec] = []

            if spec.asset_class in {"FUTURES", "EQUITY"}:
                asset_inst = fut_inst if spec.asset_class == "FUTURES" else eq_inst
                if asset_inst is None:
                    continue
                aq = await self.broker.get_quote(asset_inst.exchange, asset_inst.token, asset_inst.trading_symbol)
                side = "SELL" if (spec.asset_class == "FUTURES" and direction == "BEARISH") else "BUY"
                entry_px = (aq.ask_price if side == "BUY" else aq.bid_price) or aq.ltp
                if entry_px <= Decimal("0"):
                    continue
                liq_score, _ = score_contract_liquidity(
                    bid_price=aq.bid_price,
                    ask_price=aq.ask_price,
                    volume=aq.volume or 0,
                    open_interest=aq.open_interest or 0,
                )
                stop_dist = max(Decimal("1.00"), (atr_val * Decimal("1.5")).quantize(Decimal("0.05")))
                tgt_dist = max(Decimal("1.50"), (atr_val * Decimal("2.6")).quantize(Decimal("0.05")))
                sl_px = max(
                    Decimal("0.05"),
                    (entry_px - stop_dist if side == "BUY" else entry_px + stop_dist).quantize(Decimal("0.05")),
                )
                tgt_px = max(
                    Decimal("0.05"),
                    (entry_px + tgt_dist if side == "BUY" else entry_px - tgt_dist).quantize(Decimal("0.05")),
                )
                exp_dt = asset_inst.expiry_date or (today_ist + timedelta(days=30))
                legs = [
                    StrategyLegBlueprint(
                        token=asset_inst.token,
                        trading_symbol=asset_inst.trading_symbol,
                        option_type="FUT" if spec.asset_class == "FUTURES" else "EQ",
                        side=side,
                        strike_price=entry_px,
                        expiry_date=exp_dt,
                        lot_size=max(1, asset_inst.lot_size),
                        lots=1,
                        entry_price=entry_px,
                        bid_price=aq.bid_price,
                        ask_price=aq.ask_price,
                        liquidity_score=liq_score,
                        exchange=asset_inst.exchange,
                        instrument_type=asset_inst.instrument_type,
                    )
                ]
                total_charges = await self._round_trip_charges_for_legs(
                    legs,
                    asset_class=spec.asset_class,
                    fast_estimate=use_fast_cost_estimate,
                    strategy_code=spec.strategy_code,
                )
                margin_total = await self._cached_total_margin(
                    [
                        MarginLegRequest(
                            exchange=asset_inst.exchange,
                            token=asset_inst.token,
                            trading_symbol=asset_inst.trading_symbol,
                            side=side,
                            quantity=legs[0].lot_size,
                            price=entry_px,
                        )
                    ],
                    asset_class=spec.asset_class,
                    fast_estimate=use_fast_cost_estimate,
                )
                net_entry = entry_px
                # Linear assets: stop-based max loss (margin/liquidation
                # bound), now on round-trip charges. Premium-at-risk is not
                # defined for futures/equity; report stop risk for both.
                max_loss_lot = (stop_dist * Decimal(legs[0].lot_size)) + total_charges
                stop_risk_lot = max_loss_lot
                premium_at_risk_lot = max_loss_lot
                max_profit_lot = (tgt_dist * Decimal(legs[0].lot_size)) - total_charges
                rr = (max_profit_lot / max_loss_lot).quantize(Decimal("0.01")) if max_loss_lot > 0 else Decimal("1.00")
                payoff_breakevens = [entry_px]
            elif spec.strategy_code == "CALENDAR_IV_TERM_SPREAD":
                if swing_expiry_dt == expiry_dt or not strikes or not swing_strikes:
                    continue
                opt_t = "PE" if direction == "BEARISH" else "CE"
                front_row = self._pick_strike_row(strikes, 0)
                far_row = self._pick_strike_row(swing_strikes, 0)
                if not (front_row and far_row):
                    continue
                short_leg = self._build_leg(front_row, opt_t, "SELL", expiry_dt)
                long_leg = self._build_leg(far_row, opt_t, "BUY", swing_expiry_dt)
                if not (short_leg and long_leg):
                    continue
                legs = [short_leg, long_leg]
                direction = "NEUTRAL"
                total_charges = await self._round_trip_charges_for_legs(
                    legs,
                    fast_estimate=use_fast_cost_estimate,
                    hold_to_expiry=(expiry_dt == today_ist),
                    spot_price=spot_dec,
                    strategy_code=spec.strategy_code,
                )
                margin_total = await self._cached_total_margin(
                    [
                        MarginLegRequest(
                            token=leg.token,
                            trading_symbol=leg.trading_symbol,
                            side=leg.side,
                            quantity=leg.lot_size,
                            price=leg.entry_price,
                        )
                        for leg in legs
                    ],
                    fast_estimate=use_fast_cost_estimate,
                )
                raw_debit = long_leg.entry_price - short_leg.entry_price
                if raw_debit <= Decimal("0"):
                    # A calendar priced at a credit is a stale-quote artefact,
                    # not a tradeable debit structure (M9).
                    continue
                net_debit = max(Decimal("1.00"), raw_debit)
                net_entry = net_debit
                sl_px = max(Decimal("0.05"), (net_debit * Decimal("0.70")).quantize(Decimal("0.05")))
                tgt_px = (net_debit * Decimal("1.35")).quantize(Decimal("0.05"))
                # H7: calendar max loss is the full debit at risk, not the
                # 30% stop distance (the front leg can gap through the stop).
                stop_risk_lot = (max(Decimal("0.05"), net_debit - sl_px) * Decimal(long_leg.lot_size)) + total_charges
                premium_at_risk_lot = (net_debit * Decimal(long_leg.lot_size)) + total_charges
                max_loss_lot = premium_at_risk_lot
                max_profit_lot = (max(Decimal("0.05"), tgt_px - net_debit) * Decimal(long_leg.lot_size)) - total_charges
                rr = (max_profit_lot / max_loss_lot).quantize(Decimal("0.01")) if max_loss_lot > 0 else Decimal("0.00")
                payoff_breakevens = [short_leg.strike_price]
            elif spec.strategy_code == "PAIR_RELATIVE_STRENGTH_SPREAD":
                peer_sym = (
                    "NIFTY"
                    if u_name == "BANKNIFTY"
                    else ("BANKNIFTY" if u_name == "NIFTY" else ("INFY" if u_name == "TCS" else "NIFTY"))
                )
                peer_has_inst = await db.scalar(
                    select(Instrument.id)
                    .where(
                        Instrument.underlying_name == peer_sym,
                        Instrument.is_active.is_(True),
                    )
                    .limit(1)
                )
                if peer_has_inst is None:
                    continue
                rs_val = 0.0
                try:
                    sec = await self.analytics.get_sector_correlation(db)
                    rs_map = {
                        s["symbol"]: float(s.get("relative_strength_vs_nifty") or 0) for s in sec.get("sectors") or []
                    }
                    rs_val = rs_map.get(u_name, 0.0)
                except Exception as exc:
                    logger.debug("sector_relative_strength_unavailable", symbol=u_name, error=str(exc))
                    continue
                if abs(rs_val) < 0.35:
                    continue
                direction = "BULLISH" if rs_val > 0 else "BEARISH"
                lead_opt = "PE" if direction == "BEARISH" else "CE"
                lag_opt = "CE" if lead_opt == "PE" else "PE"
                try:
                    peer_chain = await self.analytics.get_enriched_option_chain(
                        db, peer_sym, include_term_structure=False, max_quote_strikes=7
                    )
                except Exception as exc:
                    logger.debug("pair_peer_chain_skip", peer=peer_sym, error=str(exc))
                    continue
                peer_strikes = peer_chain.get("strikes") or []
                r1 = self._pick_strike_row(strikes, 0)
                r2 = self._pick_strike_row(peer_strikes, 0)
                if not (r1 and r2):
                    continue
                peer_exp = date.fromisoformat(peer_chain["expiry_date"])
                l1 = self._build_leg(r1, lead_opt, "BUY", expiry_dt)
                l2 = self._build_leg(r2, lag_opt, "BUY", peer_exp)
                if not (l1 and l2):
                    continue
                if u_name in rs_map and abs(rs_map[u_name]) >= 0.25:
                    direction = "BULLISH" if rs_map[u_name] > 0 else "BEARISH"
                n1 = l1.entry_price * Decimal(l1.lot_size)
                n2 = max(Decimal("1"), l2.entry_price * Decimal(l2.lot_size))
                l2.lots = max(1, min(3, round(float(n1 / n2))))
                legs = [l1, l2]
                total_charges = await self._round_trip_charges_for_legs(
                    legs,
                    fast_estimate=use_fast_cost_estimate,
                    spot_price=spot_dec,
                    strategy_code=spec.strategy_code,
                )
                margin_total = n1 + (l2.entry_price * Decimal(l2.lot_size * l2.lots))
                net_entry = l1.entry_price + l2.entry_price
                sl_px = max(Decimal("0.05"), (net_entry * Decimal("0.72")).quantize(Decimal("0.05")))
                tgt_px = (net_entry * Decimal("1.42")).quantize(Decimal("0.05"))
                # Pair risk percentages remain a documented approximation
                # (M9 deferred); premium at risk is the full debit paid.
                premium_at_risk_lot = margin_total + total_charges
                max_loss_lot = (margin_total * Decimal("0.28")) + total_charges
                stop_risk_lot = max_loss_lot
                max_profit_lot = (margin_total * Decimal("0.42")) - total_charges
                rr = (max_profit_lot / max_loss_lot).quantize(Decimal("0.01")) if max_loss_lot > 0 else Decimal("1.40")
                payoff_breakevens = [l1.strike_price]
            else:
                use_swing_chain = spec.trading_style == "SWING"
                strat_strikes = swing_strikes if use_swing_chain else strikes
                strat_exp = swing_expiry_dt if use_swing_chain else expiry_dt
                strat_meta = swing_chain if use_swing_chain else chain
                # Fit credit wings against the SAME sleeve-capped, IV-adjusted
                # budget used for lot sizing below. Fitting to the full
                # risk_budget_inr picked wings whose max loss exceeded the
                # premium/0DTE sleeve budget, so sizing returned 0 lots even
                # though a narrower defined-risk wing fits.
                _fit_settings = get_settings()
                _fit_is_sv = is_short_vol_strategy(
                    strategy_code=spec.strategy_code,
                    category=spec.category,
                    is_defined_risk=spec.is_defined_risk,
                )
                _fit_iv_gate = evaluate_iv_regime_gate(
                    is_short_vol=_fit_is_sv,
                    iv_percentile=quant_ctx.iv_percentile,
                    iv_history_status=quant_ctx.iv_history_status,
                    require_valid_ivp_for_short_vol=False,
                    full_min=_fit_settings.ivp_short_vol_full_min,
                    half_min=_fit_settings.ivp_short_vol_half_min,
                )
                _fit_risk_pct = sleeve_capped_risk_pct(
                    eff_risk_pct=eff_risk_pct,
                    is_short_vol=_fit_is_sv,
                    dte_days=max(0, (strat_exp - today_ist).days),
                    asset_class=spec.asset_class,
                    iv_allowed=bool(_fit_iv_gate["allowed"]),
                    iv_size_multiplier=_fit_iv_gate["size_multiplier"],
                )
                _fit_budget_inr = (eff_capital * _fit_risk_pct / Decimal("100")).quantize(Decimal("0.01"))
                direction, legs = self._assemble_legs(
                    spec,
                    strat_strikes,
                    strat_exp,
                    regime.regime,
                    regime.bias,
                    chain_meta=strat_meta,
                    risk_budget_inr=_fit_budget_inr,
                    max_wing_pts=max_wing_pts,
                )
                if not legs:
                    continue

                first_leg = legs[0]
                total_charges = await self._round_trip_charges_for_legs(
                    legs,
                    fast_estimate=use_fast_cost_estimate,
                    hold_to_expiry=(strat_exp == today_ist),
                    spot_price=spot_dec,
                    strategy_code=spec.strategy_code,
                )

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
                    continue

                margin_total = await self._cached_total_margin(
                    [
                        MarginLegRequest(
                            token=leg.token,
                            trading_symbol=leg.trading_symbol,
                            side=leg.side,
                            quantity=leg.lot_size * max(1, leg.lots),
                            price=leg.entry_price,
                        )
                        for leg in legs
                    ],
                    fast_estimate=use_fast_cost_estimate,
                    defined_risk_max_loss=payoff.max_loss_inr,
                )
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
                payoff_breakevens = payoff.breakevens
                if len(legs) == 1:
                    delta_abs = abs(float(first_leg.delta)) if first_leg.delta is not None else 0.50
                    spot_risk = min(
                        spot_dec * Decimal("0.0085"),
                        max(spot_dec * Decimal("0.0025"), atr_val * Decimal("1.2")),
                    )
                    raw_opt_stop = (spot_risk * Decimal(str(max(0.25, delta_abs)))) / max(
                        Decimal("1.00"), first_leg.entry_price
                    )
                    if spec.strategy_code == "EXPIRY_GAMMA_BLAST":
                        vol_stop_frac = Decimal("0.25")
                        target_rr_mult = Decimal("2.20")
                    else:
                        vol_stop_frac = min(Decimal("0.25"), max(Decimal("0.14"), raw_opt_stop))
                        if spec.trading_style == "SCALPING":
                            vol_stop_frac = min(Decimal("0.20"), vol_stop_frac)
                        # Realistic intraday target: ~1.5x option risk (capped by OI wall / expected move)
                        target_rr_mult = Decimal("1.52")
                    tgt_mult = Decimal("1.00") + (vol_stop_frac * target_rr_mult)
                    sl_px = max(
                        Decimal("0.05"),
                        (first_leg.entry_price * (Decimal("1") - vol_stop_frac)).quantize(Decimal("0.05")),
                    )
                    tgt_px = (first_leg.entry_price * tgt_mult).quantize(Decimal("0.05"))
                    if spec.strategy_code != "EXPIRY_GAMMA_BLAST" and spot_dec > Decimal("0"):
                        wall_room: Decimal | None = None
                        if (
                            direction == "BULLISH"
                            and quant_ctx.oi_resistance_strike
                            and quant_ctx.oi_resistance_strike > spot_dec
                        ):
                            wall_room = quant_ctx.oi_resistance_strike - spot_dec
                        elif (
                            direction == "BEARISH"
                            and quant_ctx.oi_support_strike
                            and quant_ctx.oi_support_strike < spot_dec
                        ):
                            wall_room = spot_dec - quant_ctx.oi_support_strike
                        cap_room = wall_room
                        if remaining_em_pts is not None and remaining_em_pts > Decimal("0"):
                            em_cap = remaining_em_pts * Decimal("1.15")
                            cap_room = min(cap_room, em_cap) if cap_room is not None else em_cap
                        if cap_room is not None and cap_room > Decimal("0"):
                            max_opt_gain = max(
                                first_leg.entry_price * Decimal("0.18"),
                                (cap_room * Decimal(str(max(0.30, delta_abs))) * Decimal("0.92")),
                            )
                            capped_tgt = (first_leg.entry_price + max_opt_gain).quantize(Decimal("0.05"))
                            if capped_tgt < tgt_px:
                                tgt_px = max(first_leg.entry_price + Decimal("0.10"), capped_tgt)
                    # H7: size and gate on premium-at-risk (full premium +
                    # round-trip charges); stop risk is reported alongside.
                    # RR stays the managed target/stop ratio; sizing and
                    # the EV hurdle use premium-at-risk (max_loss_lot).
                    stop_risk_lot = ((first_leg.entry_price - sl_px) * Decimal(first_leg.lot_size)) + total_charges
                    premium_at_risk_lot = (first_leg.entry_price * Decimal(first_leg.lot_size)) + total_charges
                    max_loss_lot = premium_at_risk_lot
                    max_profit_lot = ((tgt_px - first_leg.entry_price) * Decimal(first_leg.lot_size)) - total_charges
                    rr = (
                        (max_profit_lot / stop_risk_lot).quantize(Decimal("0.01"))
                        if stop_risk_lot > 0
                        else Decimal("0")
                    )
                elif spec.strategy_code == "LOW_IV_BB_SQUEEZE_STRADDLE" and net_entry > Decimal("0"):
                    sl_px = max(Decimal("0.05"), (net_entry * Decimal("0.68")).quantize(Decimal("0.05")))
                    tgt_px = (net_entry * Decimal("1.55")).quantize(Decimal("0.05"))
                    stop_risk_lot = ((net_entry - sl_px) * Decimal(first_leg.lot_size)) + total_charges
                    premium_at_risk_lot = (net_entry * Decimal(first_leg.lot_size)) + total_charges
                    max_loss_lot = premium_at_risk_lot
                    max_profit_lot = ((tgt_px - net_entry) * Decimal(first_leg.lot_size)) - total_charges
                    rr = (
                        (max_profit_lot / stop_risk_lot).quantize(Decimal("0.01"))
                        if stop_risk_lot > 0
                        else Decimal("1.50")
                    )
                elif spec.strategy_code == "BROKEN_WING_BUTTERFLY":
                    bwb_ref = max(Decimal("1.00"), abs(net_entry))
                    max_loss_lot = payoff.max_loss_inr or margin_total
                    max_profit_lot = payoff.max_profit_inr
                    sl_px = max(Decimal("0.05"), (bwb_ref * Decimal("0.55")).quantize(Decimal("0.05")))
                    tgt_px = (bwb_ref * Decimal("1.65")).quantize(Decimal("0.05"))
                    rr = payoff.reward_to_risk or Decimal("1.25")
                elif spec.category == "DEFINED_RISK_SELLING" and net_entry < Decimal("0"):
                    credit_px = abs(net_entry)
                    # Credit spreads profit as net debit to close drops toward 0; stop at 1.0x credit adverse move
                    sl_px = (credit_px * Decimal("2.00")).quantize(Decimal("0.05"))
                    tgt_px = max(Decimal("0.05"), (credit_px * Decimal("0.45")).quantize(Decimal("0.05")))
                    max_loss_lot = payoff.max_loss_inr or margin_total
                    max_profit_lot = payoff.max_profit_inr
                    rr = payoff.reward_to_risk or Decimal("0.40")
                elif spec.strategy_code == "EXPIRY_GAMMA_BLAST":
                    debit_px = abs(net_entry)
                    sl_px = max(Decimal("0.05"), (debit_px * Decimal("0.50")).quantize(Decimal("0.05")))
                    tgt_px = max(Decimal("0.05"), (debit_px * Decimal("2.10")).quantize(Decimal("0.05")))
                    max_loss_lot = payoff.max_loss_inr or margin_total
                    max_profit_lot = payoff.max_profit_inr
                    rr = payoff.reward_to_risk or Decimal("1.50")
                else:
                    debit_px = abs(net_entry)
                    sl_px = max(Decimal("0.05"), (debit_px * Decimal("0.55")).quantize(Decimal("0.05")))
                    tgt_px = max(Decimal("0.05"), (debit_px * Decimal("1.75")).quantize(Decimal("0.05")))
                    max_loss_lot = payoff.max_loss_inr or margin_total
                    max_profit_lot = payoff.max_profit_inr
                    rr = payoff.reward_to_risk or Decimal("1.10")

            if premium_at_risk_lot <= Decimal("0"):
                premium_at_risk_lot = max_loss_lot
            if stop_risk_lot <= Decimal("0"):
                stop_risk_lot = max_loss_lot

            # Evaluate concrete entry_rules, DTE, spread & quarantine constraints
            entry_failures: list[str] = []
            rules = spec.entry_rules or {}
            strat_dte = max(0, ((legs[0].expiry_date if legs else expiry_dt) - today_ist).days)
            if spec.min_dte_days > 0 and strat_dte < spec.min_dte_days:
                entry_failures.append(f"ENTRY_MIN_DTE_{spec.min_dte_days}")
            if rules.get("max_dte_days") is not None and strat_dte > int(rules["max_dte_days"]):
                entry_failures.append(f"ENTRY_MAX_DTE_{int(rules['max_dte_days'])}")

            spec_gamma_blast: dict[str, Any] | None = None
            if spec.strategy_code == "EXPIRY_GAMMA_BLAST":
                spec_gamma_blast = evaluate_gamma_blast(
                    chain=chain,
                    indicators=indicators,
                    market_regime=regime.regime,
                    direction=direction,
                    now_ist=eff_now_ist,
                    iv_percentile=quant_ctx.iv_percentile,
                    iv_history_status=quant_ctx.iv_history_status,
                    vrp_pct=vrp_val,
                    mtf_alignment_score=int(mtf.get("alignment_score") or 0),
                    mtf_bias=str(mtf.get("bias") or ""),
                    constituent_breadth_score=quant_ctx.constituent_breadth_score,
                    order_flow_ratio=of_ratio,
                    selected_strike=legs[0].strike_price if legs else None,
                )
                if rules.get("require_directional_breakout") and not spec_gamma_blast["has_breakout"]:
                    entry_failures.append("ENTRY_NO_DIRECTIONAL_BREAKOUT")
                if rules.get("min_accelerators") is not None and (
                    spec_gamma_blast["accelerators_count"] < int(rules["min_accelerators"])
                ):
                    entry_failures.append("ENTRY_GAMMA_BLAST_MIN_ACCELERATORS")
                if rules.get("require_gamma_blast_window") and not spec_gamma_blast["time_window_ok"]:
                    entry_failures.append("ENTRY_OUTSIDE_GAMMA_BLAST_WINDOW")
                if not spec_gamma_blast.get("next_wall_clear", True):
                    entry_failures.append("ENTRY_NEXT_WALL_BLOCKED")
                if spec_gamma_blast.get("vwap_stretch_ok") is False:
                    entry_failures.append("ENTRY_VWAP_STRETCHED")
                if spec_gamma_blast.get("mtf_aligned") is False:
                    entry_failures.append("ENTRY_MTF_DIVERGENT")
                if spec_gamma_blast.get("breadth_aligned") is False:
                    entry_failures.append("ENTRY_BREADTH_DIVERGENT")
                if spec_gamma_blast.get("convexity_ok") is False:
                    entry_failures.append("ENTRY_POOR_GAMMA_THETA_CONVEXITY")
                if spec_gamma_blast.get("rolling_oi_velocity_ok") is False:
                    entry_failures.append("ENTRY_STALE_OR_OPPOSING_ROLLING_OI")
            adx_f = float(indicators.adx_14) if indicators.adx_14 is not None else 18.0
            rsi_f = float(indicators.rsi_14) if indicators.rsi_14 is not None else 50.0
            vr_f = float(indicators.volume_ratio) if indicators.volume_ratio is not None else 1.0
            if rules.get("min_adx") is not None and adx_f < float(rules["min_adx"]):
                entry_failures.append("ENTRY_LOW_ADX")
            if rules.get("max_adx") is not None and adx_f > float(rules["max_adx"]):
                entry_failures.append("ENTRY_HIGH_ADX_FOR_RANGE")
            if direction == "BULLISH" and rules.get("rsi_max") is not None and rsi_f > float(rules["rsi_max"]):
                entry_failures.append("ENTRY_RSI_OVERBOUGHT_CHASE")
            if direction == "BEARISH" and rules.get("rsi_min") is not None and rsi_f < float(rules["rsi_min"]):
                entry_failures.append("ENTRY_RSI_OVERSOLD_CHASE")
            if rules.get("volume_ratio_min") is not None and vr_f < float(rules["volume_ratio_min"]):
                entry_failures.append("ENTRY_LOW_VOLUME_EXPANSION")
            if rules.get("orb_breakout") and str((indicators.orb or {}).get("status") or "") not in {
                "ORB_BULLISH",
                "ORB_BEARISH",
            }:
                entry_failures.append("ENTRY_NO_ORB_BREAKOUT")
            if (
                rules.get("negative_gex")
                and quant_ctx.total_net_gex is not None
                and quant_ctx.total_net_gex >= Decimal("0")
            ):
                entry_failures.append("ENTRY_REQUIRES_NEGATIVE_GEX")
            if rules.get("max_vwap_dist_pct") is not None and indicators.vwap and spot_dec > 0:
                vwap_dist = abs(float(spot_dec - indicators.vwap)) / float(spot_dec) * 100.0
                if vwap_dist > float(rules["max_vwap_dist_pct"]):
                    entry_failures.append("ENTRY_EXTENDED_FROM_VWAP")
            if rules.get("max_bb_width_pct") is not None and indicators.bb_width_pct is not None:
                if float(indicators.bb_width_pct) > float(rules["max_bb_width_pct"]):
                    entry_failures.append("ENTRY_BB_NOT_COMPRESSED")
            if spec.strategy_code == "CALENDAR_IV_TERM_SPREAD":
                ts_val = float(quant_ctx.iv_term_spread) if quant_ctx.iv_term_spread is not None else 0.0
                if ts_val < float(rules.get("min_iv_term_spread", 1.0)):
                    entry_failures.append("ENTRY_TERM_SPREAD_BELOW_MIN")
                cal_debit = legs[1].entry_price - legs[0].entry_price if len(legs) == 2 else None
                if cal_debit is not None and cal_debit < Decimal(str(rules.get("min_net_debit", 5.0))):
                    entry_failures.append("ENTRY_CALENDAR_DEBIT_INVALID")
            if spec.strategy_code == "SKEWED_IV_CREDIT_SPREAD":
                skew_abs = abs(float(quant_ctx.iv_skew_25d)) if quant_ctx.iv_skew_25d is not None else 0.0
                if skew_abs < float(rules.get("min_abs_skew_25d", 2.0)):
                    entry_failures.append("ENTRY_SKEW_INSUFFICIENT")
            if spec.strategy_code == "MEAN_REVERSION_VWAP_CONDOR":
                vp_pos = str((indicators.volume_profile or {}).get("price_position") or "")
                if quant_ctx.vwap_cross_count_12 < 2 and vp_pos != "INSIDE_VA":
                    entry_failures.append("ENTRY_REQUIRES_VWAP_CHOP_OR_INSIDE_VA")
            for leg in legs:
                if leg.bid_price and leg.ask_price and leg.entry_price > 0:
                    sp_pct = float((leg.ask_price - leg.bid_price) / leg.entry_price * Decimal("100"))
                    if sp_pct > float(spec.max_spread_pct):
                        entry_failures.append("ENTRY_WIDE_BID_ASK_SPREAD")
                        break

            pop_t_years: float | None = None
            if legs:
                pop_t_years = max(
                    1e-4,
                    time_to_expiry_years(
                        legs[0].expiry_date,
                        as_of_utc=eff_now_ist.astimezone(UTC).replace(second=0, microsecond=0),
                    ),
                )
            # Gating POP/EV requires implied vol (H3): realized HV is a path
            # input for the lattice, not a substitute IV surface. Missing
            # IV leaves POP unavailable and the gates veto honestly.
            pop_vol_pct = float(atm_iv) if atm_iv is not None else None
            net_greeks, pop_pct = self._compute_portfolio_greeks_and_pop(
                legs,
                spec.strategy_code,
                payoff_legs=payoff_legs,
                spot_price=spot_dec,
                vol_pct=pop_vol_pct,
                t_expiry_years=pop_t_years,
                estimated_charges_inr=total_charges,
            )

            # Round-trip bid-ask slippage: entry crossing + exit crossing. Short-vol
            # exits (stops/adjustments) execute into wider spreads, so the exit leg
            # is widened by the configured factor instead of assuming entry spreads.
            _slip_settings = get_settings()
            _is_short_vol_for_slip = is_short_vol_strategy(
                strategy_code=spec.strategy_code,
                category=spec.category,
                side=legs[0].side if len(legs) == 1 else None,
                is_defined_risk=spec.is_defined_risk,
            )
            _exit_widen = (
                _slip_settings.short_vol_exit_spread_widening_factor if _is_short_vol_for_slip else Decimal("1.00")
            )
            _entry_slip = sum(
                (
                    (leg.ask_price - leg.bid_price) * Decimal("0.50") * Decimal(leg.lot_size * max(1, leg.lots))
                    for leg in legs
                    if leg.ask_price is not None and leg.bid_price is not None and leg.ask_price > leg.bid_price
                ),
                Decimal("0.00"),
            )
            est_slippage_inr = (_entry_slip * (Decimal("1.00") + _exit_widen)).quantize(Decimal("0.01"))

            # Build option surface IV map & compute true payoff-breakeven POP + managed-exit distribution EV
            surface_stats: SurfacePopEvResult | None = None
            research_stats: SurfacePopEvResult | None = None
            trend_edge_k: float | None = None
            trend_conditional_drift: float | None = None
            tp_target_inr: Decimal | None = None
            # Gross managed TP/SL caps (before costs) — computed for every
            # options structure so the calibrated gate and cost coverage
            # share one gross win/loss definition (M11).
            sl_cap_inr = max_loss_lot
            if spec.asset_class == "OPTIONS" and legs:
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
                        Decimal("1.00"),
                        min(max_profit_lot, raw_tp) if max_profit_lot is not None else raw_tp,
                    )
                    sl_cap_inr = max(Decimal("1.00"), min(max_loss_lot, raw_sl))
                else:
                    tp_target_inr = max_profit_lot or (max_loss_lot * max(Decimal("0.50"), rr))
                    sl_cap_inr = max_loss_lot
            if (
                spec.asset_class == "OPTIONS"
                and payoff_legs
                and all(leg_spec.option_type in {"CE", "PE"} for leg_spec in payoff_legs)
            ):
                active_expiry_dt = legs[0].expiry_date if legs else expiry_dt
                active_chain_meta = (
                    swing_chain if (active_expiry_dt == swing_expiry_dt and swing_expiry_dt != expiry_dt) else chain
                )
                iv_surf: dict[Decimal, float] = {}
                svi_meta = active_chain_meta.get("svi_surface") or {}
                if (
                    isinstance(svi_meta, dict)
                    and svi_meta.get("fit_ok")
                    and isinstance(svi_meta.get("surface_iv_by_strike"), dict)
                ):
                    for k_str, v_iv in svi_meta["surface_iv_by_strike"].items():
                        try:
                            k_dec = Decimal(str(k_str))
                            if k_dec > Decimal("0") and v_iv is not None:
                                iv_surf[k_dec] = float(v_iv)
                        except (TypeError, ValueError):
                            continue
                for row_s in active_chain_meta.get("strikes") or []:
                    raw_ks = row_s.get("strike_price")
                    if raw_ks is None:
                        continue
                    try:
                        k_s = Decimal(str(raw_ks))
                    except (TypeError, ValueError):
                        k_s = Decimal("0")
                    if k_s <= Decimal("0") or k_s in iv_surf:
                        continue
                    ivs_here = []
                    for opt_k in ("CE", "PE"):
                        cell = row_s.get(opt_k)
                        if not isinstance(cell, dict):
                            continue
                        raw_iv = cell.get("implied_volatility")
                        if raw_iv is None:
                            raw_iv = cell.get("iv")
                        if raw_iv is not None:
                            try:
                                ivs_here.append(float(raw_iv))
                            except (TypeError, ValueError):
                                continue
                    if ivs_here and k_s > Decimal("0"):
                        iv_surf[k_s] = sum(ivs_here) / len(ivs_here)

                eff_now_utc = eff_now_ist.astimezone(UTC).replace(second=0, microsecond=0)
                # Single ACT/365 clock to the 15:30 expiry (M2), including
                # on expiry day — no trading-minute basis, no 15:45 close.
                t_exp_yrs = max(1e-4, time_to_expiry_years(active_expiry_dt, as_of_utc=eff_now_utc))

                hold_mins = int(spec.max_holding_minutes or 180)
                t_hold_est = min(t_exp_yrs, holding_years_act365(hold_mins))
                sigma_atm = max(0.05, float(atm_iv) / 100.0) if atm_iv is not None else None
                # Directional alignment is recorded as a non-gating signal only.
                # The gating EV below is computed under the risk-neutral drift so
                # the expectancy hurdle cannot pass trades on assumed trend
                # continuation (previously up to +0.45 sigma/sqrt(t) of drift).
                trend_edge_k = None
                trend_conditional_drift = None
                if direction in {"BULLISH", "BEARISH"}:
                    dir_sign = 1.0 if direction == "BULLISH" else -1.0
                    regime_aligned = (direction == "BULLISH" and regime.bias == "BULLISH") or (
                        direction == "BEARISH" and regime.bias == "BEARISH"
                    )
                    mtf_val = int(mtf.get("alignment_score") or 0)
                    mtf_aligned = (direction == "BULLISH" and mtf_val >= 30) or (
                        direction == "BEARISH" and mtf_val <= -30
                    )
                    of_aligned = (of_ratio is not None) and (
                        (direction == "BULLISH" and float(of_ratio) >= 1.15)
                        or (direction == "BEARISH" and float(of_ratio) <= 0.85)
                    )
                    gb_aligned = (
                        spec.strategy_code == "EXPIRY_GAMMA_BLAST"
                        and spec_gamma_blast is not None
                        and bool(spec_gamma_blast.get("active"))
                    )
                    k_edge = (
                        (0.14 if regime_aligned else (-0.10 if regime.bias in {"BULLISH", "BEARISH"} else 0.0))
                        + (0.12 if mtf_aligned else 0.0)
                        + (0.08 if of_aligned else 0.0)
                        + (0.22 if gb_aligned else 0.0)
                    )
                    k_edge = max(-0.35, min(0.45, k_edge))
                    trend_edge_k = k_edge
                    trend_conditional_drift = (
                        0.068 + dir_sign * k_edge * sigma_atm / math.sqrt(max(1e-5, t_hold_est))
                        if sigma_atm is not None
                        else None
                    )

                realized_hv_pct = float(ref_hv) if (ref_hv is not None and ref_hv > Decimal("0")) else None
                # H3 fail-closed: no IV surface and no ATM IV means no
                # surface EV (and no fabricated 15% vol). POP stays at the
                # breakeven estimate (None without IV) and gates veto on
                # EXPECTANCY_UNAVAILABLE.
                if iv_surf or atm_iv is not None:
                    surface_stats = compute_surface_implied_pop_and_ev(
                        legs=payoff_legs,
                        spot_price=spot_dec,
                        t_expiry_years=t_exp_yrs,
                        surface_iv_by_strike=iv_surf,
                        fallback_iv_pct=float(atm_iv) if atm_iv is not None else None,
                        estimated_charges_inr=total_charges,
                        estimated_slippage_inr=est_slippage_inr,
                        stop_loss_inr=sl_cap_inr,
                        target_profit_inr=tp_target_inr,
                        max_holding_minutes=hold_mins,
                        physical_drift_annual=None,
                        realized_vol_pct=realized_hv_pct,
                    )
                    pop_pct = surface_stats.surface_pop_pct
                    # Non-gating PAPER_RESEARCH conditional drift EV (never used by
                    # StrategyEngine status/veto gates or LIVE execution).
                    if trend_conditional_drift is not None:
                        try:
                            research_stats = compute_surface_implied_pop_and_ev(
                                legs=payoff_legs,
                                spot_price=spot_dec,
                                t_expiry_years=t_exp_yrs,
                                surface_iv_by_strike=iv_surf,
                                fallback_iv_pct=float(atm_iv) if atm_iv is not None else None,
                                estimated_charges_inr=total_charges,
                                estimated_slippage_inr=est_slippage_inr,
                                stop_loss_inr=sl_cap_inr,
                                target_profit_inr=tp_target_inr,
                                max_holding_minutes=hold_mins,
                                num_steps=12,
                                physical_drift_annual=trend_conditional_drift,
                                realized_vol_pct=realized_hv_pct,
                            )
                        except Exception:
                            research_stats = None
            be_dist_pts: Decimal | None = None
            if payoff_breakevens and spot_dec > Decimal("0") and spec.asset_class == "OPTIONS":
                be_dist_pts = min(abs(be - spot_dec) for be in payoff_breakevens).quantize(Decimal("0.01"))

            # Calibrated LightGBM Options Meta-Model prediction + POP blending
            settings_obj = get_settings()
            ml_pred = None
            if settings_obj.ml_meta_filter_enabled:
                try:
                    feat_vec, _ = extract_options_features_from_context(
                        spot_price=spot_dec,
                        direction=direction,
                        strategy_category=spec.category,
                        leg_count=len(legs),
                        reward_to_risk=rr,
                        mtf_alignment_score=mtf.get("alignment_score"),
                        adx_14=indicators.adx_14,
                        adx_rising=getattr(indicators, "adx_rising", None),
                        plus_di=getattr(indicators, "plus_di", None),
                        minus_di=getattr(indicators, "minus_di", None),
                        rsi_14=indicators.rsi_14,
                        macd_histogram=indicators.macd_histogram,
                        vwap=indicators.vwap,
                        vwap_cross_count_12=getattr(indicators, "vwap_cross_count_12", 0),
                        choppiness_index=getattr(indicators, "choppiness_index", None),
                        bb_width_pct=indicators.bb_width_pct,
                        atr_14=indicators.atr_14,
                        volume_ratio=indicators.volume_ratio,
                        order_flow_ratio=of_ratio,
                        total_net_gex=quant_ctx.total_net_gex,
                        gamma_flip_strike=quant_ctx.gamma_flip_strike,
                        pcr_oi=quant_ctx.pcr_oi,
                        iv_skew_25d=quant_ctx.iv_skew_25d,
                        vrp_pct=vrp_val,
                        iv_percentile=quant_ctx.iv_percentile,
                        oi_resistance_strike=quant_ctx.oi_resistance_strike,
                        oi_support_strike=quant_ctx.oi_support_strike,
                        dte_days=strat_dte,
                        vix_level=quant_ctx.vix_level,
                        vix_change_pct=quant_ctx.vix_change_pct,
                        breadth_score=quant_ctx.constituent_breadth_score,
                        breakeven_dist_pts=be_dist_pts,
                        remaining_em_pts=quant_ctx.remaining_expected_move_pts,
                    )
                    fallback_p = float(pop_pct) if pop_pct is not None else 52.0
                    ml_pred = get_options_meta_model().predict_one(feat_vec, fallback_prob_pct=fallback_p)
                    if ml_pred.shadow_mode or ml_pred.model_active:
                        ml_row = build_shadow_prediction_record(
                            artifact_name="options_meta_lgbm",
                            prediction=ml_pred,
                            underlying_name=u_name,
                            strategy_code=spec.strategy_code,
                            trading_symbol=legs[0].trading_symbol if legs else None,
                            direction=direction,
                            features_payload={"spot": str(spot_dec), "rr": str(rr)},
                        )
                        if ml_row is not None:
                            pending_ml.append(ml_row)
                    if ml_pred.model_active:
                        bsm_p = float(pop_pct) if pop_pct is not None else 50.0
                        pop_pct = Decimal(str(round(0.40 * bsm_p + 0.60 * ml_pred.win_prob_pct, 2)))
                except Exception:
                    ml_pred = None

            if surface_stats is not None:
                # Surface EV already nets round-trip charges + round-trip
                # slippage. scoring_ev re-adds slippage because the scorer
                # deducts estimated_slippage itself — net effect: slippage
                # counted exactly once, inside the lattice caps too.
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
                # Gross-of-slippage for the scorer (it deducts slippage);
                # ev_inr is the net figure. Slippage counted once.
                scoring_ev_inr = (
                    (pop_frac * est_win_inr) - ((Decimal("1") - pop_frac) * est_stop_inr)
                ).quantize(Decimal("0.01"))
                ev_inr = (scoring_ev_inr - est_slippage_inr).quantize(Decimal("0.01"))
            else:
                # No honest POP available: expectancy is unavailable, not 50%.
                # Gates veto on missing expectancy; measured journal/backtest
                # expectancy below may still supply a real estimate.
                scoring_ev_inr = None
                ev_inr = None

            # Automatic hedged-spread preference when IV is elevated, VIX >= 17, or opposing OI wall is < 0.75%
            hedge_rec = False
            hedge_reasons: list[str] = []
            if (
                quant_ctx.iv_history_status == "VALID"
                and quant_ctx.iv_percentile is not None
                and float(quant_ctx.iv_percentile) >= 60.0
            ):
                hedge_rec = True
                hedge_reasons.append(f"IVP={quant_ctx.iv_percentile}%>=60")
            if quant_ctx.vix_level is not None and float(quant_ctx.vix_level) >= 17.0:
                hedge_rec = True
                hedge_reasons.append(f"VIX={quant_ctx.vix_level}>=17")
            if spot_dec > Decimal("0") and direction in {"BULLISH", "BEARISH"}:
                if (
                    direction == "BULLISH"
                    and quant_ctx.oi_resistance_strike
                    and quant_ctx.oi_resistance_strike > spot_dec
                ):
                    w_pct = float((quant_ctx.oi_resistance_strike - spot_dec) / spot_dec * Decimal("100"))
                    if w_pct < 0.75:
                        hedge_rec = True
                        hedge_reasons.append(f"CALL_WALL_{w_pct:.2f}%<0.75%")
                elif direction == "BEARISH" and quant_ctx.oi_support_strike and quant_ctx.oi_support_strike < spot_dec:
                    w_pct = float((spot_dec - quant_ctx.oi_support_strike) / spot_dec * Decimal("100"))
                    if w_pct < 0.75:
                        hedge_rec = True
                        hedge_reasons.append(f"PUT_WALL_{w_pct:.2f}%<0.75%")

            # Check rolling ΔOI conflict at nearest opposing wall
            rolling_conflict = False
            wh_meta = chain.get("wall_headroom") or {}
            if (
                direction == "BULLISH"
                and wh_meta.get("call_wall_clear") is False
                and spec.category in {"BUYING", "SCALPING"}
                and len(legs) == 1
            ):
                rolling_conflict = True
            elif (
                direction == "BEARISH"
                and wh_meta.get("put_wall_clear") is False
                and spec.category in {"BUYING", "SCALPING"}
                and len(legs) == 1
            ):
                rolling_conflict = True

            hist_exp, hist_pf = await self._lookup_historical_performance(db, spec.strategy_code, u_name)
            pair_key = (spec.strategy_code.upper(), regime.regime.upper())
            is_quarantined = pair_key in quarantined_pairs
            quant_ctx.learning_calibration_pts = float(cal_map.get(spec.strategy_code, 0.0))
            quant_ctx.expected_value_inr = scoring_ev_inr
            quant_ctx.prob_of_profit_pct = pop_pct
            quant_ctx.risk_budget_inr = risk_budget_inr
            quant_ctx.breakeven_distance_pts = be_dist_pts
            quant_ctx.estimated_slippage_inr = est_slippage_inr
            # C3: the 15% expectancy hurdle applies to true payoff max loss
            # (incl. round-trip costs; premium-at-risk for long options).
            # Managed stop risk is recorded separately for reporting and
            # never dilutes the hurdle denominator.
            managed_risk_lot = max_loss_lot
            if len(legs) > 1 and sl_cap_inr > Decimal("0"):
                managed_risk_lot = min(max_loss_lot, (sl_cap_inr + total_charges).quantize(Decimal("0.01")))
            quant_ctx.max_loss_per_lot_inr = max_loss_lot
            quant_ctx.managed_risk_per_lot_inr = managed_risk_lot
            quant_ctx.stop_risk_per_lot_inr = stop_risk_lot
            quant_ctx.premium_at_risk_per_lot_inr = premium_at_risk_lot
            quant_ctx.min_expectancy_ratio, ev_calibration_mode = resolve_ev_hurdle_ratio(
                execution_mode=execution_mode,
                small_account=bool(small_account and small_capital),
                settings=settings_obj,
            )
            quant_ctx.trend_edge_k = trend_edge_k if surface_stats is not None else None
            quant_ctx.trend_conditional_drift_annual = trend_conditional_drift if surface_stats is not None else None

            is_sv = is_short_vol_strategy(
                strategy_code=spec.strategy_code,
                category=spec.category,
                side=legs[0].side if len(legs) == 1 else None,
                is_defined_risk=spec.is_defined_risk,
            )
            sleeve = classify_strategy_sleeve(
                strategy_code=spec.strategy_code,
                category=spec.category,
                trading_style=spec.trading_style,
                dte_days=strat_dte,
                is_short_vol=is_sv,
            )
            iv_gate = evaluate_iv_regime_gate(
                is_short_vol=is_sv,
                iv_percentile=quant_ctx.iv_percentile,
                iv_history_status=quant_ctx.iv_history_status,
                require_valid_ivp_for_short_vol=False,
                full_min=settings_obj.ivp_short_vol_full_min,
                half_min=settings_obj.ivp_short_vol_half_min,
            )
            is_event_struct = spec.strategy_code in {"LOW_IV_BB_SQUEEZE_STRADDLE"}
            sv_blackout, _sv_events = await evaluate_short_vol_event_blackout(
                db,
                as_of_utc=eff_now_ist.astimezone(UTC),
                underlying_name=u_name,
                is_short_vol=is_sv,
                is_explicit_event_structure=is_event_struct,
                blackout_days=settings_obj.short_vol_event_blackout_days,
            )
            phase4_blockers: list[str] = []
            if not iv_gate["allowed"]:
                phase4_blockers.append(str(iv_gate["regime_band"]))
            if sv_blackout:
                phase4_blockers.append("SHORT_VOL_EVENT_BLACKOUT_2D")
            if strat_dte == 0 and spec.asset_class == "OPTIONS" and eff_now_ist.time() > NSE_0DTE_ENTRY_CUTOFF:
                phase4_blockers.append("ZERO_DTE_AFTER_1330_CUTOFF")
            measured_stats = await compute_strategy_expectancy_stats(
                db,
                strategy_code=spec.strategy_code,
                default_slippage_inr=est_slippage_inr,
                user_id=(profile.user_id if profile is not None else user_id),
                candidate_max_loss_per_lot_inr=max_loss_lot,
            )
            if measured_stats.net_expectancy_inr is not None and measured_stats.sample_count >= 10:
                # Measured journal expectancy (hybrid already min()s the
                # qualified backtest) replaces model EV at n>=10.
                ev_inr = measured_stats.net_expectancy_inr
                scoring_ev_inr = (ev_inr + est_slippage_inr).quantize(Decimal("0.01"))
                quant_ctx.expected_value_inr = scoring_ev_inr
                ev_source = measured_stats.source
            elif measured_stats.backtest_expectancy_inr is not None and ev_inr is not None:
                # C4 haircut-only: a qualified backtest may only lower model
                # EV, never replace it (and never create EV from nothing).
                haircut_ev = min(ev_inr, measured_stats.backtest_expectancy_inr)
                if haircut_ev < ev_inr:
                    ev_inr = haircut_ev
                    scoring_ev_inr = (ev_inr + est_slippage_inr).quantize(Decimal("0.01"))
                    quant_ctx.expected_value_inr = scoring_ev_inr
                    ev_source = "MODEL_HAIRCUT_BY_BACKTEST"
                else:
                    ev_source = "MANAGED_EXIT_DISTRIBUTION"
            else:
                ev_source = "MANAGED_EXIT_DISTRIBUTION"
            # Regime-conditional expectancy: trusted (strategy x regime) cells
            # override pooled expectancy with a shrunk estimate.
            regime_stats = await compute_regime_conditional_expectancy(
                db,
                strategy_code=spec.strategy_code,
                market_regime=regime.regime,
                strategy_stats=measured_stats,
            )
            if regime_stats.trusted and regime_stats.shrunk_expectancy_inr is not None:
                ev_inr = regime_stats.shrunk_expectancy_inr
                scoring_ev_inr = (ev_inr + est_slippage_inr).quantize(Decimal("0.01"))
                quant_ctx.expected_value_inr = scoring_ev_inr
                ev_source = "REGIME_SHRUNK"

            # Cost-coverage gate: friction vs managed target profit.
            if surface_stats is not None and tp_target_inr is not None:
                target_profit_inr = tp_target_inr
            elif spec.category == "DEFINED_RISK_SELLING" and net_entry < Decimal("0") and legs:
                target_profit_inr = (abs(net_entry) * Decimal("0.50") * Decimal(legs[0].lot_size)).quantize(
                    Decimal("0.01")
                )
            elif max_profit_lot is not None:
                target_profit_inr = max_profit_lot
            else:
                target_profit_inr = (max_loss_lot * rr).quantize(Decimal("0.01"))
            # total_charges is already the round-trip figure (H1) — no x2.
            round_trip_charges_inr = total_charges
            _cost_passed, cost_ratio, _cost_detail = evaluate_cost_coverage_gate(
                round_trip_charges_inr=round_trip_charges_inr,
                slippage_estimate_inr=_entry_slip,
                target_profit_inr=target_profit_inr,
                round_trip_slippage_inr=est_slippage_inr,
            )
            quant_ctx.round_trip_cost_inr = (round_trip_charges_inr + est_slippage_inr).quantize(Decimal("0.01"))
            quant_ctx.target_profit_inr = target_profit_inr
            quant_ctx.cost_coverage_ratio = cost_ratio
            quant_ctx.cost_coverage_max_ratio = settings_obj.cost_coverage_max_ratio

            # Calibrated-probability gate. C1: features MUST come from the
            # same producer used at ledger record time
            # (shadow.service.extract_features) keyed by the calibration
            # FEATURE_NAMES — the previous hand-built dict shared zero keys
            # with the calibrator, so the gate served a constant probability.
            # Scoring runs provisionally first (calibration still
            # UNAVAILABLE) to supply quality/agreement inputs; the final
            # scoring below re-runs with the gate result applied.
            # Gross managed win/loss (M11): the gate subtracts round-trip
            # cost once and hurdles on true max loss.
            _cal_win = target_profit_inr
            _cal_loss = sl_cap_inr
            quant_ctx.entry_rule_failures = entry_failures
            quant_ctx.quarantined = is_quarantined
            quant_ctx.quarantine_reason = (
                f"QUARANTINED_{spec.strategy_code}_IN_{regime.regime}" if is_quarantined else None
            )
            quant_ctx.ml_win_prob_pct = ml_pred.win_prob_pct if ml_pred is not None else None
            quant_ctx.ml_quality_delta = ml_pred.quality_delta if ml_pred is not None else 0.0
            quant_ctx.ml_model_active = bool(ml_pred.model_active) if ml_pred is not None else False
            quant_ctx.ml_top_drivers = list(ml_pred.top_drivers) if ml_pred is not None else []
            quant_ctx.ml_min_win_prob_pct = float(settings_obj.ml_min_win_prob_pct)
            _prov_score = score_strategy_candidate(
                spec=spec,
                market_regime=regime.regime,
                legs=legs,
                reward_to_risk=rr,
                atm_iv_pct=atm_iv,
                hv_20_pct=hv_20,
                historical_expectancy_inr=hist_exp,
                historical_profit_factor=hist_pf,
                mtf_alignment_score=int(mtf.get("alignment_score") or 0),
                order_flow_ratio=of_ratio,
                direction=direction,
                quant_context=quant_ctx,
            )
            _prov_rank = (
                _prov_score.total_score
                - (
                    Decimal("5.00")
                    if (small_account and small_capital and len(legs) >= 4)
                    else Decimal("0.00")
                )
            ).quantize(Decimal("0.01"))
            from app.shadow.service import extract_features as _shadow_extract_features

            _cal_features = _shadow_extract_features(
                {
                    "quality_score": str(_prov_score.total_score),
                    "rank_score": str(_prov_rank),
                    "expected_value_inr": str(ev_inr) if ev_inr is not None else None,
                    "max_loss_per_lot_inr": str(max_loss_lot),
                    "prob_of_profit_pct": str(pop_pct) if pop_pct is not None else None,
                    "reward_to_risk": str(rr),
                    "score_breakdown": dict(_prov_score.breakdown),
                    "legs": [
                        {
                            "trading_symbol": leg.trading_symbol,
                            "option_type": leg.option_type,
                            "side": leg.side,
                            "strike_price": str(leg.strike_price),
                            "expiry_date": leg.expiry_date.isoformat() if leg.expiry_date else None,
                            "lot_size": leg.lot_size,
                            "lots": leg.lots,
                            "entry_price": str(leg.entry_price),
                        }
                        for leg in legs
                    ],
                }
            )
            cal_gate = evaluate_calibrated_expectancy_gate(
                features=_cal_features,
                win_inr=_cal_win,
                loss_inr=_cal_loss,
                round_trip_cost_inr=quant_ctx.round_trip_cost_inr,
                max_loss_inr=max_loss_lot,
                min_ratio=quant_ctx.min_expectancy_ratio,
            )
            quant_ctx.calibration_status = str(cal_gate["calibration_status"])
            quant_ctx.calibrated_probability = cal_gate["calibrated_probability"]
            quant_ctx.calibrated_ev_inr = cal_gate["calibrated_ev_inr"]

            # Small-account selectivity: credit floors, 25k routing, scalp/0DTE shadow requirement.
            if small_account:
                if spec.category == "DEFINED_RISK_SELLING" and net_entry < Decimal("0"):
                    credit_floor = (
                        settings_obj.small_account_min_credit_4leg_inr
                        if len(legs) >= 4
                        else settings_obj.small_account_min_credit_2leg_inr
                    )
                    if abs(net_entry) < credit_floor:
                        phase4_blockers.append("SMALL_ACCOUNT_CREDIT_FLOOR")
                if eff_capital < settings_obj.small_account_tier25k_threshold_inr:
                    routed = u_name == "BANKNIFTY" or spec.strategy_code in SMALL_ACCOUNT_25K_ALLOWED_CODES
                    if not routed:
                        phase4_blockers.append("SMALL_ACCOUNT_25K_STRUCTURE_NOT_ROUTED")
                if small_capital:
                    is_scalp = (
                        spec.strategy_code in SMALL_ACCOUNT_SCALP_CODES or (spec.category or "").upper() == "SCALPING"
                    )
                    is_0dte = spec.strategy_code == "EXPIRY_ZERO_DTE_DECAY" or strat_dte == 0
                    if is_scalp or is_0dte:
                        # Proof can come from executed journal trades OR from
                        # settled shadow-ledger counterfactuals. Blocked scalp
                        # candidates never execute, so the ledger is the only
                        # evidence they can earn; journal-only proof would be
                        # a dead gate.
                        journal_proven = (
                            measured_stats.sample_count >= 30
                            and measured_stats.net_expectancy_inr is not None
                            and measured_stats.net_expectancy_inr > Decimal("0")
                            and measured_stats.source in {"SHADOW_JOURNAL", "HYBRID"}
                        )
                        shadow_proven = journal_proven
                        if not shadow_proven:
                            ledger_stats = await compute_shadow_ledger_expectancy_stats(
                                db,
                                strategy_code=spec.strategy_code,
                                user_id=(profile.user_id if profile is not None else user_id),
                            )
                            shadow_proven = ledger_stats.shadow_proven
                        if not shadow_proven:
                            phase4_blockers.append(SCALP_SHADOW_GATE_CODE)

            quant_ctx.phase4_blockers = phase4_blockers
            quant_ctx.rolling_oi_conflict = rolling_conflict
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
                spec_gamma_blast is not None and "OI_WALL_SHORT_COVERING" in spec_gamma_blast["accelerators_met"]
            )
            quant_ctx.gamma_blast_confirmation_pts = (
                float(spec_gamma_blast.get("confirmation_edge_pts") or 0.0) if spec_gamma_blast is not None else 0.0
            )
            quant_ctx.entry_rule_failures = entry_failures
            quant_ctx.quarantined = is_quarantined
            quant_ctx.quarantine_reason = (
                f"QUARANTINED_{spec.strategy_code}_IN_{regime.regime}" if is_quarantined else None
            )
            quant_ctx.ml_win_prob_pct = ml_pred.win_prob_pct if ml_pred is not None else None
            quant_ctx.ml_quality_delta = ml_pred.quality_delta if ml_pred is not None else 0.0
            quant_ctx.ml_model_active = bool(ml_pred.model_active) if ml_pred is not None else False
            quant_ctx.ml_top_drivers = list(ml_pred.top_drivers) if ml_pred is not None else []
            quant_ctx.ml_min_win_prob_pct = float(settings_obj.ml_min_win_prob_pct)
            ml_meta_dict = (
                {
                    "win_prob_pct": ml_pred.win_prob_pct,
                    "raw_prob": ml_pred.raw_prob,
                    "model_active": ml_pred.model_active,
                    "shadow_mode": ml_pred.shadow_mode,
                    "shadow_win_prob_pct": ml_pred.shadow_win_prob_pct,
                    "promotion_blockers": list(ml_pred.promotion_blockers),
                    "model_version": ml_pred.model_version,
                    "oos_roc_auc": ml_pred.oos_roc_auc,
                    "quality_delta": ml_pred.quality_delta,
                    "top_drivers": list(ml_pred.top_drivers),
                }
                if ml_pred is not None
                else None
            )
            # Sizing before scoring (M10): CANDIDATE status must reflect
            # capital feasibility, so the scorer receives lots/exposure.
            p4_risk_pct = sleeve_capped_risk_pct(
                eff_risk_pct=eff_risk_pct,
                is_short_vol=is_sv,
                dte_days=strat_dte,
                asset_class=spec.asset_class,
                iv_allowed=bool(iv_gate["allowed"]),
                iv_size_multiplier=iv_gate["size_multiplier"],
            )
            sizing_eval = calculate_multi_leg_size(
                capital_inr=eff_capital,
                risk_pct=p4_risk_pct,
                max_loss_per_lot_inr=max_loss_lot,
                lot_size=legs[0].lot_size,
            )
            exposure_ok = margin_total <= max_exposure_inr and margin_total <= eff_capital
            capital_feasible = sizing_eval.lots >= 1 and exposure_ok
            sizing_reason = sizing_eval.reason
            if sizing_eval.lots >= 1 and not exposure_ok:
                sizing_reason = f"MARGIN_{margin_total}_EXCEEDS_EXPOSURE_{max_exposure_inr}"
            quant_ctx.sizing_lots = sizing_eval.lots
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
                mtf_alignment_score=int(mtf.get("alignment_score") or 0),
                order_flow_ratio=of_ratio,
                direction=direction,
                quant_context=quant_ctx,
            )
            rom_pct = (
                (max_profit_lot / margin_total * Decimal("100")).quantize(Decimal("0.01"))
                if (max_profit_lot is not None and margin_total > Decimal("0"))
                else None
            )

            ev_ratio_dec = (
                (ev_inr / max_loss_lot).quantize(Decimal("0.0001"))
                if (ev_inr is not None and max_loss_lot > Decimal("0"))
                else None
            )
            # Small-account ranking: below ₹1L, 4-leg structures carry double the
            # order count and friction of 2-leg spreads; rank them behind
            # comparable 2-leg candidates (penalty recorded, score unchanged).
            small_account_leg_penalty = (
                Decimal("5.00") if (small_account and small_capital and len(legs) >= 4) else Decimal("0.00")
            )
            rank_score = (score_res.total_score - small_account_leg_penalty).quantize(Decimal("0.01"))
            candidate_obj = GeneratedStrategyCandidate(
                strategy_code=spec.strategy_code,
                strategy_name=spec.name,
                strategy_version=spec.version,
                underlying_name=u_name,
                direction=direction,
                trading_style=spec.trading_style,
                legs=legs,
                proposed_entry_price=abs(net_entry).quantize(Decimal("0.05")),
                stop_loss_price=sl_px,
                target_price=tgt_px,
                max_loss_per_lot_inr=max_loss_lot.quantize(Decimal("0.01")),
                max_profit_per_lot_inr=max_profit_lot.quantize(Decimal("0.01")) if max_profit_lot else None,
                estimated_margin_per_lot_inr=margin_total,
                reward_to_risk=rr,
                breakevens=payoff_breakevens,
                quality_score=score_res.total_score,
                score_breakdown={
                    **score_res.breakdown,
                    "capital_feasible": capital_feasible,
                    "suggested_lots": sizing_eval.lots,
                    "sizing_reason": sizing_reason,
                    "sleeve": sleeve,
                    "is_short_vol": is_sv,
                    "iv_regime_band": iv_gate["regime_band"],
                    "iv_size_multiplier": str(iv_gate["size_multiplier"]),
                    "expectancy_source": ev_source,
                    "round_trip_charges_inr": str(total_charges),
                    "managed_risk_per_lot_inr": str(managed_risk_lot),
                    "stop_risk_per_lot_inr": str(stop_risk_lot),
                    "premium_at_risk_per_lot_inr": str(premium_at_risk_lot),
                    "backtest_qualification": measured_stats.backtest_qualification,
                    "backtest_oos_trades": measured_stats.backtest_oos_trades,
                    "profile_tier": "SMALL_ACCOUNT" if small_account else "STANDARD",
                    "small_account_leg_penalty": str(small_account_leg_penalty),
                    "rank_score": str(rank_score),
                    "regime_expectancy_source": regime_stats.source,
                    "regime_cell_sample_count": regime_stats.cell_sample_count,
                    "expectancy_to_max_loss_ratio": str(ev_ratio_dec) if ev_ratio_dec is not None else None,
                    "ev_hurdle_ratio": str(quant_ctx.min_expectancy_ratio),
                    "ev_calibration_mode": ev_calibration_mode,
                    "effective_risk_pct": str(p4_risk_pct),
                    **(
                        {
                            "paper_research_ev_inr": str(research_stats.managed_ev_inr),
                            "paper_research_pop_pct": str(research_stats.managed_pop_pct),
                            "paper_research_drift_annual": (
                                round(trend_conditional_drift, 6) if trend_conditional_drift is not None else None
                            ),
                        }
                        if research_stats is not None
                        else {}
                    ),
                    **({"gamma_blast": spec_gamma_blast} if spec_gamma_blast is not None else {}),
                },
                invalidation_rules=list(spec.invalidation_rules),
                status=score_res.status,
                net_greeks=net_greeks,
                prob_of_profit_pct=pop_pct,
                return_on_margin_pct=rom_pct,
                expected_value_inr=ev_inr,
                entry_rule_failures=entry_failures,
            )
            generated.append(candidate_obj)

            ver_row: StrategyVersion = versions_by_code[spec.strategy_code]
            db_cand = StrategyCandidate(
                strategy_version_id=ver_row.id,
                underlying_name=u_name,
                direction=direction,
                quality_score=score_res.total_score,
                status=score_res.status,
                legs_spec=[
                    {
                        "token": leg.token,
                        "trading_symbol": leg.trading_symbol,
                        "option_type": leg.option_type,
                        "side": leg.side,
                        "strike_price": str(leg.strike_price),
                        "expiry_date": leg.expiry_date.isoformat(),
                        "lot_size": leg.lot_size,
                        "lots": max(1, leg.lots),
                        "entry_price": str(leg.entry_price),
                    }
                    for leg in legs
                ],
                score_breakdown={
                    **score_res.breakdown,
                    "max_loss_per_lot_inr": str(candidate_obj.max_loss_per_lot_inr),
                    "estimated_margin_per_lot_inr": str(candidate_obj.estimated_margin_per_lot_inr),
                    "reward_to_risk": str(rr),
                    "capital_feasible": capital_feasible,
                    "suggested_lots": sizing_eval.lots,
                    "sizing_reason": sizing_reason,
                    "risk_budget_inr": str(sizing_eval.max_permitted_loss_inr),
                    "ev_hurdle_ratio": str(quant_ctx.min_expectancy_ratio),
                    "ev_calibration_mode": ev_calibration_mode,
                    "max_exposure_inr": str(max_exposure_inr),
                    **(
                        {
                            "paper_research_ev_inr": str(research_stats.managed_ev_inr),
                            "paper_research_pop_pct": str(research_stats.managed_pop_pct),
                            "paper_research_drift_annual": (
                                round(trend_conditional_drift, 6) if trend_conditional_drift is not None else None
                            ),
                        }
                        if research_stats is not None
                        else {}
                    ),
                    **({"gamma_blast": spec_gamma_blast} if spec_gamma_blast is not None else {}),
                },
            )
            eval_obj = StrategyEvaluation(
                candidate_id=None,
                validation_status=score_res.status,
                reward_to_risk=rr,
                expected_value=ev_inr,
                evaluation_notes=score_res.breakdown,
            )
            sig = TradeSignal(
                strategy_version_id=ver_row.id,
                candidate_id=None,
                underlying_name=u_name,
                direction=direction,
                status="NEW" if score_res.status == "CANDIDATE" else "WAIT",
                quality_score=score_res.total_score,
                data_timestamp=utc_now(),
                signal_payload={
                    "strategy_code": spec.strategy_code,
                    "trading_style": spec.trading_style,
                    "proposed_entry_price": str(candidate_obj.proposed_entry_price),
                    "stop_loss_price": str(candidate_obj.stop_loss_price),
                    "target_price": str(candidate_obj.target_price),
                    "max_loss_per_lot_inr": str(candidate_obj.max_loss_per_lot_inr),
                    "estimated_margin_per_lot_inr": str(candidate_obj.estimated_margin_per_lot_inr),
                    "reward_to_risk": str(rr),
                    "legs": db_cand.legs_spec,
                    "invalidation_rules": candidate_obj.invalidation_rules,
                    **({"gamma_blast": spec_gamma_blast} if spec_gamma_blast is not None else {}),
                },
            )
            record = {
                "candidate_id": "",
                "signal_id": "",
                "strategy_code": spec.strategy_code,
                "strategy_name": spec.name,
                "strategy_version": spec.version,
                "lifecycle_mode": ver_row.lifecycle_mode,
                "live_eligible": bool(ver_row.live_eligible),
                "asset_class": spec.asset_class,
                "trading_style": spec.trading_style,
                "holding_mode": "SWING" if spec.trading_style == "SWING" else "INTRADAY",
                "underlying_name": u_name,
                "direction": direction,
                "quality_score": str(score_res.total_score),
                "rank_score": str(rank_score),
                "status": score_res.status,
                "capital_feasible": capital_feasible,
                "suggested_lots": sizing_eval.lots,
                "sizing_note": sizing_reason,
                "proposed_entry_price": str(candidate_obj.proposed_entry_price),
                "stop_loss_price": str(candidate_obj.stop_loss_price),
                "target_price": str(candidate_obj.target_price),
                "max_loss_per_lot_inr": str(candidate_obj.max_loss_per_lot_inr),
                "max_profit_per_lot_inr": str(candidate_obj.max_profit_per_lot_inr)
                if candidate_obj.max_profit_per_lot_inr is not None
                else None,
                "estimated_margin_per_lot_inr": str(candidate_obj.estimated_margin_per_lot_inr),
                "reward_to_risk": str(rr),
                "breakevens": [str(b) for b in candidate_obj.breakevens],
                "net_greeks": candidate_obj.net_greeks,
                "prob_of_profit_pct": str(candidate_obj.prob_of_profit_pct)
                if candidate_obj.prob_of_profit_pct is not None
                else None,
                "return_on_margin_pct": str(candidate_obj.return_on_margin_pct)
                if candidate_obj.return_on_margin_pct is not None
                else None,
                "expected_value_inr": str(ev_inr) if ev_inr is not None else None,
                "ev_hurdle_ratio": str(quant_ctx.min_expectancy_ratio),
                "ev_calibration_mode": ev_calibration_mode,
                "execution_mode": "PAPER" if ev_calibration_mode == "PAPER_EV_POSITIVE" else "LIVE",
                "paper_research_ev_inr": (
                    str(research_stats.managed_ev_inr) if research_stats is not None else None
                ),
                "category": spec.category,
                "legs": db_cand.legs_spec,
                "score_breakdown": {
                    **score_res.breakdown,
                    **(
                        {
                            "pop_method": surface_stats.pop_method,
                            "ev_method": surface_stats.ev_method,
                            "managed_exit_distribution": {
                                "managed_pop_pct": str(surface_stats.managed_pop_pct),
                                "tp_hit_prob_pct": str(surface_stats.tp_hit_prob_pct),
                                "sl_hit_prob_pct": str(surface_stats.sl_hit_prob_pct),
                                "horizon_exit_prob_pct": str(surface_stats.horizon_exit_prob_pct),
                            },
                        }
                        if surface_stats is not None
                        else {}
                    ),
                    **(
                        {
                            "paper_research_ev_inr": str(research_stats.managed_ev_inr),
                            "paper_research_pop_pct": str(research_stats.managed_pop_pct),
                            "paper_research_drift_annual": (
                                round(trend_conditional_drift, 6) if trend_conditional_drift is not None else None
                            ),
                        }
                        if research_stats is not None
                        else {}
                    ),
                    **({"gamma_blast": spec_gamma_blast} if spec_gamma_blast is not None else {}),
                },
                "veto_reasons": score_res.breakdown.get("veto_reasons", []),
                "invalidation_rules": candidate_obj.invalidation_rules,
                "intel_tags": {
                    **intel_tags,
                    "max_pain_dist_pct": (
                        round(
                            abs(float(quant_ctx.spot_price) - float(quant_ctx.max_pain_strike))
                            / float(quant_ctx.spot_price)
                            * 100.0,
                            4,
                        )
                        if quant_ctx.spot_price and quant_ctx.max_pain_strike
                        else None
                    ),
                    "vix_provenance": quant_ctx.vix_provenance,
                    "breadth_provenance": quant_ctx.breadth_provenance,
                },
                **({"ml_prediction": ml_meta_dict} if ml_meta_dict is not None else {}),
            }
            pending_persist.append(
                {
                    "cand": db_cand,
                    "eval": eval_obj,
                    "sig": sig,
                    "record": record,
                }
            )

        # Persist all strategy candidates, evaluations, and signals in one short transaction
        # after external broker quote/margin requests have completed. On file-backed SQLite,
        # use a fresh AsyncSession when the caller session holds no uncommitted writes so a
        # stale WAL read snapshot from 10-20s of HTTP calls can never trigger immediate
        # SQLITE_BUSY on read-to-write upgrade.
        if pending_persist or pending_ml:
            db_bind = getattr(db, "bind", None)
            use_fresh_writer = (
                isinstance(db_bind, AsyncEngine)
                and ":memory:" not in str(getattr(db_bind, "url", ""))
                and getattr(db_bind.dialect, "name", None) == "sqlite"
                and not db.new
                and not db.dirty
                and not db.deleted
                and not db.info.get("_has_uncommitted_write")
            )

            async def _persist_batch(target_db: AsyncSession) -> None:
                if pending_ml:
                    target_db.add_all(pending_ml)
                if pending_persist:
                    target_db.add_all([item["cand"] for item in pending_persist])
                    await target_db.flush()
                    for item in pending_persist:
                        cand_id = item["cand"].id
                        item["eval"].candidate_id = cand_id
                        item["sig"].candidate_id = cand_id
                    target_db.add_all([item["eval"] for item in pending_persist])
                    target_db.add_all([item["sig"] for item in pending_persist])
                    await target_db.flush()
                    for item in pending_persist:
                        item["record"]["candidate_id"] = str(item["cand"].id)
                        item["record"]["signal_id"] = str(item["sig"].id)
                        persisted_records.append(item["record"])
                await target_db.commit()

            if use_fresh_writer:
                assert isinstance(db_bind, AsyncEngine)
                async with acquire_sqlite_write_lock(db_bind):
                    async with AsyncSession(bind=db_bind, expire_on_commit=False, autoflush=False) as wdb:
                        await _persist_batch(wdb)
            else:
                async with acquire_sqlite_write_lock(db):
                    await _persist_batch(db)
        persisted_records.sort(
            key=lambda x: (
                1 if x.get("capital_feasible") else 0,
                1 if x.get("status") == "CANDIDATE" else 0,
                1 if x.get("asset_class") != "FUTURES" else 0,
                float(x.get("rank_score") or x["quality_score"]),
            ),
            reverse=True,
        )
        return {
            "underlying_name": u_name,
            "spot_price": str(spot_dec),
            "expiry_date": expiry_dt.isoformat(),
            "market_regime": regime.regime,
            "bias": regime.bias,
            "decision": "CANDIDATES_FOUND" if any(c["status"] == "CANDIDATE" for c in persisted_records) else "WAIT",
            "gamma_blast": base_gamma_blast,
            "market_snapshot": {
                "spot_price": chain.get("spot_price") or str(spot_quote.get("ltp") or spot_dec),
                "regime": regime.regime,
                "bias": regime.bias,
                "mtf_alignment_score": int(mtf.get("alignment_score") or 0),
                "mtf_bias": mtf.get("bias"),
                "pcr_oi": chain.get("pcr_oi"),
                "atm_iv_pct": vol.get("atm_iv_pct"),
                "hv_20_pct": vol.get("hv_20_pct"),
                "oi_dominant_positioning": greeks_flow.get("dominant_positioning"),
                "order_flow_pressure": (spot_quote.get("order_flow") or {}).get("pressure"),
                "volume_profile": indicators.volume_profile,
                "signal_bars_mode": getattr(indicators, "signal_bars_mode", "CLOSED_BARS_ONLY"),
                "forming_bar_excluded": bool(getattr(indicators, "forming_bar_excluded", False)),
                "forming_bar": getattr(indicators, "forming_bar", None),
                "provenance": chain.get("provenance") or spot_quote.get("provenance"),
            },
            "candidates": persisted_records,
        }
