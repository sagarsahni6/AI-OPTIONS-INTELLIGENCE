"""Greeks, scenario repricing and adjustment planning (Track A).

All outputs are display-only analytics for a generated candidate: Greeks
now and at a target date (BSM per lot), a 21-row spot x IV scenario table
(T+0 reprice and expiry P&L, net of the same charges+slippage figure the
solver uses, so the 0/0 row reads as approximately minus costs), and an
adjustment plan that scans spot +-3% for POP-drop / delta-breach triggers
and prices a roll (credit structures), a delta hedge (debit structures)
or an exit fallback. No order path exists here.
"""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal

import numpy as np

from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.backtesting.charges import LegChargeSpec, calculate_round_trip_charges, calculate_trade_charges
from app.core.time_utils import IST, UTC
from app.generator.pop_engine import build_density, integrate_pop_ev
from app.generator.solver import CandidateEval, GeneratorConstraints, price_template
from app.generator.structures import ChainView, StructureTemplate, liquid_leg_keys
from app.greeks.bsm import bsm_price_and_greeks, time_to_expiry_years

_RATE = 0.068


def _vol_at(view: ChainView, strike: float, iv_shift_pts: float = 0.0) -> float:
    if view.surface_iv_by_strike:
        items = sorted((float(k), float(v)) for k, v in view.surface_iv_by_strike.items())
        ks = np.array([k for k, _ in items], dtype=float)
        vs = np.array([v for _, v in items], dtype=float)
        return max(0.01, (float(np.interp(strike, ks, vs)) + iv_shift_pts) / 100.0)
    if view.atm_iv_pct is not None:
        return max(0.01, (float(view.atm_iv_pct) + iv_shift_pts) / 100.0)
    raise ValueError("IV_UNAVAILABLE: scenario maths requires an IV surface or ATM IV")


def _iv_source(view: ChainView) -> str:
    if view.svi is not None and view.svi.fit_ok and view.surface_iv_by_strike:
        return "SVI_SURFACE"
    if view.surface_iv_by_strike:
        return "MARKET_SURFACE"
    return "ATM_IV"


def _vol_for_leg(view: ChainView, leg: OptionLegSpec, iv_shift_pts: float = 0.0) -> float:
    """Per-leg market IV when the chain carries one, else the surface vol.

    Anchoring repricing to traded mids (the IVs were solved from them)
    keeps the scenario 0/0 row at approximately minus costs instead of
    minus costs plus SVI smoothing basis.
    """
    chain_leg = view.legs.get((leg.strike, leg.option_type))
    if chain_leg is not None and chain_leg.iv_pct is not None:
        return max(0.01, (float(chain_leg.iv_pct) + iv_shift_pts) / 100.0)
    return _vol_at(view, float(leg.strike), iv_shift_pts=iv_shift_pts)


def _net_greeks(legs: list[OptionLegSpec], view: ChainView, *, spot: float, t_years: float) -> dict[str, float]:
    delta = gamma = theta = vega = 0.0
    for leg in legs:
        vol = _vol_for_leg(view, leg)
        _price, d, g, th, ve, _rho = bsm_price_and_greeks(
            spot=spot,
            strike=float(leg.strike),
            t_years=max(t_years, 0.0),
            volatility=vol,
            option_type=leg.option_type,
            rate=_RATE,
        )
        sign = 1.0 if leg.side.upper() == "BUY" else -1.0
        qty = float(leg.quantity)
        delta += sign * d * qty
        gamma += sign * g * qty
        theta += sign * th * qty
        vega += sign * ve * qty
    return {
        "delta": round(delta, 4),
        "gamma": round(gamma, 6),
        "theta_per_day": round(theta, 2),
        "vega_per_1pct": round(vega, 2),
    }


def greeks_now_and_target(*, legs: list[OptionLegSpec], view: ChainView, target_date: date) -> dict:
    """Per-lot Greeks now and at 09:15 IST on ``target_date`` (BSM, per-leg IVs)."""
    spot = float(view.spot)
    t_now = time_to_expiry_years(view.expiry_date, as_of_utc=view.snapshot_ts_utc)
    target_utc = datetime.combine(target_date, time(9, 15), tzinfo=IST).astimezone(UTC)
    t_target = time_to_expiry_years(view.expiry_date, as_of_utc=target_utc)
    all_leg_ivs = all(
        (view.legs.get((leg.strike, leg.option_type)) is not None)
        and view.legs[(leg.strike, leg.option_type)].iv_pct is not None
        for leg in legs
    )
    return {
        "now": _net_greeks(legs, view, spot=spot, t_years=t_now),
        "target": _net_greeks(legs, view, spot=spot, t_years=t_target),
        "target_date": target_date.isoformat(),
        "iv_source": "LEG_MARKET_IV" if all_leg_ivs else _iv_source(view),
    }


