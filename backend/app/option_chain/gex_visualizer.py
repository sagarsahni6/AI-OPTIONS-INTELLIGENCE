"""GEX Visualizer & dealer-hedging simulator (read-only analytics; never gates trades).

Builds the payload behind ``GET /tools/gex/profile`` and
``GET /tools/gex/simulate`` from an enriched option chain. All gamma
exposure maths is delegated to :func:`app.option_chain.gex_v2.compute_gex_v2_profile`
(single source of truth for the platform GEX sign convention: dealer long
calls contribute +gamma, dealer short puts contribute −gamma; units are
₹ crore per 1% spot move). This module only adds presentation-level
derivations on top: OI/GEX walls, a max-pain payout curve, and a
delta-hedging flow simulation under a hypothetical spot shift.

Honesty rules: missing inputs stay ``None`` — nothing is fabricated.
Max-pain payout units are labelled ``INR`` only when every OI-bearing leg
carries a lot size; otherwise the curve is an ``INDEX`` (OI × intrinsic).
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app.greeks.bsm import bsm_price_and_greeks, implied_carry_yield, time_to_expiry_years
from app.option_chain.analyzer import calculate_max_pain_strike
from app.option_chain.gex_v2 import compute_gex_v2_profile

SHIFT_PCT_MIN = -3.0
SHIFT_PCT_MAX = 3.0

_SIMULATION_ASSUMPTIONS = [
    "Dealer positioning inferred from open interest: dealers are assumed long calls and short puts "
    "(the platform GEX v2 sign convention: CE +1, PE −1).",
    "Dealer delta = Σ call delta × CE OI × lot − Σ put delta × PE OI × lot (put delta is negative, "
    "so short puts add positive dealer delta).",
    "Hedge flow = −(dealer delta after the shift − dealer delta now): the underlying units dealers "
    "must trade to return to delta-neutral.",
    "Implied volatility per leg is held constant across the shift (no vol-of-vol / skew response).",
    "European Black-Scholes-Merton deltas/gammas; time to expiry and carry held fixed.",
    "Open interest is held constant; the simulation does not model new option trades during the move.",
    "Simulation is telemetry only — it never gates or sizes trades.",
]


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _leg_iv_pct(leg: dict[str, Any]) -> float | None:
    iv = _as_float(leg.get("iv"))
    if iv is None:
        iv = _as_float(leg.get("implied_volatility"))
    return iv


def _leg_usable_for_simulation(leg: dict[str, Any]) -> bool:
    """A leg feeds the hedging simulation only with measured gamma + IV.

    Mirrors the GEX v2 leg rule: an explicit non-VALID ``iv_status``
    excludes the leg; legs without the key (bare test/legacy payloads)
    are usable when gamma and IV are present.
    """
    status = leg.get("iv_status")
    if status is not None and str(status).upper() != "VALID":
        return False
    if _as_float(leg.get("gamma")) is None:
        return False
    iv = _leg_iv_pct(leg)
    return iv is not None and iv > 0


def _strike_rows(chain: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in chain.get("strikes") or []:
        k = _as_float(row.get("strike_price"))
        if k is None or k <= 0:
            continue
        rows.append(row)
    rows.sort(key=lambda r: float(r["strike_price"]))
    return rows


def _max_pain_block(chain: dict[str, Any]) -> dict[str, Any]:
    """Max-pain strike (platform definition) plus the full payout curve.

    The strike comes from ``calculate_max_pain_strike`` (OI-weighted
    intrinsic payout argmin) so the visualizer can never disagree with
    the chain page. The curve evaluates the same payout at every listed
    strike as the hypothetical settlement price, additionally weighted by
    lot size when lot sizes are known (``units="INR"``); the lot-free
    ``payout_index`` is always included and its argmin is the reported
    strike.
    """
    rows = _strike_rows(chain)
    strike = calculate_max_pain_strike(rows) if rows else None

    lots_known = True
    legs: list[tuple[float, str, int, int]] = []  # (strike, type, oi, lot)
    for row in rows:
        k = float(row["strike_price"])
        for opt_type in ("CE", "PE"):
            leg = row.get(opt_type) or {}
            oi = int(leg.get("open_interest") or 0)
            if oi <= 0:
                continue
            raw_lot = leg.get("lot_size")
            lot = int(raw_lot) if raw_lot else 1
            if not raw_lot:
                lots_known = False
            legs.append((k, opt_type, oi, lot))

    curve: list[dict[str, Any]] = []
    for row in rows:
        settle = float(row["strike_price"])
        payout_index = 0.0
        payout_inr = 0.0
        for k, opt_type, oi, lot in legs:
            intrinsic = max(0.0, settle - k) if opt_type == "CE" else max(0.0, k - settle)
            payout_index += intrinsic * oi
            payout_inr += intrinsic * oi * lot
        curve.append(
            {
                "settle": str(row["strike_price"]),
                "payout_index": round(payout_index, 2),
                "payout_inr": round(payout_inr, 2) if lots_known else None,
            }
        )

    return {
        "strike": str(strike) if strike is not None else None,
        "scope": chain.get("max_pain_scope"),
        "units": "INR" if lots_known and legs else "INDEX",
        "curve": curve,
    }


def _walls(strike_profile: list[dict[str, Any]], spot: float) -> dict[str, Any]:
    """OI walls (spot-sided) and GEX walls (largest absolute leg GEX)."""
    call_wall_oi = max(
        (e for e in strike_profile if float(e["strike_price"]) > spot),
        key=lambda e: int(e.get("ce_oi") or 0),
        default=None,
    )
    put_wall_oi = max(
        (e for e in strike_profile if float(e["strike_price"]) < spot),
        key=lambda e: int(e.get("pe_oi") or 0),
        default=None,
    )
    call_wall_gex = max(strike_profile, key=lambda e: abs(float(e.get("call_gex_cr") or 0.0)), default=None)
    put_wall_gex = max(strike_profile, key=lambda e: abs(float(e.get("put_gex_cr") or 0.0)), default=None)

    def _oi_wall(entry: dict[str, Any] | None, oi_key: str) -> dict[str, Any] | None:
        if entry is None or int(entry.get(oi_key) or 0) <= 0:
            return None
        return {"strike_price": entry["strike_price"], oi_key: int(entry[oi_key])}

    def _gex_wall(entry: dict[str, Any] | None, gex_key: str) -> dict[str, Any] | None:
        if entry is None or float(entry.get(gex_key) or 0.0) == 0.0:
            return None
        return {"strike_price": entry["strike_price"], gex_key: float(entry[gex_key])}

    return {
        "call_wall_oi": _oi_wall(call_wall_oi, "ce_oi"),
        "put_wall_oi": _oi_wall(put_wall_oi, "pe_oi"),
        "call_wall_gex": _gex_wall(call_wall_gex, "call_gex_cr"),
        "put_wall_gex": _gex_wall(put_wall_gex, "put_gex_cr"),
    }


def build_gex_visualizer_payload(chain: dict[str, Any]) -> dict[str, Any]:
    """Assemble the GEX Visualizer profile payload from an enriched chain.

    Reuses ``chain["gex_v2"]`` when the enriched chain already carries it
    (``AnalyticsService.get_enriched_option_chain`` computes it in the
    same request, so recomputing would double the spot-sweep cost for
    identical output); falls back to ``compute_gex_v2_profile(chain)``
    for bare chains. Either way the numbers come from the one GEX v2
    implementation — the formula is never forked here.
    """
    gex_v2 = chain.get("gex_v2")
    if not isinstance(gex_v2, dict) or "strike_profile" not in gex_v2:
        gex_v2 = compute_gex_v2_profile(chain)

    spot = _as_float(chain.get("spot_price"))
    strike_profile = list(gex_v2.get("strike_profile") or [])
    walls = (
        _walls(strike_profile, spot)
        if spot is not None and spot > 0
        else {
            "call_wall_oi": None,
            "put_wall_oi": None,
            "call_wall_gex": None,
            "put_wall_gex": None,
        }
    )

    return {
        "underlying_name": chain.get("underlying_name"),
        "expiry_date": chain.get("expiry_date"),
        "available_expiries": chain.get("available_expiries") or [],
        "spot_price": str(chain["spot_price"]) if chain.get("spot_price") is not None else None,
        "atm_strike": str(chain["atm_strike"]) if chain.get("atm_strike") is not None else None,
        "snapshot_ts_utc": chain.get("snapshot_ts_utc"),
        "provenance": chain.get("provenance"),
        "total_net_gex_cr": gex_v2.get("total_net_gex_cr"),
        "gross_gex_cr": gex_v2.get("gross_gex_cr"),
        "gex_at_spot_cr": gex_v2.get("gex_at_spot_cr"),
        "gamma_flip_level": gex_v2.get("gamma_flip_level"),
        "flip_method": gex_v2.get("flip_method"),
        "dealer_regime": gex_v2.get("dealer_regime"),
        "intraday_bias_signal": gex_v2.get("intraday_bias_signal"),
        "excluded_legs": gex_v2.get("excluded_legs"),
        "strike_profile": strike_profile,
        "cumulative_gamma_profile": gex_v2.get("cumulative_gamma_profile") or [],
        "zero_dte_strike_inputs": gex_v2.get("zero_dte_strike_inputs"),
        **walls,
        "max_pain": _max_pain_block(chain),
        "gex_units": "INR_CRORE_PER_1PCT_MOVE",
        "may_gate_trades": False,
    }


def _band_for(strike: float, spot: float) -> str:
    if strike < spot * 0.99:
        return "BELOW_MINUS_1PCT"
    if strike < spot:
        return "MINUS_1PCT_TO_SPOT"
    if strike <= spot * 1.01:
        return "SPOT_TO_PLUS_1PCT"
    return "ABOVE_PLUS_1PCT"


def simulate_dealer_hedging(chain: dict[str, Any], *, spot_shift_pct: float) -> dict[str, Any]:
    """Simulate dealer delta-hedging flow if spot moves by ``spot_shift_pct``.

    Recomputes every usable leg's BSM delta/gamma at spot and at the
    shifted spot (IV held constant), aggregates dealer delta under the
    platform sign convention (long calls, short puts), and reports the
    hedge flow dealers must trade to stay delta-neutral. Returns
    ``status="UNAVAILABLE"`` with a reason when no leg can be priced —
    never a fabricated zero-flow answer.
    """
    if not (SHIFT_PCT_MIN <= spot_shift_pct <= SHIFT_PCT_MAX):
        raise ValueError(f"spot_shift_pct must be within [{SHIFT_PCT_MIN}, {SHIFT_PCT_MAX}], got {spot_shift_pct}")

    base: dict[str, Any] = {
        "underlying_name": chain.get("underlying_name"),
        "expiry_date": chain.get("expiry_date"),
        "spot_price": str(chain["spot_price"]) if chain.get("spot_price") is not None else None,
        "snapshot_ts_utc": chain.get("snapshot_ts_utc"),
        "provenance": chain.get("provenance"),
        "spot_shift_pct": spot_shift_pct,
        "assumptions": list(_SIMULATION_ASSUMPTIONS),
        "may_gate_trades": False,
    }

    spot = _as_float(chain.get("spot_price"))
    if spot is None or spot <= 0:
        return {**base, "status": "UNAVAILABLE", "reason": "NO_SPOT_PRICE"}

    t_years = 0.0
    exp_raw = chain.get("expiry_date")
    if exp_raw:
        try:
            t_years = time_to_expiry_years(date.fromisoformat(str(exp_raw)[:10]))
        except ValueError:
            t_years = 0.0
    if t_years <= 0:
        return {**base, "status": "UNAVAILABLE", "reason": "NO_TIME_TO_EXPIRY"}

    forward = _as_float(chain.get("synthetic_forward_price"))
    div_yield = (
        implied_carry_yield(spot=spot, forward=forward, t_years=t_years) if forward is not None and forward > 0 else 0.0
    )

    spot_shifted = spot * (1.0 + spot_shift_pct / 100.0)

    per_strike: list[dict[str, Any]] = []
    dealer_delta_now = 0.0
    dealer_delta_shifted = 0.0
    gex_now_cr = 0.0
    gex_shifted_cr = 0.0
    legs_used = 0
    legs_excluded = 0

    for row in _strike_rows(chain):
        k = float(row["strike_price"])
        row_delta_now = 0.0
        row_delta_shifted = 0.0
        row_gex_now = 0.0
        row_gex_shifted = 0.0
        row_legs = 0
        for opt_type, sign in (("CE", 1.0), ("PE", -1.0)):
            leg = row.get(opt_type) or {}
            if not leg:
                continue
            oi = int(leg.get("open_interest") or 0)
            if oi <= 0 or not _leg_usable_for_simulation(leg):
                legs_excluded += 1
                continue
            lot = int(leg.get("lot_size") or 1)
            iv = (_leg_iv_pct(leg) or 0.0) / 100.0
            try:
                _p, delta_now, gamma_now, _t, _v, _r = bsm_price_and_greeks(
                    spot=spot,
                    strike=k,
                    t_years=t_years,
                    volatility=iv,
                    option_type=opt_type,
                    dividend_yield=div_yield,
                )
                _p2, delta_shifted, gamma_shifted, _t2, _v2, _r2 = bsm_price_and_greeks(
                    spot=spot_shifted,
                    strike=k,
                    t_years=t_years,
                    volatility=iv,
                    option_type=opt_type,
                    dividend_yield=div_yield,
                )
            except ValueError:
                legs_excluded += 1
                continue
            # Dealer delta: long calls (+delta), short puts (−delta; put
            # delta is negative so this adds positive dealer delta).
            row_delta_now += sign * delta_now * oi * lot
            row_delta_shifted += sign * delta_shifted * oi * lot
            row_gex_now += sign * gamma_now * oi * lot * spot * spot * 0.01 / 1e7
            row_gex_shifted += sign * gamma_shifted * oi * lot * spot_shifted * spot_shifted * 0.01 / 1e7
            row_legs += 1
            legs_used += 1
        if row_legs == 0:
            continue
        dealer_delta_now += row_delta_now
        dealer_delta_shifted += row_delta_shifted
        gex_now_cr += row_gex_now
        gex_shifted_cr += row_gex_shifted
        per_strike.append(
            {
                "strike_price": str(row["strike_price"]),
                "band": _band_for(k, spot),
                "dealer_delta_now": round(row_delta_now, 2),
                "dealer_delta_shifted": round(row_delta_shifted, 2),
                "hedge_flow_units": round(-(row_delta_shifted - row_delta_now), 2),
                "gex_now_cr": round(row_gex_now, 4),
                "gex_shifted_cr": round(row_gex_shifted, 4),
            }
        )

    if legs_used == 0:
        return {
            **base,
            "status": "UNAVAILABLE",
            "reason": "NO_USABLE_LEGS",
            "legs_used": 0,
            "legs_excluded": legs_excluded,
        }

    hedge_flow_units = -(dealer_delta_shifted - dealer_delta_now)
    if hedge_flow_units > 0:
        direction = "BUY"
    elif hedge_flow_units < 0:
        direction = "SELL"
    else:
        direction = "NEUTRAL"

    bands: dict[str, dict[str, Any]] = {}
    for entry in per_strike:
        band = bands.setdefault(
            entry["band"],
            {"band": entry["band"], "hedge_flow_units": 0.0, "gex_shifted_cr": 0.0, "strikes": 0},
        )
        band["hedge_flow_units"] = round(band["hedge_flow_units"] + entry["hedge_flow_units"], 2)
        band["gex_shifted_cr"] = round(band["gex_shifted_cr"] + entry["gex_shifted_cr"], 4)
        band["strikes"] += 1

    return {
        **base,
        "status": "OK",
        "reason": None,
        "spot_shifted": round(spot_shifted, 2),
        "t_years": round(t_years, 6),
        "legs_used": legs_used,
        "legs_excluded": legs_excluded,
        "dealer_delta_now": round(dealer_delta_now, 2),
        "dealer_delta_shifted": round(dealer_delta_shifted, 2),
        "hedge_flow_units": round(hedge_flow_units, 2),
        "hedge_flow_inr": round(hedge_flow_units * spot, 2),
        "hedge_direction": direction,
        "gex_now_cr": round(gex_now_cr, 4),
        "gex_shifted_cr": round(gex_shifted_cr, 4),
        "per_strike": per_strike,
        "bands": [
            bands[b]
            for b in ("BELOW_MINUS_1PCT", "MINUS_1PCT_TO_SPOT", "SPOT_TO_PLUS_1PCT", "ABOVE_PLUS_1PCT")
            if b in bands
        ],
    }
