"""Track A guardrail + reference-vector tests for the POP Strategy Generator engine.

Reference vectors (Sensibull, Mon 2026-12-21 close): NIFTY spot 25562.55,
T=22.98h to the 22 Dec 15:30 IST expiry, lot 65, ATM IV 13.6. Leg premiums
are the Sensibull prints; leg IVs are solved from those premiums. The
engine must land net-of-costs POP within +-2pp of Sensibull for the long
put butterfly (18%) and within +-2.5pp for the put broken-wing butterfly
(33%; the coordinator prototype's surface POP was 35.26 on a sparse
3-strike surface vs the full-chain SVI used in production, and Sensibull's
vol basis is unpublished — the wider band documents that offset cause).
All three reference structures have managed EV below the expectancy hurdle
at these premiums; the tests assert the EV gate greys them rather than
tuning the maths to pass.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.analytics.payoff import analyze_strategy_payoff
from app.core.time_utils import IST
from app.generator.calibration import (
    apply_calibration,
    brier_score,
    bucket_label,
    fit_isotonic,
    fit_platt,
    summarize_buckets,
)
from app.generator.pop_engine import PopResult, build_density, build_physical_density
from app.generator.scenarios import adjustment_plan, greeks_now_and_target, scenario_table
from app.generator.solver import (
    CandidateEval,
    GeneratorConstraints,
    evaluate_candidate,
    price_template,
    rank_and_pareto,
)
from app.generator.structures import (
    StructureTemplate,
    build_chain_view,
    enumerate_structures,
    liquid_leg_keys,
)
from app.greeks.bsm import bsm_price_and_greeks, solve_implied_volatility, time_to_expiry_years

D = Decimal
SPOT = 25562.55
LOT = 65
EXPIRY = date(2026, 12, 22)
AS_OF = datetime(2026, 12, 22, 15, 30, tzinfo=IST).astimezone(UTC) - timedelta(hours=22.98)
T_YEARS = time_to_expiry_years(EXPIRY, as_of_utc=AS_OF)

# Sensibull reference premiums (Mon 2026-12-21 close).
REF_PREMIUMS = {
    (25450, "PE"): 30.60,
    (25350, "PE"): 12.75,
    (25250, "PE"): 5.25,
    (25550, "PE"): 66.25,
    (25050, "PE"): 1.65,
    (25150, "PE"): 2.70,
    (25750, "CE"): 22.30,
    (25950, "CE"): 6.15,
}


def _smile_iv(strike: float) -> float:
    d = (strike - SPOT) / 500.0
    return 13.6 + (1.15 * abs(d) if d < 0 else 0.35 * d) + 0.25 * d * d


def _leg_dict(strike: int, opt_type: str, *, bid: float, ask: float, oi: int = 50000, volume: int = 20000) -> dict:
    mid = (bid + ask) / 2.0
    solved, _status = solve_implied_volatility(
        market_price=mid, spot=SPOT, strike=float(strike), t_years=T_YEARS, option_type=opt_type
    )
    iv_pct = round(solved * 100.0, 4) if solved is not None else _smile_iv(float(strike))
    return {
        "trading_symbol": f"NIFTY22DEC{strike}{opt_type}",
        "token": f"T{strike}{opt_type}",
        "ltp": str(mid),
        "bid_price": str(bid),
        "ask_price": str(ask),
        "open_interest": oi,
        "volume": volume,
        "lot_size": LOT,
        "iv": str(iv_pct),
        "iv_status": "VALID",
        "liquidity_score": "80.00",
        "spread_pct": str(round((ask - bid) / mid * 100.0, 2)),
        "quote_ts_utc": AS_OF.isoformat(),
    }


def _reference_chain(*, illiquid_strikes: set[tuple[int, str]] | None = None) -> dict:
    illiquid = illiquid_strikes or set()
    strikes = []
    for k in range(24950, 26151, 50):
        row: dict = {"strike_price": str(k), "CE": None, "PE": None}
        for opt_type in ("CE", "PE"):
            if (k, opt_type) in REF_PREMIUMS:
                p = REF_PREMIUMS[(k, opt_type)]
                bid, ask = round(p - 0.05, 2), round(p + 0.05, 2)
            else:
                px, *_ = bsm_price_and_greeks(
                    spot=SPOT,
                    strike=float(k),
                    t_years=T_YEARS,
                    volatility=_smile_iv(float(k)) / 100.0,
                    option_type=opt_type,
                )
                mid = max(px, 0.10)
                bid, ask = round(max(mid - 0.05, 0.05), 2), round(mid + 0.05, 2)
            if (k, opt_type) in illiquid:
                row[opt_type] = _leg_dict(k, opt_type, bid=0.05, ask=3.00, oi=5, volume=0)
                row[opt_type]["liquidity_score"] = "5.00"
            else:
                row[opt_type] = _leg_dict(k, opt_type, bid=bid, ask=ask)
        strikes.append(row)
    return {
        "underlying_name": "NIFTY",
        "expiry_date": EXPIRY.isoformat(),
        "spot_price": str(SPOT),
        "atm_strike": "25550",
        "atm_iv": "13.6",
        "synthetic_forward_price": None,
        "snapshot_ts_utc": AS_OF.isoformat(),
        "provenance": "LIVE",
        "max_pain_strike": "25550",
        "strikes": strikes,
    }


def _view(**kwargs):
    return build_chain_view(_reference_chain(**kwargs), as_of_utc=AS_OF)


def _liquid(view):
    return liquid_leg_keys(
        view,
        max_spread_pct=D("2.50"),
        min_open_interest=1000,
        min_volume=100,
        min_liquidity_score=D("35"),
    )


def _template(family: str, code: str, direction: str, legs: list, label: str) -> StructureTemplate:
    return StructureTemplate(family=family, catalog_code=code, direction=direction, legs=legs, label=label)


BUTTERFLY = _template(
    "LONG_BUTTERFLY",
    "LONG_BUTTERFLY",
    "NEUTRAL",
    [(D("25450"), "PE", "BUY", 1), (D("25350"), "PE", "SELL", 2), (D("25250"), "PE", "BUY", 1)],
    "Long Put Butterfly 25450/25350/25250 PE",
)
BWB = _template(
    "BWB",
    "BROKEN_WING_BUTTERFLY",
    "BULLISH",
    [(D("25550"), "PE", "BUY", 1), (D("25350"), "PE", "SELL", 2), (D("25050"), "PE", "BUY", 1)],
    "Put Broken-Wing Butterfly 25550/25350/25050 PE",
)
CONDOR = _template(
    "IRON_CONDOR",
    "IRON_CONDOR",
    "NEUTRAL",
    [
        (D("25150"), "PE", "BUY", 1),
        (D("25350"), "PE", "SELL", 1),
        (D("25750"), "CE", "SELL", 1),
        (D("25950"), "CE", "BUY", 1),
    ],
    "Iron Condor 25150/25350 PE + 25750/25950 CE",
)
SAGAR_50K = GeneratorConstraints(
    pop_target_pct=D("30"), profit_target_pct=D("8"), max_loss_pct=D("3"), capital_inr=D("50000")
)


def _evaluate(template: StructureTemplate, view=None, constraints: GeneratorConstraints | None = None, **kw):
    return evaluate_candidate(
        template,
        view or _view(),
        constraints or SAGAR_50K,
        realized_vol_pct=kw.get("realized_vol_pct"),
        regime_probs=kw.get("regime_probs"),
        max_holding_minutes=240,
    )


# ---------------------------------------------------------------------------
# Reference vectors
# ---------------------------------------------------------------------------


def test_reference_gross_breakevens_match_sensibull() -> None:
    view = _view()
    legs, _d, _c, _s = price_template(BUTTERFLY, view)
    gross = analyze_strategy_payoff(legs, estimated_charges_inr=D("0"))
    assert [float(b) for b in gross.breakevens] == pytest.approx([25260.0, 25440.0], abs=1.50)

    legs, _d, _c, _s = price_template(BWB, view)
    gross = analyze_strategy_payoff(legs, estimated_charges_inr=D("0"))
    assert [float(b) for b in gross.breakevens] == pytest.approx([25192.0, 25508.0], abs=1.50)


def test_reference_butterfly_net_pop_within_2pp_of_sensibull() -> None:
    ev = _evaluate(BUTTERFLY)
    # Sensibull POP 18%; net-of-costs POP is the correct basis (gross ~20.1).
    assert abs(float(ev.pop.pop_rank_pct) - 18.0) <= 2.0
    assert ev.pop.mc_agreement_pp <= D("1.50")


def test_reference_bwb_net_pop_within_2_5pp_of_sensibull() -> None:
    ev = _evaluate(BWB)
    # Sensibull POP 33%. Band is 2.5pp (not 2pp): the coordinator prototype
    # landed at 35.26 on a sparse 3-strike surface vs the full-chain SVI
    # surface used here, and Sensibull's vol basis is unpublished.
    assert abs(float(ev.pop.pop_rank_pct) - 33.0) <= 2.5
    assert ev.pop.mc_agreement_pp <= D("1.50")


def test_reference_condor_pop_and_mc_agreement() -> None:
    ev = _evaluate(CONDOR)
    assert 65.0 <= float(ev.pop.pop_rank_pct) <= 90.0
    assert ev.pop.mc_agreement_pp <= D("1.50")


def test_reference_structures_all_fail_ev_hurdle() -> None:
    for template in (BUTTERFLY, BWB, CONDOR):
        ev = _evaluate(template)
        hurdle = ev.max_loss_per_lot_inr * D("0.15")
        assert ev.ev_per_lot_inr < hurdle, template.label
        assert "EV_GATE_FAILED" in (ev.veto_reasons or [])
        assert ev.actionable is False


# ---------------------------------------------------------------------------
# Guardrails
# ---------------------------------------------------------------------------


def test_ev_gate_unbypassable_at_pop_target_5() -> None:
    lax = GeneratorConstraints(pop_target_pct=D("5"), capital_inr=D("1000000"))
    for template in (BUTTERFLY, BWB, CONDOR):
        ev = _evaluate(template, constraints=lax)
        assert ev.constraint_results["pop"]["passed"] is True  # POP target met...
        assert "EV_GATE_FAILED" in (ev.veto_reasons or [])  # ...but EV gate still greys it
        assert ev.actionable is False


def test_liquidity_filter_runs_before_pop() -> None:
    # Make the deep-OTM 25050 PE illiquid: a bull-put spread buying it would
    # show very high POP, but it must never reach enumeration/POP maths.
    view = _view(illiquid_strikes={(25050, "PE")})
    liquid = _liquid(view)
    assert (D("25050"), "PE") not in liquid
    templates = enumerate_structures(view, liquid=liquid)
    assert templates
    for tpl in templates:
        assert all((strike, opt) in liquid for strike, opt, _side, _ratio in tpl.legs)
        assert (D("25050"), "PE") not in {(s, o) for s, o, _sd, _r in tpl.legs}


def test_no_undefined_risk_template_emitted() -> None:
    view = _view()
    templates = enumerate_structures(view, liquid=_liquid(view))
    assert templates
    for tpl in templates:
        legs, _d, charges, slippage = price_template(tpl, view)
        payoff = analyze_strategy_payoff(legs, estimated_charges_inr=charges + slippage)
        assert payoff.is_defined_risk, tpl.label


def test_undefined_risk_template_is_vetoed_not_sized() -> None:
    naked = _template("VERTICAL", "BEAR_CALL_SPREAD", "BEARISH", [(D("25750"), "CE", "SELL", 1)], "Naked Call")
    ev = _evaluate(naked)
    assert "UNDEFINED_RISK" in (ev.veto_reasons or [])
    assert ev.actionable is False
    assert ev.lots == 0
    assert ev.capital_feasible is False


def _jade_chain(*, rich_call: bool) -> dict:
    chain = _reference_chain()
    for row in chain["strikes"]:
        k = int(row["strike_price"])
        if k == 25700:
            row["CE"] = _leg_dict(k, "CE", bid=80.0 if rich_call else 30.0, ask=82.0 if rich_call else 32.0)
        if k == 25750:
            row["CE"] = _leg_dict(k, "CE", bid=20.0, ask=22.0)
        if k == 25400:
            row["PE"] = _leg_dict(k, "PE", bid=25.0, ask=27.0)
        if k == 25350:
            row["PE"] = _leg_dict(k, "PE", bid=10.0, ask=12.0)
    return chain


def test_jade_property_enforced() -> None:
    rich_view = build_chain_view(_jade_chain(rich_call=True), as_of_utc=AS_OF)
    jades = enumerate_structures(rich_view, liquid=_liquid(rich_view), families={"JADE_LIZARD"})
    assert jades, "rich-credit chain should emit at least one jade lizard"
    for tpl in jades:
        legs, _d, _c, _s = price_template(tpl, rich_view)
        net_credit = -sum(
            (leg.premium * leg.quantity if leg.side == "BUY" else -leg.premium * leg.quantity) for leg in legs
        ) / D(LOT)
        call_legs = sorted(t for t in tpl.legs if t[1] == "CE")
        call_width = call_legs[-1][0] - call_legs[0][0]
        assert net_credit >= call_width, tpl.label

    poor_view = build_chain_view(_jade_chain(rich_call=False), as_of_utc=AS_OF)
    poor_jades = enumerate_structures(poor_view, liquid=_liquid(poor_view), families={"JADE_LIZARD"})
    # The 25700/25750 call spread no longer carries enough credit for any
    # 25700-short jade; no emitted jade may use that short strike.
    assert all((D("25700"), "CE", "SELL", 1) not in tpl.legs for tpl in poor_jades)


def test_density_fallback_when_svi_fit_fails() -> None:
    chain = _reference_chain()
    for i, row in enumerate(chain["strikes"]):
        for opt_type in ("CE", "PE"):
            if row[opt_type] is not None:
                row[opt_type]["iv"] = "13.0" if i % 2 == 0 else "42.0"  # zig-zag IVs: SVI must reject
    view = build_chain_view(chain, as_of_utc=AS_OF)
    assert view.svi is not None and view.svi.fit_ok is False
    density = build_density(view, t_years=T_YEARS)
    assert density.method in {"BL_MARKET", "LOGNORMAL_SMILE", "LOGNORMAL_ATM"}


def test_density_fallback_sparse_chain() -> None:
    chain = _reference_chain()
    chain["strikes"] = [r for r in chain["strikes"] if r["strike_price"] in {"25450", "25550", "25650"}]
    view = build_chain_view(chain, as_of_utc=AS_OF)
    density = build_density(view, t_years=T_YEARS)
    assert density.method in {"LOGNORMAL_SMILE", "LOGNORMAL_ATM"}
    assert len(density.spots) >= 1201


def test_physical_pop_rank_is_conservative_min() -> None:
    ev = _evaluate(
        BUTTERFLY,
        realized_vol_pct=8.0,
        regime_probs={"BULLISH_TREND": 0.6, "BEARISH_TREND": 0.1, "HIGH_VOLATILITY": 0.2},
    )
    assert ev.pop.pop_physical_pct is not None
    assert ev.pop.pop_rank_pct <= ev.pop.pop_rn_pct
    assert ev.pop.pop_rank_pct <= ev.pop.pop_physical_pct
    if "POP_MC_DIVERGENCE" not in ev.pop.warnings:
        assert ev.pop.pop_rank_pct == min(ev.pop.pop_rn_pct, ev.pop.pop_physical_pct)


def test_physical_pop_unavailable_without_realized_vol() -> None:
    view = _view()
    assert build_physical_density(view, t_years=T_YEARS, realized_vol_pct=None, regime_probs=None) is None
    ev = _evaluate(BUTTERFLY, view=view)
    assert ev.pop.pop_physical_pct is None
    assert "PHYSICAL_POP_UNAVAILABLE" in ev.pop.warnings
    if "POP_MC_DIVERGENCE" not in ev.pop.warnings:
        assert ev.pop.pop_rank_pct == ev.pop.pop_rn_pct


def test_sizing_respects_tier_budget() -> None:
    base = _evaluate(CONDOR, constraints=GeneratorConstraints(pop_target_pct=D("30"), capital_inr=D("1000000")))
    assert base.max_loss_per_lot_inr > D("0")
    tier_budget = base.max_loss_per_lot_inr * D("1.5")  # room for exactly 1 lot
    tiered = _evaluate(
        CONDOR,
        constraints=GeneratorConstraints(
            pop_target_pct=D("30"),
            max_loss_pct=D("3"),  # user budget 30000 would allow 2 lots
            capital_inr=D("1000000"),
            tier_risk_budget_inr=tier_budget,
        ),
    )
    assert tiered.lots == 1
    assert tiered.max_loss_total_inr <= tier_budget
    starved = _evaluate(
        CONDOR,
        constraints=GeneratorConstraints(
            pop_target_pct=D("30"), capital_inr=D("1000000"), tier_risk_budget_inr=D("1000")
        ),
    )
    assert starved.lots == 0
    assert starved.capital_feasible is False
    assert "CAPITAL_INFEASIBLE" not in (starved.veto_reasons or [])


def test_solver_infeasibility_names_nearest_and_binding() -> None:
    view = _view()
    templates = enumerate_structures(view, liquid=_liquid(view), families={"LONG_BUTTERFLY", "IRON_CONDOR"})
    impossible = GeneratorConstraints(
        pop_target_pct=D("95"), profit_target_pct=D("50"), max_loss_pct=D("3"), capital_inr=D("1000000")
    )
    evals = [_evaluate(t, view=view, constraints=impossible) for t in templates[:12]]
    result = rank_and_pareto(evals, impossible)
    feasibility = result["feasibility"]
    assert feasibility["feasible"] is False
    assert feasibility["binding_constraint"] in {"POP", "PROFIT", "MAX_LOSS", "EV"}
    nearest = feasibility["nearest"]
    assert nearest is not None
    assert 0 <= nearest["candidate_index"] < len(evals)
    assert nearest["violations"]
    assert nearest["explanation"] and "closest" in nearest["explanation"].lower()
    assert result["ranked"] == []


def _fake_eval(pop_rank: float, ev_ratio: float, *, score: float = 50.0, lots: int = 1) -> CandidateEval:
    pop = PopResult(
        pop_rn_pct=D(str(pop_rank)),
        pop_physical_pct=None,
        pop_rank_pct=D(str(pop_rank)),
        density_method="BL_SVI",
        physical_method=None,
        mc_pop_pct=D(str(pop_rank)),
        mc_paths=20000,
        mc_agreement_pp=D("0.10"),
        pop_iv_plus2_pct=D(str(pop_rank)),
        pop_iv_minus2_pct=D(str(pop_rank)),
        pop_spot_up_half_pct=D(str(pop_rank)),
        pop_spot_down_half_pct=D(str(pop_rank)),
        stability_pp=D("1.00"),
        expiry_ev_inr=D("0"),
        managed_ev_inr=D("0"),
        managed_pop_pct=D(str(pop_rank)),
        tp_hit_pct=D("0"),
        sl_hit_pct=D("0"),
        warnings=[],
    )
    return CandidateEval(
        template=_template("IRON_CONDOR", "IRON_CONDOR", "NEUTRAL", [], f"fake {pop_rank}/{ev_ratio}"),
        leg_details=[],
        net_debit_credit_inr=D("-100"),
        max_loss_per_lot_inr=D("1000"),
        max_profit_per_lot_inr=D("500"),
        breakevens=[],
        reward_to_risk=D("0.50"),
        charges_per_lot_inr=D("100"),
        slippage_per_lot_inr=D("10"),
        pop=pop,
        ev_per_lot_inr=D(str(ev_ratio * 1000)),
        ev_ratio=D(str(ev_ratio)),
        cost_ratio=D("0.05"),
        lots=lots,
        capital_feasible=lots >= 1,
        max_loss_total_inr=D("1000"),
        max_profit_total_inr=D("500"),
        profit_pct_of_capital=D("1.00"),
        loss_pct_of_capital=D("2.00"),
        margin_estimate_per_lot_inr=D("5000"),
        score=D(str(score)),
    )


def test_pareto_set_correctness_on_synthetic_evals() -> None:
    evals = [
        _fake_eval(80.0, 0.20),  # dominated by (85, 0.25)
        _fake_eval(70.0, 0.30),  # pareto
        _fake_eval(60.0, 0.10),  # dominated
        _fake_eval(85.0, 0.25),  # pareto
        _fake_eval(99.0, 0.99, lots=0),  # excluded: not sizeable
    ]
    result = rank_and_pareto(evals, GeneratorConstraints(pop_target_pct=D("50")))
    pareto_idx = {p["candidate_index"] for p in result["pareto_points"]}
    assert pareto_idx == {1, 3}
    assert evals[1].pareto and evals[3].pareto
    assert not evals[0].pareto and not evals[2].pareto and not evals[4].pareto


def test_ranking_orders_actionable_by_score() -> None:
    good = _fake_eval(90.0, 0.40, score=80.0)
    good.actionable = True
    better = _fake_eval(85.0, 0.35, score=90.0)
    better.actionable = True
    greyed = _fake_eval(95.0, 0.45, score=99.0)
    result = rank_and_pareto([good, greyed, better], GeneratorConstraints(pop_target_pct=D("50")))
    assert [e.template.label for e in result["ranked"]] == [better.template.label, good.template.label]
    assert better.rank == 1 and good.rank == 2 and greyed.rank is None
    assert result["feasibility"]["feasible"] is True


# ---------------------------------------------------------------------------
# Chain wrappers, enumeration, scenarios, adjustment
# ---------------------------------------------------------------------------


def test_build_chain_view_accepts_recorded_and_pit_wrappers() -> None:
    recorded = {"payload": _reference_chain(), "snapshot_ts_utc": AS_OF.isoformat()}
    view = build_chain_view(recorded, as_of_utc=AS_OF)
    assert view.spot == D(str(SPOT))
    assert view.provenance == "LIVE"

    pit_strikes = []
    for row in _reference_chain()["strikes"]:
        pit_row: dict = {"strike_price": D(row["strike_price"])}
        for opt_type in ("CE", "PE"):
            leg = row[opt_type]
            pit_row[opt_type] = {
                "token": leg["trading_symbol"],
                "trading_symbol": leg["trading_symbol"],
                "ltp": leg["ltp"],
                "bid_price": leg["bid_price"],
                "ask_price": leg["ask_price"],
                "lot_size": LOT,
                "liquidity_score": leg["liquidity_score"],
                "implied_volatility": leg["iv"],
                "iv": leg["iv"],
                "open_interest": leg["open_interest"],
                "volume": leg["volume"],
            }
        pit_strikes.append(pit_row)
    pit = {
        "strikes": pit_strikes,
        "spot_price": str(SPOT),
        "expiry_date": EXPIRY.isoformat(),
        "underlying_name": "NIFTY",
        "atm_iv": "13.6",
        "max_pain": "25550",
    }
    pit_view = build_chain_view(pit, as_of_utc=AS_OF)
    assert pit_view.provenance == "BACKTEST_PIT"
    assert pit_view.legs[(D("25350"), "PE")].iv_pct is not None
    assert pit_view.max_pain_strike == D("25550")


def test_build_chain_view_rejects_unusable_chain() -> None:
    with pytest.raises(ValueError):
        build_chain_view({"strikes": []}, as_of_utc=AS_OF)
    with pytest.raises(ValueError):
        bad = {"spot_price": "0", "expiry_date": EXPIRY.isoformat(), "strikes": [{"strike_price": "1"}]}
        build_chain_view(bad, as_of_utc=AS_OF)


def test_enumeration_deterministic_deduped_capped() -> None:
    view = _view()
    liquid = _liquid(view)
    first = enumerate_structures(view, liquid=liquid)
    second = enumerate_structures(view, liquid=liquid)
    assert [t.signature() for t in first] == [t.signature() for t in second]
    assert len(first) <= 400
    assert len({t.signature() for t in first}) == len(first)
    families = {t.family for t in first}
    assert {"VERTICAL", "IRON_CONDOR", "IRON_BUTTERFLY", "LONG_BUTTERFLY", "BWB", "RATIO"} <= families
    verticals = enumerate_structures(view, liquid=liquid, families={"BULL_PUT_SPREAD"})
    assert verticals and all(t.catalog_code == "BULL_PUT_SPREAD" for t in verticals)


def test_ratio_far_wing_is_twice_near() -> None:
    view = _view()
    ratios = enumerate_structures(view, liquid=_liquid(view), families={"RATIO"})
    assert ratios
    for tpl in ratios:
        strikes_sorted = sorted({s for s, _o, _sd, _r in tpl.legs})
        assert len(strikes_sorted) == 3
        near = min(strikes_sorted[1] - strikes_sorted[0], strikes_sorted[2] - strikes_sorted[1])
        far = max(strikes_sorted[1] - strikes_sorted[0], strikes_sorted[2] - strikes_sorted[1])
        assert far == 2 * near


def test_scenario_table_shape_and_zero_row() -> None:
    view = _view()
    legs, _d, charges, slippage = price_template(CONDOR, view)
    rows = scenario_table(legs=legs, view=view)
    assert len(rows) == 21
    assert {(r["spot_shock_pct"], r["iv_shock_pts"]) for r in rows} == {
        (s, v) for s in (-3.0, -2.0, -1.0, 0.0, 1.0, 2.0, 3.0) for v in (-3.0, 0.0, 3.0)
    }
    zero = next(r for r in rows if r["spot_shock_pct"] == 0.0 and r["iv_shock_pts"] == 0.0)
    crossing = sum(
        float((view.legs[(leg.strike, leg.option_type)].ask - view.legs[(leg.strike, leg.option_type)].bid) / 2)
        * leg.quantity
        for leg in legs
    )
    total_costs = float(charges + slippage) + crossing
    assert zero["pnl_inr"] < 0
    assert abs(zero["pnl_inr"] + total_costs) <= 30.0  # -costs approx (BSM mid anchor)
    ev = _evaluate(CONDOR, view=view)
    assert zero["expiry_pnl_inr"] == pytest.approx(float(ev.max_profit_per_lot_inr), abs=1.0)
    down = next(r for r in rows if r["spot_shock_pct"] == -3.0 and r["iv_shock_pts"] == 0.0)
    assert down["expiry_pnl_inr"] < zero["expiry_pnl_inr"]


def test_greeks_now_and_target() -> None:
    view = _view()
    legs, _d, _c, _s = price_template(CONDOR, view)
    greeks = greeks_now_and_target(legs=legs, view=view, target_date=EXPIRY)
    assert greeks["target_date"] == EXPIRY.isoformat()
    assert greeks["now"]["theta_per_day"] > 0  # short-premium condor earns theta
    assert abs(greeks["now"]["delta"]) < LOT  # near-neutral at entry
    assert greeks["target"]["vega_per_1pct"] != greeks["now"]["vega_per_1pct"]


def test_adjustment_triggers_found_for_condor() -> None:
    view = _view()
    constraints = GeneratorConstraints(pop_target_pct=D("70"), capital_inr=D("1000000"))
    ev = _evaluate(CONDOR, view=view, constraints=constraints)
    plan = adjustment_plan(eval_=ev, view=view, constraints=constraints)
    triggers = plan["trigger_levels"]
    assert triggers["upside"] is not None or triggers["downside"] is not None
    assert plan["action"] in {"ROLL_TESTED_SIDE", "DELTA_HEDGE", "EXIT"}
    assert plan["est_cost_inr"] is not None
    assert plan["exit_cost_inr"] > 0
    assert plan["display_only"] is True


def test_adjustment_roll_for_liquid_wing_condor() -> None:
    view = _view()
    near_condor = _template(
        "IRON_CONDOR",
        "IRON_CONDOR",
        "NEUTRAL",
        [
            (D("25350"), "PE", "BUY", 1),
            (D("25450"), "PE", "SELL", 1),
            (D("25650"), "CE", "SELL", 1),
            (D("25750"), "CE", "BUY", 1),
        ],
        "Iron Condor 25350/25450 PE + 25650/25750 CE",
    )
    constraints = GeneratorConstraints(pop_target_pct=D("70"), capital_inr=D("1000000"))
    ev = _evaluate(near_condor, view=view, constraints=constraints)
    plan = adjustment_plan(eval_=ev, view=view, constraints=constraints)
    assert plan["action"] == "ROLL_TESTED_SIDE"
    assert plan["new_pop_pct"] is not None
    assert plan["new_max_loss_inr"] is not None
    assert len(plan["adjustment_legs"]) == 4


def test_score_breakdown_shadow_keys_present() -> None:
    ev = _evaluate(BUTTERFLY)
    for key in (
        "regime_compatibility_pts",
        "liquidity_spread_pts",
        "reward_to_risk_pts",
        "volatility_fit_pts",
        "historical_expectancy_pts",
        "quant_edge_pts",
    ):
        assert key in (ev.score_breakdown or {})
    assert D("0") <= ev.score <= D("100")


# ---------------------------------------------------------------------------
# Calibration
# ---------------------------------------------------------------------------


def test_pava_monotonicity() -> None:
    xs = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0]
    ys = [0, 1, 0, 1, 1, 0, 1, 1]
    blocks = fit_isotonic(xs, ys)
    fitted = [b[1] for b in blocks]
    assert fitted == sorted(fitted)
    applied = [apply_calibration(x, method="ISOTONIC", params={"blocks": blocks}) for x in range(0, 101, 5)]
    assert applied == sorted(applied)


def test_platt_and_brier_and_buckets() -> None:
    xs = [10.0] * 10 + [50.0] * 10 + [90.0] * 10
    ys = [0] * 9 + [1] + [0] * 5 + [1] * 5 + [0] + [1] * 9
    a_coef, b_coef = fit_platt(xs, ys)
    lo = apply_calibration(10.0, method="PLATT", params={"a": a_coef, "b": b_coef})
    hi = apply_calibration(90.0, method="PLATT", params={"a": a_coef, "b": b_coef})
    assert lo < 30.0 < hi
    assert hi > 70.0
    pairs = list(zip(xs, ys, strict=True))
    raw_brier = brier_score(pairs)
    calibrated = [(apply_calibration(x, method="PLATT", params={"a": a_coef, "b": b_coef}), y) for x, y in pairs]
    assert brier_score(calibrated) <= raw_brier + 1e-9
    assert bucket_label(73.2) == "70-80"
    assert bucket_label(100.0) == "90-100"
    assert bucket_label(0.0) == "0-10"
    summary = summarize_buckets(pairs)
    assert len(summary) == 10
    bucket_90 = next(s for s in summary if s["bucket"] == "90-100")
    assert bucket_90["n"] == 10 and bucket_90["wins"] == 9
    assert bucket_90["realized_rate_pct"] == pytest.approx(90.0)
    empty = next(s for s in summary if s["bucket"] == "30-40")
    assert empty["n"] == 0 and empty["realized_rate_pct"] is None


def test_registry_has_new_generator_specs() -> None:
    from app.strategies.registry import STRATEGY_BY_CODE

    for code in ("LONG_BUTTERFLY", "JADE_LIZARD", "REVERSE_JADE_LIZARD", "RATIO_SPREAD"):
        spec = STRATEGY_BY_CODE[code]
        assert spec.is_defined_risk is True
        assert spec.trading_style == "INTRADAY"
        assert spec.min_dte_days == 0
        assert spec.entry_rules.get("generator_built") is True
    assert STRATEGY_BY_CODE["LONG_BUTTERFLY"].category == "BUYING"
    assert STRATEGY_BY_CODE["RATIO_SPREAD"].category == "BUYING"
    assert STRATEGY_BY_CODE["JADE_LIZARD"].category == "DEFINED_RISK_SELLING"
    assert STRATEGY_BY_CODE["REVERSE_JADE_LIZARD"].category == "DEFINED_RISK_SELLING"
    assert STRATEGY_BY_CODE["LONG_BUTTERFLY"].max_holding_minutes == 240
    assert STRATEGY_BY_CODE["JADE_LIZARD"].max_holding_minutes == 270
    assert STRATEGY_BY_CODE["RATIO_SPREAD"].max_holding_minutes == 240


def test_resolve_holding_minutes_matches_expiry_dte() -> None:
    from datetime import UTC, date, datetime

    from app.generator.pop_engine import resolve_holding_minutes

    # 2026-12-24 04:30 UTC == 10:00 IST
    as_of = datetime(2026, 12, 24, 4, 30, tzinfo=UTC)
    mode_0, mins_0 = resolve_holding_minutes("AUTO", expiry_date=date(2026, 12, 24), as_of_utc=as_of)
    assert mode_0 == "INTRADAY" and mins_0 == 240

    mode_5, mins_5 = resolve_holding_minutes("AUTO", expiry_date=date(2026, 12, 29), as_of_utc=as_of)
    assert mode_5 == "TO_EXPIRY" and mins_5 > 5 * 24 * 60

    mode_f, mins_f = resolve_holding_minutes("INTRADAY", expiry_date=date(2026, 12, 29), as_of_utc=as_of)
    assert mode_f == "INTRADAY" and mins_f == 240

    mode_e, mins_e = resolve_holding_minutes("TO_EXPIRY", expiry_date=date(2026, 12, 29), as_of_utc=as_of)
    assert mode_e == "TO_EXPIRY" and mins_e == mins_5


def test_direction_and_wing_width_filters() -> None:
    view = _view()
    liquid = _liquid(view)
    bulls = enumerate_structures(view, liquid=liquid, direction="BULLISH", max_templates=200)
    assert bulls and all(t.direction == "BULLISH" for t in bulls)
    narrow = enumerate_structures(
        view, liquid=liquid, wing_width_min_steps=1, wing_width_max_steps=1, max_templates=200
    )
    assert narrow and all(t.wing_steps == 1 for t in narrow)


def test_nearest_candidate_prioritizes_pop_proximity_and_emits_suggestions() -> None:
    from app.generator.solver import rank_and_pareto

    # Low-POP candidate (5.1%) vs high-POP candidate (55%) on a 49% POP target with ₹50k capital.
    low_pop = _evaluate(
        _template(
            "VERTICAL",
            "BEAR_PUT_SPREAD",
            "BEARISH",
            [(D("25400"), "PE", "BUY", 1), (D("25300"), "PE", "SELL", 1)],
            "Low POP",
        ),
        constraints=GeneratorConstraints(pop_target_pct=D("49"), capital_inr=D("50000"), max_loss_pct=D("3")),
    )
    high_pop = _evaluate(
        _template(
            "VERTICAL",
            "BULL_PUT_SPREAD",
            "BULLISH",
            [(D("25400"), "PE", "SELL", 1), (D("25300"), "PE", "BUY", 1)],
            "High POP",
        ),
        constraints=GeneratorConstraints(pop_target_pct=D("49"), capital_inr=D("50000"), max_loss_pct=D("3")),
    )
    low_pop.pop.pop_rank_pct = D("5.10")
    low_pop.actionable = False
    low_pop.capital_feasible = True
    low_pop.lots = 1
    high_pop.pop.pop_rank_pct = D("55.00")
    high_pop.actionable = False
    high_pop.capital_feasible = False
    high_pop.lots = 0
    high_pop.min_capital_for_1_lot_inr = D("120000.00")

    res = rank_and_pareto(
        [low_pop, high_pop],
        GeneratorConstraints(pop_target_pct=D("49"), capital_inr=D("50000"), max_loss_pct=D("3"), horizon="INTRADAY"),
    )
    assert res["feasibility"]["feasible"] is False
    nearest_idx = res["feasibility"]["nearest"]["candidate_index"]
    assert nearest_idx == 1, "Must pick the 55% POP candidate over the 5.1% POP candidate"
    codes = {s["code"] for s in res["feasibility"]["binding_suggestions"]}
    assert "USE_TO_EXPIRY_HORIZON" in codes
    assert "COMPARE_ALL_EXPIRIES" in codes