def _costs_for_legs(legs: list[OptionLegSpec], view: ChainView) -> tuple[Decimal, Decimal]:
    specs = [
        LegChargeSpec(
            side=leg.side,
            entry_price=leg.premium,
            quantity=leg.quantity,
            exit_price=leg.premium,
            option_type=leg.option_type,
            strike_price=leg.strike,
            spot_price=view.spot,
            hold_to_expiry=True,
        )
        for leg in legs
    ]
    charges = calculate_round_trip_charges(specs, asset_class="OPTIONS").total_charges_inr
    slippage = Decimal("0.00")
    for leg in legs:
        chain_leg = view.legs.get((leg.strike, leg.option_type))
        if chain_leg is not None and chain_leg.bid is not None and chain_leg.ask is not None:
            slippage += (chain_leg.ask - chain_leg.bid) / Decimal("2") * Decimal(leg.quantity) * Decimal("0.5")
    return charges, slippage.quantize(Decimal("0.01"))


def scenario_table(*, legs: list[OptionLegSpec], view: ChainView) -> list[dict]:
    """21-row scenario table: spot -3..+3% x IV -3/0/+3 pts, per lot, net of costs.

    ``pnl_inr`` is the T+0 BSM reprice minus the entry premiums actually
    paid/received minus round-trip charges+slippage (so the 0/0 row is
    approximately minus costs: entry spread crossing plus friction).
    ``expiry_pnl_inr`` is the expiry payoff at the shocked spot minus the
    same costs (IV shock does not affect expiry payoff).
    """
    spot = float(view.spot)
    t_now = time_to_expiry_years(view.expiry_date, as_of_utc=view.snapshot_ts_utc)
    charges, slippage = _costs_for_legs(legs, view)
    costs = float(charges + slippage)
    entry_paid = sum(
        float(leg.premium) * leg.quantity if leg.side.upper() == "BUY" else -float(leg.premium) * leg.quantity
        for leg in legs
    )
    rows: list[dict] = []
    for spot_shock in (-3.0, -2.0, -1.0, 0.0, 1.0, 2.0, 3.0):
        shocked_spot = spot * (1.0 + spot_shock / 100.0)
        expiry_pnl = -entry_paid - costs
        for leg in legs:
            intrinsic = (
                max(0.0, shocked_spot - float(leg.strike))
                if leg.option_type.upper() == "CE"
                else max(0.0, float(leg.strike) - shocked_spot)
            )
            expiry_pnl += (intrinsic if leg.side.upper() == "BUY" else -intrinsic) * float(leg.quantity)
        for iv_shock in (-3.0, 0.0, 3.0):
            model_value = 0.0
            for leg in legs:
                vol = _vol_for_leg(view, leg, iv_shift_pts=iv_shock)
                price, *_ = bsm_price_and_greeks(
                    spot=shocked_spot,
                    strike=float(leg.strike),
                    t_years=max(t_now, 0.0),
                    volatility=vol,
                    option_type=leg.option_type,
                    rate=_RATE,
                )
                model_value += (price if leg.side.upper() == "BUY" else -price) * float(leg.quantity)
            rows.append(
                {
                    "spot_shock_pct": spot_shock,
                    "iv_shock_pts": iv_shock,
                    "pnl_inr": round(model_value - entry_paid - costs, 2),
                    "expiry_pnl_inr": round(expiry_pnl, 2),
                }
            )
    return rows


def _exit_cost(legs: list[OptionLegSpec], view: ChainView) -> float:
    """Net cash outflow to close every leg at bid/ask plus exit charges (per lot)."""
    outflow = Decimal("0.00")
    for leg in legs:
        chain_leg = view.legs.get((leg.strike, leg.option_type))
        if chain_leg is None or chain_leg.bid is None or chain_leg.ask is None:
            continue
        if leg.side.upper() == "BUY":  # sell to close at bid
            outflow -= chain_leg.bid * Decimal(leg.quantity)
            outflow += calculate_trade_charges(
                side="SELL", price=chain_leg.bid, quantity=leg.quantity, asset_class="OPTIONS"
            ).total_charges_inr
        else:  # buy to close at ask
            outflow += chain_leg.ask * Decimal(leg.quantity)
            outflow += calculate_trade_charges(
                side="BUY", price=chain_leg.ask, quantity=leg.quantity, asset_class="OPTIONS"
            ).total_charges_inr
    return round(float(outflow), 2)


