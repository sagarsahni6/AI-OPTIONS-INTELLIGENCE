"""Candidate pricing, gating, sizing, scoring and ranking (Track A).

Entry pricing crosses the spread (BUY at ask, SELL at bid). One friction
figure — round-trip charges (``calculate_round_trip_charges``,
hold-to-expiry) plus exit-side slippage (sum of half-spread x qty x 0.5) —
is shared by payoff, POP/EV, max loss and the cost-coverage gate. The EV
gate (``evaluate_net_expectancy_hurdle`` on managed EV) and the cost gate
(``evaluate_cost_coverage_gate``) are unbypassable: no constraint setting,
including a 5% POP target, can make a negative-expectancy structure
actionable. Sizing is FLOOR on true max loss per lot against the tighter
of the user's max-loss budget and the tier risk budget.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal

from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.backtesting.charges import LegChargeSpec, calculate_round_trip_charges
from app.generator.pop_engine import PopResult, evaluate_pop_ev, resolve_holding_minutes
from app.generator.structures import ChainView, StructureTemplate
from app.greeks.bsm import time_to_expiry_years
from app.option_chain.analyzer import score_contract_liquidity
from app.risk.profit_gates import evaluate_cost_coverage_gate, evaluate_net_expectancy_hurdle

_CENT = Decimal("0.01")


@dataclass(slots=True)
class GeneratorConstraints:
    pop_target_pct: Decimal
    profit_target_pct: Decimal | None = None
    max_loss_pct: Decimal | None = None
    capital_inr: Decimal = Decimal("50000")
    ev_ratio_required: Decimal = Decimal("0.15")
    cost_ratio_max: Decimal = Decimal("0.15")
    tier_risk_budget_inr: Decimal | None = None  # profile capital x risk%/100
    max_lots_cap: int = 20
    horizon: str = "AUTO"
    payoff_type: str = "ALL"
    risk_per_trade_pct: Decimal | None = None
    max_exposure_inr: Decimal | None = None


@dataclass(slots=True)
class CandidateEval:
    template: StructureTemplate
    leg_details: list[dict]  # strike/opt/side/ratio/entry_price(bid/ask)/symbol/lot_size/iv/liquidity
    net_debit_credit_inr: Decimal  # per lot, +debit
    max_loss_per_lot_inr: Decimal  # incl charges+slippage
    max_profit_per_lot_inr: Decimal | None
    breakevens: list[Decimal]
    reward_to_risk: Decimal | None
    charges_per_lot_inr: Decimal
    slippage_per_lot_inr: Decimal
    pop: PopResult
    ev_per_lot_inr: Decimal
    ev_ratio: Decimal
    cost_ratio: Decimal
    lots: int
    capital_feasible: bool
    max_loss_total_inr: Decimal
    max_profit_total_inr: Decimal | None
    profit_pct_of_capital: Decimal | None
    loss_pct_of_capital: Decimal
    margin_estimate_per_lot_inr: Decimal
    margin_is_estimated: bool = True
    constraint_results: dict[str, dict] | None = None  # name -> {required, actual, passed}
    veto_reasons: list[str] | None = None
    actionable: bool = False
    score: Decimal = Decimal("0.00")
    score_breakdown: dict[str, float] | None = None
    portfolio_impact: dict | None = None
    greeks: dict | None = None
    scenarios: list[dict] | None = None
    adjustment: dict | None = None
    rank: int | None = None
    pareto: bool = False
    min_capital_for_1_lot_inr: Decimal | None = None

    def __post_init__(self) -> None:
        if self.constraint_results is None:
            self.constraint_results = {}
        if self.veto_reasons is None:
            self.veto_reasons = []
        if self.score_breakdown is None:
            self.score_breakdown = {}


def price_template(
    template: StructureTemplate, view: ChainView
) -> tuple[list[OptionLegSpec], list[dict], Decimal, Decimal]:
    """Price a template at executable quotes; returns legs, details, charges, slippage (per lot).

    BUY at ask / SELL at bid. Charges are the per-leg round-trip figure
    (hold-to-expiry, exit marked at entry price). Slippage is the exit-side
    half-spread estimate sum(half-spread x qty x 0.5); the entry crossing
    is already paid inside the bid/ask premiums. Raises ValueError when a
    leg is missing or lacks a two-sided quote.
    """
    legs: list[OptionLegSpec] = []
    details: list[dict] = []
    charge_specs: list[LegChargeSpec] = []
    slippage = Decimal("0.00")
    for strike, opt_type, side, ratio in template.legs:
        chain_leg = view.legs.get((strike, opt_type))
        if chain_leg is None:
            raise ValueError(f"LEG_NOT_IN_CHAIN:{strike}{opt_type}")
        bid = chain_leg.bid
        ask = chain_leg.ask
        if bid is None or ask is None or bid <= Decimal("0") or ask < bid:
            raise ValueError(f"LEG_NOT_TWO_SIDED:{strike}{opt_type}")
        entry_price: Decimal = ask if side.upper() == "BUY" else bid
        quantity = int(ratio) * int(chain_leg.lot_size)
        legs.append(
            OptionLegSpec(
                option_type=opt_type,
                side=side.upper(),
                strike=strike,
                premium=entry_price,
                quantity=quantity,
            )
        )
        liq = chain_leg.liquidity_score
        if liq is None:
            liq, _ = score_contract_liquidity(
                bid_price=bid,
                ask_price=ask,
                volume=chain_leg.volume,
                open_interest=chain_leg.open_interest,
            )
        details.append(
            {
                "strike": str(strike),
                "option_type": opt_type,
                "side": side.upper(),
                "ratio": int(ratio),
                "entry_price": str(entry_price),
                "bid": str(bid),
                "ask": str(ask),
                "trading_symbol": chain_leg.trading_symbol,
                "token": chain_leg.token,
                "lot_size": int(chain_leg.lot_size),
                "iv_pct": str(chain_leg.iv_pct) if chain_leg.iv_pct is not None else None,
                "liquidity_score": str(liq),
            }
        )
        charge_specs.append(
            LegChargeSpec(
                side=side.upper(),
                entry_price=entry_price,
                quantity=quantity,
                exit_price=entry_price,
                option_type=opt_type,
                strike_price=strike,
                spot_price=view.spot,
                hold_to_expiry=True,
            )
        )
        half_spread = (ask - bid) / Decimal("2")
        slippage += half_spread * Decimal(quantity) * Decimal("0.5")
    charges = calculate_round_trip_charges(charge_specs, asset_class="OPTIONS").total_charges_inr
    return legs, details, charges.quantize(_CENT), slippage.quantize(_CENT)


def _undefined_risk_loss_proxy(legs: list[OptionLegSpec], view: ChainView, total_costs: Decimal) -> Decimal:
    """Worst payoff loss over a wide spot sample (display proxy; never sized)."""
    spot_f = float(view.spot)
    strikes = sorted({float(leg.strike) for leg in legs})
    samples = [0.0, spot_f * 0.5, spot_f * 1.5, spot_f * 2.0, spot_f * 3.0, *strikes]
    samples += [k - 1000.0 for k in strikes[:1]] + [k + 1000.0 for k in strikes[-1:]]
    net_paid = sum(
        float(leg.premium) * leg.quantity if leg.side.upper() == "BUY" else -float(leg.premium) * leg.quantity
        for leg in legs
    )
    worst = 0.0
    for s_val in samples:
        pnl = -net_paid - float(total_costs)
        for leg in legs:
            if leg.option_type.upper() == "CE":
                intrinsic = max(0.0, s_val - float(leg.strike))
            else:
                intrinsic = max(0.0, float(leg.strike) - s_val)
            pnl += (intrinsic if leg.side.upper() == "BUY" else -intrinsic) * leg.quantity
        worst = min(worst, pnl)
    return Decimal(str(round(max(0.0, -worst), 2))).quantize(_CENT)


def _margin_estimate(legs: list[OptionLegSpec], max_loss_per_lot: Decimal) -> Decimal:
    """Fast defined-risk margin estimate (mirrors the live fast-margin convention)."""
    buy_outlay = sum(
        (leg.premium * Decimal(leg.quantity) for leg in legs if leg.side.upper() == "BUY"), Decimal("0.00")
    )
    if all(leg.side.upper() == "BUY" for leg in legs):
        return buy_outlay.quantize(_CENT)
    return max(Decimal("5000.00"), buy_outlay, max_loss_per_lot).quantize(_CENT)


def evaluate_candidate(
    template: StructureTemplate,
    view: ChainView,
    constraints: GeneratorConstraints,
    *,
    realized_vol_pct: float | None,
    regime_probs: dict[str, float] | None,
    max_holding_minutes: int,
) -> CandidateEval:
    """Price, gate, size and score one template. Greyed candidates are returned, never dropped.

    Managed-exit caps: TP = 50% of max profit (credit) / 60% (debit), or
    the per-lot profit-target INR when smaller; SL = 50% of max loss.
    Sizing budget = min(user max-loss budget, tier budget) over whichever
    are set, capped at capital; lots = floor(budget / max_loss_per_lot).
    Totals/%-of-capital use max(lots, 1) so an infeasible candidate still
    shows the 1-lot figures that make it infeasible. CAPITAL_INFEASIBLE is
    carried by ``capital_feasible``/``lots`` (not ``veto_reasons``) per the
    service shadow-mapping contract.
    """
    legs, leg_details, charges, slippage = price_template(template, view)
    total_costs = charges + slippage
    payoff = analyze_strategy_payoff(legs, estimated_charges_inr=total_costs)
    defined_risk = bool(payoff.is_defined_risk and payoff.max_loss_inr is not None)
    if defined_risk:
        max_loss_per_lot = payoff.max_loss_inr if payoff.max_loss_inr is not None else Decimal("0.00")
    else:
        max_loss_per_lot = _undefined_risk_loss_proxy(legs, view, total_costs)
    max_profit_per_lot = payoff.max_profit_inr
    net_debit_credit = payoff.net_debit_or_credit_inr
    is_credit = net_debit_credit < Decimal("0")

    capital = constraints.capital_inr if constraints.capital_inr > Decimal("0") else Decimal("50000")
    budgets: list[Decimal] = []
    if constraints.max_loss_pct is not None:
        budgets.append((capital * constraints.max_loss_pct / Decimal("100")).quantize(_CENT))
    if constraints.tier_risk_budget_inr is not None:
        budgets.append(constraints.tier_risk_budget_inr)
    budget = min([*budgets, capital]) if budgets else capital
    est_margin_per_lot = _margin_estimate(legs, max_loss_per_lot)
    if defined_risk and max_loss_per_lot > Decimal("0"):
        lots = int(budget // max_loss_per_lot)
        if constraints.max_exposure_inr is not None and est_margin_per_lot > Decimal("0"):
            lots = min(lots, int(constraints.max_exposure_inr // est_margin_per_lot))
        lots = max(0, min(lots, int(constraints.max_lots_cap)))
    else:
        lots = 0
    capital_feasible = lots >= 1
    eff_lots = max(lots, 1)

    # Managed TP/SL caps (documented convention above).
    if max_profit_per_lot is not None and max_profit_per_lot > Decimal("0"):
        tp_cap = (max_profit_per_lot * (Decimal("0.50") if is_credit else Decimal("0.60"))).quantize(_CENT)
    else:
        tp_cap = (max_loss_per_lot * Decimal("1.50")).quantize(_CENT)
    if constraints.profit_target_pct is not None:
        per_lot_target = (capital * constraints.profit_target_pct / Decimal("100") / Decimal(eff_lots)).quantize(_CENT)
        if per_lot_target > Decimal("0"):
            tp_cap = min(tp_cap, per_lot_target)
    sl_cap = (max_loss_per_lot * Decimal("0.50")).quantize(_CENT)
    if tp_cap <= Decimal("0"):
        tp_cap = Decimal("1.00")
    if sl_cap <= Decimal("0"):
        sl_cap = Decimal("1.00")

    t_expiry = time_to_expiry_years(view.expiry_date, as_of_utc=view.snapshot_ts_utc)
    horizon_used, effective_holding_minutes = resolve_holding_minutes(
        constraints.horizon,
        expiry_date=view.expiry_date,
        as_of_utc=view.snapshot_ts_utc,
        strategy_default_minutes=max_holding_minutes,
    )
    pop = evaluate_pop_ev(
        legs=legs,
        view=view,
        charges_inr=charges,
        slippage_inr=slippage,
        t_expiry_years=t_expiry,
        tp_cap_inr=tp_cap,
        sl_cap_inr=sl_cap,
        max_holding_minutes=effective_holding_minutes,
        realized_vol_pct=realized_vol_pct,
        regime_probs=regime_probs,
        horizon_used=horizon_used,
    )

    # Minimum capital required to size 1 lot under the active max_loss_pct / tier risk%.
    effective_pcts: list[Decimal] = []
    if constraints.max_loss_pct is not None and constraints.max_loss_pct > Decimal("0"):
        effective_pcts.append(constraints.max_loss_pct)
    if constraints.risk_per_trade_pct is not None and constraints.risk_per_trade_pct > Decimal("0"):
        effective_pcts.append(constraints.risk_per_trade_pct)
    if defined_risk and max_loss_per_lot > Decimal("0"):
        tight_pct = min(effective_pcts) if effective_pcts else Decimal("100")
        computed_cap = (max_loss_per_lot * Decimal("100") / tight_pct).quantize(_CENT)
        min_cap_1_lot: Decimal | None = max(computed_cap, max_loss_per_lot.quantize(_CENT))
    else:
        min_cap_1_lot = None

    ev_per_lot = pop.managed_ev_inr
    ev_passed, _hurdle, ev_ratio_opt, _ev_detail = evaluate_net_expectancy_hurdle(
        expected_value_inr=ev_per_lot,
        max_loss_inr=max_loss_per_lot,
        min_ratio=constraints.ev_ratio_required,
    )
    ev_ratio = ev_ratio_opt if ev_ratio_opt is not None else Decimal("0.0000")
    cost_passed, cost_ratio_opt, _cost_detail = evaluate_cost_coverage_gate(
        round_trip_charges_inr=charges,
        slippage_estimate_inr=slippage,
        target_profit_inr=tp_cap,
        max_cost_ratio=constraints.cost_ratio_max,
        round_trip_slippage_inr=slippage,
    )
    cost_ratio = cost_ratio_opt if cost_ratio_opt is not None else Decimal("0.0000")

    max_loss_total = (max_loss_per_lot * Decimal(eff_lots)).quantize(_CENT)
    max_profit_total = (
        (max_profit_per_lot * Decimal(eff_lots)).quantize(_CENT) if max_profit_per_lot is not None else None
    )
    loss_pct = (max_loss_total / capital * Decimal("100")).quantize(_CENT)
    profit_pct = (
        (max_profit_total / capital * Decimal("100")).quantize(_CENT) if max_profit_total is not None else None
    )

    constraint_results: dict[str, dict] = {
        "pop": {
            "required": float(constraints.pop_target_pct),
            "actual": float(pop.pop_rank_pct),
            "passed": bool(pop.pop_rank_pct >= constraints.pop_target_pct),
        },
        "ev": {
            "required": float(constraints.ev_ratio_required),
            "actual": float(ev_ratio),
            "passed": bool(ev_passed),
        },
        "cost": {
            "required": float(constraints.cost_ratio_max),
            "actual": float(cost_ratio),
            "passed": bool(cost_passed),
        },
        "capital": {"required": 1, "actual": lots, "passed": bool(capital_feasible)},
    }
    if constraints.profit_target_pct is not None:
        constraint_results["profit"] = {
            "required": float(constraints.profit_target_pct),
            "actual": float(profit_pct) if profit_pct is not None else None,
            "passed": bool(profit_pct is not None and profit_pct >= constraints.profit_target_pct),
        }
    if constraints.max_loss_pct is not None:
        constraint_results["max_loss"] = {
            "required": float(constraints.max_loss_pct),
            "actual": float(loss_pct),
            "passed": bool(loss_pct <= constraints.max_loss_pct),
        }

    veto_reasons: list[str] = []
    if not defined_risk:
        veto_reasons.append("UNDEFINED_RISK")
    if not ev_passed:
        veto_reasons.append("EV_GATE_FAILED")
    if not cost_passed:
        veto_reasons.append("COST_COVERAGE_FAILED")
    if not constraint_results["pop"]["passed"]:
        veto_reasons.append("POP_TARGET_NOT_MET")
    if "profit" in constraint_results and not constraint_results["profit"]["passed"]:
        veto_reasons.append("PROFIT_TARGET_NOT_MET")
    if "max_loss" in constraint_results and not constraint_results["max_loss"]["passed"]:
        veto_reasons.append("MAX_LOSS_EXCEEDED")

    actionable = bool(
        defined_risk
        and ev_passed
        and cost_passed
        and capital_feasible
        and all(bool(res["passed"]) for res in constraint_results.values())
    )

    # Score 0-100: POP rank 35, EV ratio 30 (cap 0.5), stability 15
    # (inverse, 12pp saturates), liquidity 10, reward/risk 10 (cap 3).
    pop_pts = 35.0 * max(0.0, min(100.0, float(pop.pop_rank_pct))) / 100.0
    ev_pts = 30.0 * max(0.0, min(0.5, float(ev_ratio))) / 0.5
    stability_pts = 15.0 * max(0.0, 1.0 - float(pop.stability_pp) / 12.0)
    liq_values = [float(d["liquidity_score"]) for d in leg_details]
    avg_liq = sum(liq_values) / len(liq_values) if liq_values else 0.0
    liquidity_pts = 10.0 * max(0.0, min(100.0, avg_liq)) / 100.0
    rr_val = float(payoff.reward_to_risk) if payoff.reward_to_risk is not None else 0.0
    rr_pts = 10.0 * max(0.0, min(3.0, rr_val)) / 3.0
    score = Decimal(str(round(pop_pts + ev_pts + stability_pts + liquidity_pts + rr_pts, 2))).quantize(_CENT)
    # Shadow-compatible breakdown keys (scoring.py convention); components
    # sum to the score: volatility_fit carries POP, quant_edge carries EV,
    # regime_compatibility carries stability, history is 0 at generation.
    score_breakdown = {
        "regime_compatibility_pts": round(stability_pts, 2),
        "liquidity_spread_pts": round(liquidity_pts, 2),
        "reward_to_risk_pts": round(rr_pts, 2),
        "volatility_fit_pts": round(pop_pts, 2),
        "historical_expectancy_pts": 0.0,
        "quant_edge_pts": round(ev_pts, 2),
        "pop_rank_pts": round(pop_pts, 2),
        "ev_ratio_pts": round(ev_pts, 2),
        "stability_pts": round(stability_pts, 2),
    }

    return CandidateEval(
        template=template,
        leg_details=leg_details,
        net_debit_credit_inr=net_debit_credit,
        max_loss_per_lot_inr=max_loss_per_lot,
        max_profit_per_lot_inr=max_profit_per_lot,
        breakevens=list(payoff.breakevens),
        reward_to_risk=payoff.reward_to_risk,
        charges_per_lot_inr=charges,
        slippage_per_lot_inr=slippage,
        pop=pop,
        ev_per_lot_inr=ev_per_lot,
        ev_ratio=ev_ratio,
        cost_ratio=cost_ratio,
        lots=lots,
        capital_feasible=capital_feasible,
        max_loss_total_inr=max_loss_total,
        max_profit_total_inr=max_profit_total,
        profit_pct_of_capital=profit_pct,
        loss_pct_of_capital=loss_pct,
        margin_estimate_per_lot_inr=est_margin_per_lot,
        margin_is_estimated=True,
        constraint_results=constraint_results,
        veto_reasons=veto_reasons,
        actionable=actionable,
        score=score,
        score_breakdown=score_breakdown,
        min_capital_for_1_lot_inr=min_cap_1_lot,
    )


def _violations(ev: CandidateEval, constraints: GeneratorConstraints) -> dict[str, float]:
    """Weighted constraint shortfalls prioritizing POP proximity over sizing gaps.

    Prevents absurd nearest-candidate picks (e.g. a 5% POP debit spread
    beating a 55% POP credit spread on a 49% POP target purely because
    lots==0 produced smaller nominal profit/loss excess).
    """
    pop_short = max(0.0, float(constraints.pop_target_pct) - float(ev.pop.pop_rank_pct)) / 10.0
    ev_short = max(0.0, float(constraints.ev_ratio_required) - float(ev.ev_ratio)) / 0.05
    capital_gap = 0.0
    if not ev.capital_feasible:
        cap = float(constraints.capital_inr) if constraints.capital_inr > 0 else 50000.0
        needed = float(ev.min_capital_for_1_lot_inr or ev.max_loss_per_lot_inr)
        capital_gap = max(0.0, min(3.0, (needed - cap) / max(cap, 1.0)))
    profit_short = 0.0
    if constraints.profit_target_pct is not None:
        actual = float(ev.profit_pct_of_capital) if ev.profit_pct_of_capital is not None else 0.0
        profit_short = max(0.0, float(constraints.profit_target_pct) - actual) / 2.0
    loss_excess = 0.0
    if constraints.max_loss_pct is not None:
        loss_excess = max(0.0, float(ev.loss_pct_of_capital) - float(constraints.max_loss_pct)) / 2.0
    return {
        "POP": pop_short * 2.0,
        "EV": ev_short * 1.0,
        "CAPITAL": capital_gap * 0.5,
        "PROFIT": profit_short * 0.5,
        "MAX_LOSS": loss_excess * 0.5,
    }


def _binding_suggestions(
    evals: list[CandidateEval], best_ev: CandidateEval, constraints: GeneratorConstraints, binding: str
) -> list[dict]:
    """Concrete, actionable one-click constraint adjustments derived from the evaluated pool."""
    suggestions: list[dict] = []
    if evals:
        best_pop = max(float(e.pop.pop_rank_pct) for e in evals)
        if binding == "POP" or best_pop < float(constraints.pop_target_pct):
            suggested_pop = max(5, int(math.floor(best_pop)))
            if suggested_pop < int(float(constraints.pop_target_pct)):
                suggestions.append(
                    {
                        "code": "LOWER_POP_TARGET",
                        "label": f"Lower POP target to {suggested_pop}%",
                        "patch": {"pop_target_pct": suggested_pop},
                    }
                )
        feasible_caps = [
            e.min_capital_for_1_lot_inr for e in evals if e.min_capital_for_1_lot_inr is not None
        ]
        if feasible_caps and not any(e.capital_feasible for e in evals):
            min_needed = min(feasible_caps)
            rounded_cap = int(math.ceil(float(min_needed) / 5000.0) * 5000)
            suggestions.append(
                {
                    "code": "RAISE_CAPITAL",
                    "label": f"Set capital to ₹{rounded_cap:,} (1-lot min)",
                    "patch": {"capital_inr": rounded_cap},
                }
            )
        if (
            constraints.max_loss_pct is not None
            and float(best_ev.loss_pct_of_capital) > float(constraints.max_loss_pct)
        ):
            suggested_loss = round(min(100.0, float(best_ev.loss_pct_of_capital) + 0.5), 1)
            suggestions.append(
                {
                    "code": "RAISE_MAX_LOSS",
                    "label": f"Raise max loss % to {suggested_loss}%",
                    "patch": {"max_loss_pct": suggested_loss},
                }
            )
        if constraints.profit_target_pct is not None and best_ev.profit_pct_of_capital is not None:
            if float(best_ev.profit_pct_of_capital) < float(constraints.profit_target_pct):
                suggested_profit = max(0.5, round(float(best_ev.profit_pct_of_capital), 1))
                suggestions.append(
                    {
                        "code": "LOWER_PROFIT_TARGET",
                        "label": f"Lower profit target % to {suggested_profit}%",
                        "patch": {"profit_target_pct": suggested_profit},
                    }
                )
    if constraints.horizon == "INTRADAY":
        suggestions.append(
            {
                "code": "USE_TO_EXPIRY_HORIZON",
                "label": "Switch horizon to To-Expiry",
                "patch": {"horizon": "TO_EXPIRY"},
            }
        )
    suggestions.append(
        {
            "code": "COMPARE_ALL_EXPIRIES",
            "label": "Compare all active expiries",
            "patch": {"expiry_mode": "MULTI"},
        }
    )
    return suggestions[:4]


def _binding_explanation(ev: CandidateEval, constraints: GeneratorConstraints, binding: str) -> str:
    label = ev.template.label
    if binding == "POP":
        detail = (
            f"its probability of profit is {float(ev.pop.pop_rank_pct):.1f}%, "
            f"below your {float(constraints.pop_target_pct):.0f}% target"
        )
    elif binding == "CAPITAL":
        needed = float(ev.min_capital_for_1_lot_inr or ev.max_loss_per_lot_inr)
        detail = (
            f"1 lot needs ₹{needed:,.0f} capital under your risk limits "
            f"(current capital ₹{float(constraints.capital_inr):,.0f})"
        )
    elif binding == "PROFIT":
        actual = float(ev.profit_pct_of_capital) if ev.profit_pct_of_capital is not None else 0.0
        detail = (
            f"its maximum profit is {actual:.2f}% of capital, "
            f"below your {float(constraints.profit_target_pct or 0):.1f}% target"
        )
    elif binding == "MAX_LOSS":
        detail = (
            f"its maximum loss is {float(ev.loss_pct_of_capital):.2f}% of capital, "
            f"above your {float(constraints.max_loss_pct or 0):.1f}% limit"
        )
    else:
        detail = (
            f"its expected value after costs is {float(ev.ev_ratio) * 100:.1f}% of maximum loss, "
            f"below the {float(constraints.ev_ratio_required) * 100:.0f}% expectancy hurdle — "
            "at current premiums the trade does not pay enough for its risk"
        )
    return f"No structure met every target. The closest is {label}: {detail}."


def rank_and_pareto(evals: list[CandidateEval], constraints: GeneratorConstraints) -> dict:
    """Rank actionable candidates, compute the POP/EV Pareto frontier, diagnose infeasibility.

    Pareto dominance is over (pop_rank, ev_ratio) among defined-risk
    evaluations (preferring lots >= 1, falling back to all defined-risk when
    capital blocks every template so the scatter remains informative). When
    nothing is actionable, ``nearest`` minimizes POP-weighted constraint
    violation across defined-risk candidates so a 5% POP spread is never
    returned as nearest to a 49% target.
    """
    actionable = [e for e in evals if e.actionable]
    actionable.sort(
        key=lambda e: (-float(e.score), -float(e.pop.pop_rank_pct), -float(e.ev_ratio), e.template.label)
    )
    for i, ev in enumerate(actionable, start=1):
        ev.rank = i

    defined_pool = [(idx, e) for idx, e in enumerate(evals) if "UNDEFINED_RISK" not in (e.veto_reasons or [])]
    pareto_pool = [(idx, e) for idx, e in defined_pool if e.lots >= 1]
    if not pareto_pool:
        pareto_pool = defined_pool
    pareto_points: list[dict] = []
    for idx, ev in pareto_pool:
        dominated = any(
            other is not ev
            and float(other.pop.pop_rank_pct) >= float(ev.pop.pop_rank_pct)
            and float(other.ev_ratio) >= float(ev.ev_ratio)
            and (
                float(other.pop.pop_rank_pct) > float(ev.pop.pop_rank_pct)
                or float(other.ev_ratio) > float(ev.ev_ratio)
            )
            for _, other in pareto_pool
        )
        ev.pareto = not dominated
        if not dominated:
            pareto_points.append(
                {
                    "candidate_index": idx,
                    "pop_rank_pct": float(ev.pop.pop_rank_pct),
                    "ev_ratio": float(ev.ev_ratio),
                    "actionable": bool(ev.actionable),
                }
            )
    pareto_points.sort(key=lambda p: (p["pop_rank_pct"], p["ev_ratio"]))

    feasible = len(actionable) > 0
    nearest: dict | None = None
    binding: str | None = None
    suggestions: list[dict] = []
    if feasible:
        explanation = (
            f"Found {len(actionable)} structure{'s' if len(actionable) != 1 else ''} meeting every target, "
            "ranked by overall score."
        )
    elif not evals:
        explanation = "No structures could be evaluated on this chain (no liquid defined-risk combinations)."
    else:
        # Consider ALL defined-risk candidates (preferring POP-closest when POP target is set).
        pool = defined_pool if defined_pool else list(enumerate(evals))
        best_idx, best_ev, best_viol, best_total = -1, None, None, math.inf
        for idx, ev in pool:
            viol = _violations(ev, constraints)
            total = sum(viol.values())
            better = total < best_total or (
                total == best_total
                and best_ev is not None
                and (
                    (1 if ev.capital_feasible else 0, float(ev.score))
                    > (1 if best_ev.capital_feasible else 0, float(best_ev.score))
                )
            )
            if better:
                best_idx, best_ev, best_viol, best_total = idx, ev, viol, total
        assert best_ev is not None and best_viol is not None
        binding = max(best_viol, key=lambda k: best_viol[k]) if max(best_viol.values()) > 0 else "EV"
        raw_violations = {
            "pop_shortfall_pp": round(max(0.0, float(constraints.pop_target_pct) - float(best_ev.pop.pop_rank_pct)), 2),
            "ev_shortfall_ratio": round(
                max(0.0, float(constraints.ev_ratio_required) - float(best_ev.ev_ratio)), 4
            ),
        }
        if constraints.profit_target_pct is not None:
            actual = float(best_ev.profit_pct_of_capital) if best_ev.profit_pct_of_capital is not None else 0.0
            raw_violations["profit_shortfall_pct"] = round(
                max(0.0, float(constraints.profit_target_pct) - actual), 2
            )
        if constraints.max_loss_pct is not None:
            raw_violations["max_loss_excess_pct"] = round(
                max(0.0, float(best_ev.loss_pct_of_capital) - float(constraints.max_loss_pct)), 2
            )
        explanation = _binding_explanation(best_ev, constraints, binding)
        suggestions = _binding_suggestions(evals, best_ev, constraints, binding)
        nearest = {"candidate_index": best_idx, "violations": raw_violations, "explanation": explanation}

    return {
        "ranked": actionable,
        "pareto_points": pareto_points,
        "feasibility": {
            "feasible": feasible,
            "binding_constraint": binding,
            "explanation": explanation,
            "nearest": nearest,
            "binding_suggestions": suggestions,
        },
    }
