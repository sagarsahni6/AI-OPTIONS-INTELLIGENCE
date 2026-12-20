"""GEX Visualizer & dealer-hedging simulator tests (Tool 1).

Hand-computed fixtures follow the H4 style in
test_track2d_marketdata_fixes.py: S=24500 → S²·0.01/1e7 = 0.60025, so
gamma 0.001 × OI 10000 × lot 65 = 390.1625 ₹ crore.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest

from app.option_chain.analyzer import calculate_max_pain_strike
from app.option_chain.gex_visualizer import (
    build_gex_visualizer_payload,
    simulate_dealer_hedging,
)

SPOT = "24500"


def _expiry(days: int = 30) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


def _leg(oi: int, *, gamma: str = "0.001", iv: str = "14.0", lot: int = 65) -> dict[str, Any]:
    return {
        "gamma": gamma,
        "open_interest": oi,
        "lot_size": lot,
        "iv": iv,
        "iv_status": "VALID",
    }


def _chain(strikes: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    chain: dict[str, Any] = {
        "underlying_name": "NIFTY",
        "spot_price": SPOT,
        "expiry_date": _expiry(),
        "atm_strike": SPOT,
        "available_expiries": [_expiry()],
        "snapshot_ts_utc": "2026-12-20T04:00:00+00:00",
        "provenance": "PAPER",
        "strikes": strikes,
    }
    chain.update(extra)
    return chain


def _symmetric_chain() -> dict[str, Any]:
    return _chain(
        [
            {"strike_price": "24500", "CE": _leg(10000), "PE": _leg(10000)},
        ]
    )


# ---------------------------------------------------------------------------
# Profile payload: GEX maths reuse + walls + max pain
# ---------------------------------------------------------------------------


def test_profile_reuses_gex_v2_hand_computed_values():
    payload = build_gex_visualizer_payload(_symmetric_chain())
    row = payload["strike_profile"][0]
    assert row["call_gex_cr"] == pytest.approx(390.1625, abs=1e-4)
    assert row["put_gex_cr"] == pytest.approx(-390.1625, abs=1e-4)
    assert payload["total_net_gex_cr"] == pytest.approx(0.0, abs=1e-6)
    assert payload["gross_gex_cr"] == pytest.approx(780.325, abs=1e-3)
    assert payload["gex_units"] == "INR_CRORE_PER_1PCT_MOVE"
    assert payload["may_gate_trades"] is False
    assert payload["spot_price"] == SPOT
    assert payload["snapshot_ts_utc"] == "2026-12-20T04:00:00+00:00"
    assert payload["provenance"] == "PAPER"


def test_profile_reuses_embedded_gex_v2_without_recompute():
    chain = _symmetric_chain()
    chain["gex_v2"] = {
        "strike_profile": [
            {
                "strike_price": "24500",
                "ce_oi": 10000,
                "pe_oi": 10000,
                "call_gex_cr": 111.0,
                "put_gex_cr": -222.0,
                "net_gex_cr": -111.0,
                "ce_lot_size": 65,
                "pe_lot_size": 65,
            }
        ],
        "total_net_gex_cr": -111.0,
        "gross_gex_cr": 333.0,
        "gex_at_spot_cr": -111.0,
        "gamma_flip_level": None,
        "flip_method": "SPOT_SWEPT_CUMULATIVE_GAMMA",
        "dealer_regime": "NEGATIVE_GAMMA_ACCELERATION",
        "intraday_bias_signal": "TREND_MOMENTUM",
        "excluded_legs": 0,
        "cumulative_gamma_profile": [],
        "zero_dte_strike_inputs": {},
    }
    payload = build_gex_visualizer_payload(chain)
    # Embedded values pass through untouched (no recompute fork).
    assert payload["total_net_gex_cr"] == -111.0
    assert payload["strike_profile"][0]["call_gex_cr"] == 111.0


def test_walls_pick_spot_sided_oi_maxima_and_gex_maxima():
    chain = _chain(
        [
            {"strike_price": "24000", "CE": _leg(5000), "PE": _leg(80000)},
            {"strike_price": "24500", "CE": _leg(10000), "PE": _leg(10000)},
            {"strike_price": "25000", "CE": _leg(90000), "PE": _leg(4000)},
            {"strike_price": "25500", "CE": _leg(30000), "PE": _leg(1000)},
        ]
    )
    payload = build_gex_visualizer_payload(chain)
    # OI walls: largest CE OI above spot (25000), largest PE OI below spot (24000).
    assert payload["call_wall_oi"] == {"strike_price": "25000", "ce_oi": 90000}
    assert payload["put_wall_oi"] == {"strike_price": "24000", "pe_oi": 80000}
    # GEX walls: same strikes here because gamma is uniform in the fixture.
    assert payload["call_wall_gex"]["strike_price"] == "25000"
    assert payload["put_wall_gex"]["strike_price"] == "24000"


def test_gex_wall_can_differ_from_oi_wall_when_gamma_differs():
    chain = _chain(
        [
            # Small OI but 20x gamma → largest |call GEX| despite the OI wall elsewhere.
            {"strike_price": "24600", "CE": _leg(5000, gamma="0.02"), "PE": _leg(100)},
            {"strike_price": "25000", "CE": _leg(90000), "PE": _leg(100)},
        ]
    )
    payload = build_gex_visualizer_payload(chain)
    assert payload["call_wall_oi"]["strike_price"] == "25000"
    assert payload["call_wall_gex"]["strike_price"] == "24600"


def test_max_pain_curve_argmin_matches_platform_strike():
    chain = _chain(
        [
            {"strike_price": "24000", "CE": _leg(20000), "PE": _leg(90000)},
            {"strike_price": "24500", "CE": _leg(60000), "PE": _leg(60000)},
            {"strike_price": "25000", "CE": _leg(90000), "PE": _leg(20000)},
        ]
    )
    payload = build_gex_visualizer_payload(chain)
    expected = calculate_max_pain_strike(chain["strikes"])
    assert payload["max_pain"]["strike"] == str(expected)
    curve = payload["max_pain"]["curve"]
    argmin = min(curve, key=lambda p: p["payout_index"])
    assert argmin["settle"] == str(expected)
    assert payload["max_pain"]["units"] == "INR"
    # INR payout = index × lot when the lot is uniform (65 here).
    for point in curve:
        assert point["payout_inr"] == pytest.approx(point["payout_index"] * 65, rel=1e-9)


def test_max_pain_units_index_when_lot_size_missing():
    def bare_leg(oi: int) -> dict[str, Any]:
        return {"gamma": "0.001", "open_interest": oi, "iv": "14.0", "iv_status": "VALID"}

    chain = _chain(
        [
            {"strike_price": "24000", "CE": bare_leg(1000), "PE": bare_leg(5000)},
            {"strike_price": "25000", "CE": bare_leg(5000), "PE": bare_leg(1000)},
        ]
    )
    payload = build_gex_visualizer_payload(chain)
    assert payload["max_pain"]["units"] == "INDEX"
    assert all(p["payout_inr"] is None for p in payload["max_pain"]["curve"])


def test_empty_chain_reports_no_positioning_and_no_walls():
    payload = build_gex_visualizer_payload(_chain([]))
    assert payload["dealer_regime"] == "NO_POSITIONING"
    assert payload["gamma_flip_level"] is None
    assert payload["call_wall_oi"] is None
    assert payload["put_wall_oi"] is None
    assert payload["call_wall_gex"] is None
    assert payload["put_wall_gex"] is None
    assert payload["max_pain"]["strike"] is None
    assert payload["max_pain"]["curve"] == []


def test_zero_oi_walls_are_none_not_fabricated():
    payload = build_gex_visualizer_payload(
        _chain(
            [
                {"strike_price": "24000", "CE": _leg(0), "PE": _leg(0)},
                {"strike_price": "25000", "CE": _leg(0), "PE": _leg(0)},
            ]
        )
    )
    assert payload["call_wall_oi"] is None
    assert payload["put_wall_oi"] is None
    assert payload["call_wall_gex"] is None
    assert payload["put_wall_gex"] is None


# ---------------------------------------------------------------------------
# Hedging simulation
# ---------------------------------------------------------------------------


def _put_heavy_chain() -> dict[str, Any]:
    """Negative-gamma book: dealers short a large put position."""
    return _chain(
        [
            {"strike_price": "24000", "CE": _leg(1000), "PE": _leg(200000)},
            {"strike_price": "24500", "CE": _leg(5000), "PE": _leg(150000)},
            {"strike_price": "25000", "CE": _leg(1000), "PE": _leg(50000)},
        ]
    )


def _call_heavy_chain() -> dict[str, Any]:
    """Positive-gamma book: dealers long a large call position."""
    return _chain(
        [
            {"strike_price": "24000", "CE": _leg(50000), "PE": _leg(1000)},
            {"strike_price": "24500", "CE": _leg(150000), "PE": _leg(5000)},
            {"strike_price": "25000", "CE": _leg(200000), "PE": _leg(1000)},
        ]
    )


def test_simulate_zero_shift_means_zero_flow():
    sim = simulate_dealer_hedging(_put_heavy_chain(), spot_shift_pct=0.0)
    assert sim["status"] == "OK"
    assert sim["hedge_flow_units"] == 0.0
    assert sim["hedge_flow_inr"] == 0.0
    assert sim["hedge_direction"] == "NEUTRAL"
    assert sim["dealer_delta_now"] == sim["dealer_delta_shifted"]
    assert sim["gex_now_cr"] == sim["gex_shifted_cr"]
    assert sim["spot_shifted"] == float(SPOT)


def test_simulate_negative_gamma_spot_up_dealers_buy():
    sim = simulate_dealer_hedging(_put_heavy_chain(), spot_shift_pct=1.0)
    assert sim["status"] == "OK"
    assert sim["gex_now_cr"] < 0
    # Short-put dealers lose positive delta as spot rises → must BUY to re-hedge.
    assert sim["hedge_flow_units"] > 0
    assert sim["hedge_direction"] == "BUY"
    assert sim["hedge_flow_inr"] == pytest.approx(sim["hedge_flow_units"] * float(SPOT), rel=1e-6)


def test_simulate_positive_gamma_spot_up_dealers_sell():
    sim = simulate_dealer_hedging(_call_heavy_chain(), spot_shift_pct=1.0)
    assert sim["status"] == "OK"
    assert sim["gex_now_cr"] > 0
    # Long-call dealers gain delta as spot rises → must SELL to re-hedge.
    assert sim["hedge_flow_units"] < 0
    assert sim["hedge_direction"] == "SELL"


def test_simulate_negative_gamma_spot_down_dealers_sell():
    sim = simulate_dealer_hedging(_put_heavy_chain(), spot_shift_pct=-1.0)
    assert sim["hedge_flow_units"] < 0
    assert sim["hedge_direction"] == "SELL"


def test_simulate_flow_magnitude_grows_with_shift_size():
    chain = _put_heavy_chain()
    flows = [abs(simulate_dealer_hedging(chain, spot_shift_pct=s)["hedge_flow_units"]) for s in (0.5, 1.0, 2.0, 3.0)]
    assert flows == sorted(flows)
    assert flows[0] > 0


def test_simulate_per_strike_rows_sum_to_totals():
    sim = simulate_dealer_hedging(_call_heavy_chain(), spot_shift_pct=1.5)
    assert sim["status"] == "OK"
    row_flow = sum(r["hedge_flow_units"] for r in sim["per_strike"])
    assert row_flow == pytest.approx(sim["hedge_flow_units"], abs=0.05)
    row_gex = sum(r["gex_shifted_cr"] for r in sim["per_strike"])
    assert row_gex == pytest.approx(sim["gex_shifted_cr"], abs=1e-3)
    bands = {b["band"] for b in sim["bands"]}
    assert bands <= {"BELOW_MINUS_1PCT", "MINUS_1PCT_TO_SPOT", "SPOT_TO_PLUS_1PCT", "ABOVE_PLUS_1PCT"}
    assert sum(b["strikes"] for b in sim["bands"]) == len(sim["per_strike"])


def test_simulate_assumptions_are_reported():
    sim = simulate_dealer_hedging(_call_heavy_chain(), spot_shift_pct=0.5)
    text = " ".join(sim["assumptions"]).lower()
    assert "long calls and short puts" in text
    assert "held constant" in text
    assert sim["may_gate_trades"] is False


def test_simulate_no_usable_legs_is_unavailable():
    bad_leg = {"gamma": "0.001", "open_interest": 10000, "lot_size": 65, "iv": "14.0", "iv_status": "FALLBACK"}
    chain = _chain([{"strike_price": "24500", "CE": dict(bad_leg), "PE": dict(bad_leg)}])
    sim = simulate_dealer_hedging(chain, spot_shift_pct=1.0)
    assert sim["status"] == "UNAVAILABLE"
    assert sim["reason"] == "NO_USABLE_LEGS"
    assert sim["legs_used"] == 0
    assert "hedge_flow_units" not in sim


def test_simulate_missing_iv_is_unavailable():
    no_iv = {"gamma": "0.001", "open_interest": 10000, "lot_size": 65}
    chain = _chain([{"strike_price": "24500", "CE": dict(no_iv), "PE": dict(no_iv)}])
    sim = simulate_dealer_hedging(chain, spot_shift_pct=-2.0)
    assert sim["status"] == "UNAVAILABLE"
    assert sim["reason"] == "NO_USABLE_LEGS"


def test_simulate_missing_spot_is_unavailable():
    chain = _put_heavy_chain()
    chain["spot_price"] = None
    sim = simulate_dealer_hedging(chain, spot_shift_pct=1.0)
    assert sim["status"] == "UNAVAILABLE"
    assert sim["reason"] == "NO_SPOT_PRICE"


@pytest.mark.parametrize("shift", [-3.01, 3.01, -10.0, 10.0])
def test_simulate_rejects_out_of_range_shift(shift: float):
    with pytest.raises(ValueError, match="spot_shift_pct"):
        simulate_dealer_hedging(_put_heavy_chain(), spot_shift_pct=shift)


@pytest.mark.parametrize("shift", [-3.0, 3.0])
def test_simulate_accepts_boundary_shifts(shift: float):
    sim = simulate_dealer_hedging(_put_heavy_chain(), spot_shift_pct=shift)
    assert sim["status"] == "OK"