def _roll_adjustment(
    eval_: CandidateEval, view: ChainView, *, tested_side: str
) -> dict | None:
    """Roll the tested-side short strike one step outward (wing follows)."""
    template = eval_.template
    strikes = view.strikes
    idx_of = {k: i for i, k in enumerate(strikes)}
    liquid = liquid_leg_keys(
        view,
        max_spread_pct=Decimal("2.50"),
        min_open_interest=1000,
        min_volume=100,
        min_liquidity_score=Decimal("35"),
    )
    opt_type = "CE" if tested_side == "UPSIDE" else "PE"
    step_dir = 1 if tested_side == "UPSIDE" else -1
    short_leg = next(
        (t for t in template.legs if t[1] == opt_type and t[2] == "SELL" and t[3] == 1), None
    )
    wing_leg = next(
        (t for t in template.legs if t[1] == opt_type and t[2] == "BUY" and t[3] == 1), None
    )
    if short_leg is None or wing_leg is None:
        return None
    s_idx, w_idx = idx_of.get(short_leg[0]), idx_of.get(wing_leg[0])
    if s_idx is None or w_idx is None:
        return None
    new_s_idx, new_w_idx = s_idx + step_dir, w_idx + step_dir
    if not (0 <= new_s_idx < len(strikes) and 0 <= new_w_idx < len(strikes)):
        return None
    if (strikes[new_s_idx], opt_type) not in liquid or (strikes[new_w_idx], opt_type) not in liquid:
        return None

    old_short = view.legs[(short_leg[0], opt_type)]
    old_wing = view.legs[(wing_leg[0], opt_type)]
    new_short = view.legs[(strikes[new_s_idx], opt_type)]
    new_wing = view.legs[(strikes[new_w_idx], opt_type)]
    old_short_ask = old_short.ask
    old_wing_bid = old_wing.bid
    new_short_bid = new_short.bid
    new_wing_ask = new_wing.ask
    if old_short_ask is None or old_wing_bid is None or new_short_bid is None or new_wing_ask is None:
        return None
    lot_size = old_short.lot_size

    roll_charges = Decimal("0.00")
    for side, price in (
        ("BUY", old_short_ask),
        ("SELL", new_short_bid),
        ("SELL", old_wing_bid),
        ("BUY", new_wing_ask),
    ):
        roll_charges += calculate_trade_charges(
            side=side, price=price, quantity=lot_size, asset_class="OPTIONS"
        ).total_charges_inr
    # Cash outflow of the roll itself (close + reopen), before charges.
    roll_cash = (old_short_ask - new_short_bid + new_wing_ask - old_wing_bid) * Decimal(lot_size)
    est_cost = float((roll_cash + roll_charges).quantize(Decimal("0.01")))

    new_legs_tpl: list[tuple[Decimal, str, str, int]] = []
    for t in template.legs:
        if t == short_leg:
            new_legs_tpl.append((strikes[new_s_idx], opt_type, "SELL", 1))
        elif t == wing_leg:
            new_legs_tpl.append((strikes[new_w_idx], opt_type, "BUY", 1))
        else:
            new_legs_tpl.append(t)
    new_template = StructureTemplate(
        family=template.family,
        catalog_code=template.catalog_code,
        direction=template.direction,
        legs=new_legs_tpl,
        label=f"{template.label} (rolled {opt_type} side)",
    )
    try:
        new_legs, _details, new_charges, new_slippage = price_template(new_template, view)
    except ValueError:
        return None
    # Realized gross P&L on the closed pair (entry premiums from eval legs).
    entry_by_key = {(d["strike"], d["option_type"], d["side"]): Decimal(d["entry_price"]) for d in eval_.leg_details}
    old_short_entry = entry_by_key.get((str(short_leg[0]), opt_type, "SELL"), old_short.bid or Decimal("0"))
    old_wing_entry = entry_by_key.get((str(wing_leg[0]), opt_type, "BUY"), old_wing.ask or Decimal("0"))
    realized = (
        (old_short_entry - (old_short.ask or Decimal("0"))) + ((old_wing.bid or Decimal("0")) - old_wing_entry)
    ) * Decimal(lot_size)
    total_costs = eval_.charges_per_lot_inr + eval_.slippage_per_lot_inr + roll_charges + new_slippage
    payoff = analyze_strategy_payoff(new_legs, estimated_charges_inr=total_costs)
    if not payoff.is_defined_risk or payoff.max_loss_inr is None:
        return None
    new_max_loss = float((payoff.max_loss_inr - realized).quantize(Decimal("0.01")))
    t_expiry = time_to_expiry_years(view.expiry_date, as_of_utc=view.snapshot_ts_utc)
    density = build_density(view, t_years=t_expiry)
    new_pop, _ = integrate_pop_ev(
        density,
        new_legs,
        total_costs_inr=float(total_costs),
        breakevens=[float(b) for b in payoff.breakevens],
    )
    return {
        "action": "ROLL_TESTED_SIDE",
        "tested_side": tested_side,
        "adjustment_legs": [
            {
                "strike": str(short_leg[0]),
                "option_type": opt_type,
                "side": "BUY",
                "ratio": 1,
                "action": "CLOSE_SHORT",
            },
            {
                "strike": str(strikes[new_s_idx]),
                "option_type": opt_type,
                "side": "SELL",
                "ratio": 1,
                "action": "OPEN_SHORT",
            },
            {
                "strike": str(wing_leg[0]),
                "option_type": opt_type,
                "side": "SELL",
                "ratio": 1,
                "action": "CLOSE_WING",
            },
            {
                "strike": str(strikes[new_w_idx]),
                "option_type": opt_type,
                "side": "BUY",
                "ratio": 1,
                "action": "OPEN_WING",
            },
        ],
        "est_cost_inr": round(est_cost, 2),
        "new_max_loss_inr": round(new_max_loss, 2),
        "new_pop_pct": round(new_pop, 2),
        "new_charges_estimate_inr": float(new_charges),
    }


def _delta_hedge_adjustment(eval_: CandidateEval, view: ChainView, *, net_delta: float) -> dict | None:
    """Buy the nearest ATM option against the net delta (1 lot per lot)."""
    hedge_type = "PE" if net_delta > 0 else "CE"
    hedge_leg = view.legs.get((view.atm_strike, hedge_type))
    if hedge_leg is None or hedge_leg.ask is None or hedge_leg.bid is None:
        return None
    liquid = liquid_leg_keys(
        view,
        max_spread_pct=Decimal("2.50"),
        min_open_interest=1000,
        min_volume=100,
        min_liquidity_score=Decimal("35"),
    )
    if (view.atm_strike, hedge_type) not in liquid:
        return None
    legs, _details, _charges, _slip = price_template(eval_.template, view)
    hedge = OptionLegSpec(
        option_type=hedge_type,
        side="BUY",
        strike=view.atm_strike,
        premium=hedge_leg.ask,
        quantity=hedge_leg.lot_size,
    )
    hedge_charges = calculate_round_trip_charges(
        [
            LegChargeSpec(
                side="BUY",
                entry_price=hedge_leg.ask,
                quantity=hedge_leg.lot_size,
                exit_price=hedge_leg.ask,
                option_type=hedge_type,
                strike_price=view.atm_strike,
                spot_price=view.spot,
                hold_to_expiry=True,
            )
        ],
        asset_class="OPTIONS",
    ).total_charges_inr
    hedge_slippage = (hedge_leg.ask - hedge_leg.bid) / Decimal("2") * Decimal(hedge_leg.lot_size) * Decimal("0.5")
    est_cost = float(
        (hedge_leg.ask * Decimal(hedge_leg.lot_size) + hedge_charges + hedge_slippage).quantize(Decimal("0.01"))
    )
    new_legs = [*legs, hedge]
    total_costs = eval_.charges_per_lot_inr + eval_.slippage_per_lot_inr + hedge_charges + hedge_slippage
    payoff = analyze_strategy_payoff(new_legs, estimated_charges_inr=total_costs)
    if not payoff.is_defined_risk or payoff.max_loss_inr is None:
        return None
    t_expiry = time_to_expiry_years(view.expiry_date, as_of_utc=view.snapshot_ts_utc)
    density = build_density(view, t_years=t_expiry)
    new_pop, _ = integrate_pop_ev(
        density, new_legs, total_costs_inr=float(total_costs), breakevens=[float(b) for b in payoff.breakevens]
    )
    return {
        "action": "DELTA_HEDGE",
        "adjustment_legs": [
            {
                "strike": str(view.atm_strike),
                "option_type": hedge_type,
                "side": "BUY",
                "ratio": 1,
                "action": "OPEN_HEDGE",
                "entry_price": str(hedge_leg.ask),
            }
        ],
        "est_cost_inr": round(est_cost, 2),
        "new_max_loss_inr": float(payoff.max_loss_inr),
        "new_pop_pct": round(new_pop, 2),
    }


def adjustment_plan(*, eval_: CandidateEval, view: ChainView, constraints: GeneratorConstraints) -> dict:
    """Scan spot +-3% for adjustment triggers and price the primary adjustment.

    Triggers: risk-neutral POP at the shocked spot falls below
    max(pop_target - 10, 5), or |net delta per lot| exceeds 0.35 x lot
    size. (The scan uses the RN density — physical inputs are not part of
    this signature — so POP triggers are, if anything, slightly late for
    candidates whose rank POP is physical-capped.) Credit structures roll
    the tested side; debit structures delta-hedge; when no liquid
    adjustment exists the plan falls back to EXIT with its closing cost.
    Display only.
    """
    legs, _details, _charges, _slip = price_template(eval_.template, view)
    total_costs = float(eval_.charges_per_lot_inr + eval_.slippage_per_lot_inr)
    breakevens = [float(b) for b in eval_.breakevens]
    t_expiry = time_to_expiry_years(view.expiry_date, as_of_utc=view.snapshot_ts_utc)
    spot = float(view.spot)
    lot_size = legs[0].quantity // max(1, eval_.template.legs[0][3]) if legs else 1
    pop_floor = max(float(constraints.pop_target_pct) - 10.0, 5.0)
    delta_cap = 0.35 * lot_size

    trigger_up: dict | None = None
    trigger_down: dict | None = None
    net_delta_now = _net_greeks(legs, view, spot=spot, t_years=t_expiry)["delta"]
    for step in range(1, 13):  # 0.25% steps to +-3%
        shock = step * 0.25
        for direction, mult in (("UPSIDE", 1.0 + shock / 100.0), ("DOWNSIDE", 1.0 - shock / 100.0)):
            if direction == "UPSIDE" and trigger_up is not None:
                continue
            if direction == "DOWNSIDE" and trigger_down is not None:
                continue
            density = build_density(view, t_years=t_expiry, spot_mult=mult)
            pop_shocked, _ = integrate_pop_ev(density, legs, total_costs_inr=total_costs, breakevens=breakevens)
            delta_shocked = _net_greeks(legs, view, spot=spot * mult, t_years=t_expiry)["delta"]
            reason = None
            if pop_shocked < pop_floor:
                reason = "POP_DROP"
            elif abs(delta_shocked) > delta_cap:
                reason = "DELTA_BREACH"
            if reason is not None:
                entry = {
                    "spot": round(spot * mult, 2),
                    "shock_pct": round(shock if direction == "UPSIDE" else -shock, 2),
                    "reason": reason,
                    "pop_pct": round(pop_shocked, 2),
                    "net_delta": round(delta_shocked, 2),
                }
                if direction == "UPSIDE":
                    trigger_up = entry
                else:
                    trigger_down = entry

    exit_cost = _exit_cost(legs, view)
    primary: dict | None = None
    is_credit = eval_.net_debit_credit_inr < Decimal("0")
    # Tested side = nearer trigger.
    tested_side: str | None = None
    if trigger_up is not None and trigger_down is not None:
        tested_side = "UPSIDE" if abs(trigger_up["shock_pct"]) <= abs(trigger_down["shock_pct"]) else "DOWNSIDE"
    elif trigger_up is not None:
        tested_side = "UPSIDE"
    elif trigger_down is not None:
        tested_side = "DOWNSIDE"

    if tested_side is not None:
        if is_credit:
            primary = _roll_adjustment(eval_, view, tested_side=tested_side)
        else:
            shocked_delta = (trigger_up or trigger_down or {}).get("net_delta", net_delta_now)
            primary = _delta_hedge_adjustment(eval_, view, net_delta=float(shocked_delta))
    if primary is None:
        primary = {"action": "EXIT", "est_cost_inr": exit_cost, "adjustment_legs": []}

    return {
        "action": primary["action"],
        "trigger_levels": {
            "upside": trigger_up,
            "downside": trigger_down,
            "pop_floor_pct": round(pop_floor, 2),
            "delta_cap": round(delta_cap, 2),
        },
        "adjustment_legs": primary.get("adjustment_legs", []),
        "est_cost_inr": primary.get("est_cost_inr", exit_cost),
        "new_max_loss_inr": primary.get("new_max_loss_inr"),
        "new_pop_pct": primary.get("new_pop_pct"),
        "exit_cost_inr": exit_cost,
        "tested_side": tested_side,
        "display_only": True,
    }
