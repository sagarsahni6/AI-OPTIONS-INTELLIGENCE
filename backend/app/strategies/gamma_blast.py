from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from app.core.time_utils import IST, utc_now


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def compute_expiry_time_window(expiry_date_raw: Any, now_ist: datetime | None = None) -> dict[str, Any]:
    """Evaluate 0-2 DTE countdown and Gamma Blast active trading windows in IST."""
    eff_now = now_ist.astimezone(IST) if now_ist is not None else utc_now().astimezone(IST)
    today_ist = eff_now.date()

    dte = 99
    if isinstance(expiry_date_raw, date):
        dte = max(0, (expiry_date_raw - today_ist).days)
    elif expiry_date_raw:
        try:
            dte = max(0, (date.fromisoformat(str(expiry_date_raw)[:10]) - today_ist).days)
        except ValueError:
            dte = 99

    t_ist = eff_now.time()
    in_afternoon = time(12, 30) <= t_ist <= time(14, 45)
    in_opening = time(9, 20) <= t_ist <= time(10, 30)
    time_window_ok = in_afternoon or (dte == 0 and in_opening)

    if in_afternoon:
        window_label = "AFTERNOON_EXPIRY_WINDOW"
    elif dte == 0 and in_opening:
        window_label = "ZERO_DTE_OPENING_WINDOW"
    else:
        window_label = "OUTSIDE_GAMMA_WINDOW"

    return {
        "dte": dte,
        "dte_eligible": 0 <= dte <= 2,
        "in_afternoon_expiry_window": in_afternoon,
        "in_opening_breakout_window": in_opening,
        "time_window_ok": time_window_ok,
        "window_label": window_label,
        "exempt_midday_chop": 0 <= dte <= 1 and in_afternoon,
    }


def rank_symbols_by_expiry_dte(
    symbols: list[str],
    min_expiry_by_symbol: dict[str, date],
    today_ist: date | None = None,
) -> list[str]:
    """Order symbols so active 0-2 DTE Gamma Blast candidates run first ahead of far expiries."""
    ref_day = today_ist or utc_now().astimezone(IST).date()
    index_syms = {"NIFTY", "BANKNIFTY", "FINNIFTY"}

    def _sort_key(sym: str) -> tuple[int, int, int]:
        u = sym.strip().upper()
        exp = min_expiry_by_symbol.get(u)
        dte = max(0, (exp - ref_day).days) if exp is not None else 999
        in_blast_zone = 0 if dte <= 2 else 1
        idx_tier = 0 if u in index_syms else 1
        return (in_blast_zone, dte, idx_tier)

    return sorted(symbols, key=_sort_key)


def evaluate_gamma_blast(
    *,
    chain: dict[str, Any],
    indicators: Any | None = None,
    market_regime: str | None = None,
    direction: str | None = None,
    now_ist: datetime | None = None,
    iv_percentile: Decimal | float | None = None,
    iv_history_status: str | None = None,
    vrp_pct: Decimal | float | None = None,
    mtf_alignment_score: int | None = None,
    mtf_bias: str | None = None,
    constituent_breadth_score: float | None = None,
    order_flow_ratio: float | None = None,
    selected_strike: Decimal | float | None = None,
) -> dict[str, Any]:
    """Evaluate Balanced Multi-Signal Gamma Blast confluence for 0-2 DTE setups.

    Balanced confluence requires:
      1. 0-2 DTE expiry window (`12:30-14:45 IST` or `09:20-10:30 IST` on 0-DTE)
      2. Active directional breakout (`VWAP`/`ORB`/`BB` expansion with volume >= 1.25x)
      3. At least 2 of 3 Gamma Blast Accelerators:
         - `NEGATIVE_GEX_OR_FLIP`: net dealer GEX < 0 or spot crossed gamma flip in breakout dir
         - `OI_WALL_SHORT_COVERING`: trapped Call/Put writer short-covering or OI wall breach
         - `COIL_EXPANSION`: tight CPR (<= 0.45%) or compressed BB width (<= 0.85%)
    """
    win = compute_expiry_time_window(chain.get("expiry_date"), now_ist=now_ist)
    dte = int(win["dte"])
    dte_eligible = bool(win["dte_eligible"])

    spot_f = _to_float(chain.get("spot_price")) or 0.0
    total_gex_f = _to_float(chain.get("total_net_gex"))
    flip_f = _to_float(chain.get("gamma_flip_strike"))
    res_k_f = _to_float(chain.get("oi_resistance_strike"))
    sup_k_f = _to_float(chain.get("oi_support_strike"))
    res_walls = {_to_float(k) for k in (chain.get("oi_resistance_walls") or []) if _to_float(k) is not None}
    sup_walls = {_to_float(k) for k in (chain.get("oi_support_walls") or []) if _to_float(k) is not None}
    if res_k_f is not None:
        res_walls.add(res_k_f)
    if sup_k_f is not None:
        sup_walls.add(sup_k_f)

    greeks_flow = chain.get("greeks_flow") or {}
    dom_pos = str(greeks_flow.get("dominant_positioning") or "")
    net_call_oi_chg = _to_int(greeks_flow.get("net_call_oi_change"))
    net_put_oi_chg = _to_int(greeks_flow.get("net_put_oi_change"))
    wall_headroom = chain.get("wall_headroom") or {}
    synth_fwd_f = _to_float(chain.get("synthetic_forward_price"))
    skew_25d_f = _to_float(chain.get("iv_skew_25d"))
    u_name = str(chain.get("underlying_name") or "").upper()

    ce_sc_count = 0
    pe_sc_count = 0
    ce_roll_sc_count = 0
    pe_roll_sc_count = 0
    ce_roll_sb_count = 0
    pe_roll_sb_count = 0
    has_rolling_sample = False
    neg_strike_gex_count = 0
    peak_atm_gamma = 0.0
    near_convexities: dict[str, list[tuple[float, float]]] = {"CE": [], "PE": []}
    for row in chain.get("strikes") or []:
        k_f = _to_float(row.get("strike_price"))
        if k_f is None or spot_f <= 0:
            continue
        dist_pct = (k_f - spot_f) / spot_f * 100.0
        abs_dist_pct = abs(dist_pct)

        if abs_dist_pct <= 0.85:
            st_gex = _to_float(row.get("net_gex"))
            if st_gex is not None and st_gex < 0.0:
                neg_strike_gex_count += 1

        if abs_dist_pct <= 1.25:
            for side_key in ("CE", "PE"):
                leg = row.get(side_key)
                if leg:
                    g_val = abs(_to_float(leg.get("gamma")) or 0.0)
                    if g_val > peak_atm_gamma:
                        peak_atm_gamma = g_val
                    th_val = abs(_to_float(leg.get("theta")) or 0.0)
                    if g_val > 0.0:
                        imp_gamma_pnl = 0.5 * g_val * ((spot_f * 0.005) ** 2)
                        conv_ratio = imp_gamma_pnl / max(0.5, th_val)
                        d_abs = abs(_to_float(leg.get("delta")) or 0.0)
                        band_penalty = 0.0 if (selected_strike is not None or 0.32 <= d_abs <= 0.55) else 10000.0
                        rank_dist = abs(k_f - float(selected_strike or spot_f)) + band_penalty
                        near_convexities[side_key].append((rank_dist, conv_ratio))

        # Detect Call writer short-covering near spot or on resistance walls
        ce_leg = row.get("CE")
        if ce_leg and (-1.5 <= dist_pct <= 2.5 or k_f in res_walls):
            ce_buildup = str(ce_leg.get("oi_buildup") or "")
            ce_oi_chg = _to_int(ce_leg.get("oi_change"))
            ce_roll_chg = _to_int(ce_leg.get("rolling_oi_change"))
            ce_ltp = _to_float(ce_leg.get("ltp")) or 0.0
            ce_prev = _to_float(ce_leg.get("prev_close"))
            if ce_roll_chg is not None:
                has_rolling_sample = True
                if ce_roll_chg < 0 and (ce_prev is None or ce_ltp >= ce_prev):
                    ce_roll_sc_count += 1
                elif ce_roll_chg > 0 and ce_buildup == "SHORT_BUILDUP":
                    ce_roll_sb_count += 1
            if ce_buildup == "SHORT_COVERING" or (
                ce_oi_chg is not None and ce_oi_chg < 0 and (ce_prev is None or ce_ltp >= ce_prev)
            ):
                ce_sc_count += 1

        # Detect Put writer short-covering near spot or on support walls
        pe_leg = row.get("PE")
        if pe_leg and (-2.5 <= dist_pct <= 1.5 or k_f in sup_walls):
            pe_buildup = str(pe_leg.get("oi_buildup") or "")
            pe_oi_chg = _to_int(pe_leg.get("oi_change"))
            pe_roll_chg = _to_int(pe_leg.get("rolling_oi_change"))
            pe_ltp = _to_float(pe_leg.get("ltp")) or 0.0
            pe_prev = _to_float(pe_leg.get("prev_close"))
            if pe_roll_chg is not None:
                has_rolling_sample = True
                if pe_roll_chg < 0 and (pe_prev is None or pe_ltp >= pe_prev):
                    pe_roll_sc_count += 1
                elif pe_roll_chg > 0 and pe_buildup == "SHORT_BUILDUP":
                    pe_roll_sb_count += 1
            if pe_buildup == "SHORT_COVERING" or (
                pe_oi_chg is not None and pe_oi_chg < 0 and (pe_prev is None or pe_ltp >= pe_prev)
            ):
                pe_sc_count += 1

    # Infer fallback chain direction when explicit direction is absent
    chain_dir = "NEUTRAL"
    if ce_sc_count > pe_sc_count or (res_k_f is not None and spot_f > res_k_f):
        chain_dir = "BULLISH"
    elif pe_sc_count > ce_sc_count or (sup_k_f is not None and spot_f > 0 and spot_f < sup_k_f):
        chain_dir = "BEARISH"
    elif dom_pos in {"PUT_WRITING_SUPPORT", "LONG_CALL_ACCUMULATION"}:
        chain_dir = "BULLISH"
    elif dom_pos in {"CALL_WRITING_RESISTANCE", "LONG_PUT_HEDGING"}:
        chain_dir = "BEARISH"
    elif flip_f is not None and spot_f > 0 and total_gex_f is not None and total_gex_f < 0:
        chain_dir = "BULLISH" if spot_f >= flip_f else "BEARISH"

    eff_dir = str(direction or "").upper()
    breakout_sig = str(getattr(indicators, "breakout_signal", None) or "") if indicators is not None else ""
    orb_st = str((getattr(indicators, "orb", None) or {}).get("status") or "") if indicators is not None else ""
    st_dir = str(getattr(indicators, "supertrend_direction", None) or "") if indicators is not None else ""
    vwap_f = _to_float(getattr(indicators, "vwap", None)) if indicators is not None else None
    vwap_up = _to_float(getattr(indicators, "vwap_upper_1sd", None)) if indicators is not None else None
    vwap_dn = _to_float(getattr(indicators, "vwap_lower_1sd", None)) if indicators is not None else None
    adx_f = _to_float(getattr(indicators, "adx_14", None)) if indicators is not None else None
    adx_rising = getattr(indicators, "adx_rising", None) if indicators is not None else None
    vr_f = _to_float(getattr(indicators, "volume_ratio", None)) if indicators is not None else None
    bb_w = _to_float(getattr(indicators, "bb_width_pct", None)) if indicators is not None else None
    cpr_w = _to_float((getattr(indicators, "cpr", None) or {}).get("cpr_width_pct")) if indicators is not None else None

    if eff_dir not in {"BULLISH", "BEARISH"}:
        if breakout_sig == "BULLISH_BREAKOUT" or orb_st == "ORB_BULLISH":
            eff_dir = "BULLISH"
        elif breakout_sig == "BEARISH_BREAKDOWN" or orb_st == "ORB_BEARISH":
            eff_dir = "BEARISH"
        elif st_dir in {"BULLISH", "BEARISH"} and vwap_f is not None and spot_f > 0:
            if st_dir == "BULLISH" and spot_f > vwap_f:
                eff_dir = "BULLISH"
            elif st_dir == "BEARISH" and spot_f < vwap_f:
                eff_dir = "BEARISH"
    if eff_dir not in {"BULLISH", "BEARISH"}:
        eff_dir = chain_dir

    has_breakout = False
    if indicators is not None:
        if eff_dir == "BULLISH":
            has_breakout = (
                breakout_sig == "BULLISH_BREAKOUT"
                or orb_st == "ORB_BULLISH"
                or (
                    vwap_f is not None
                    and spot_f > vwap_f
                    and (st_dir == "BULLISH" or (adx_f is not None and adx_f >= 18.0))
                    and (market_regime in {"BULLISH_TREND", "HIGH_VOLATILITY", "SIDEWAYS_RANGE", None})
                )
            )
        elif eff_dir == "BEARISH":
            has_breakout = (
                breakout_sig == "BEARISH_BREAKDOWN"
                or orb_st == "ORB_BEARISH"
                or (
                    vwap_f is not None
                    and spot_f < vwap_f
                    and (st_dir == "BEARISH" or (adx_f is not None and adx_f >= 18.0))
                    and (market_regime in {"BEARISH_TREND", "HIGH_VOLATILITY", "SIDEWAYS_RANGE", None})
                )
            )

    volume_ok = vr_f is not None and vr_f >= 1.25

    # Evaluate the 3 Balanced Gamma Blast Accelerators
    neg_gex = total_gex_f is not None and total_gex_f < 0.0
    flip_cross = bool(
        flip_f is not None
        and spot_f > 0
        and ((eff_dir == "BULLISH" and spot_f >= flip_f) or (eff_dir == "BEARISH" and spot_f <= flip_f))
    )
    accel_neg_gex_or_flip = neg_gex or flip_cross or (neg_strike_gex_count >= 1)

    if eff_dir == "BULLISH":
        accel_oi_wall = bool(
            ce_sc_count >= 1
            or ce_roll_sc_count >= 1
            or (res_k_f is not None and spot_f >= res_k_f > 0)
            or (dom_pos == "PUT_WRITING_SUPPORT" and net_call_oi_chg is not None and net_call_oi_chg < 0)
        )
    elif eff_dir == "BEARISH":
        accel_oi_wall = bool(
            pe_sc_count >= 1
            or pe_roll_sc_count >= 1
            or (sup_k_f is not None and 0 < spot_f <= sup_k_f)
            or (dom_pos == "CALL_WRITING_RESISTANCE" and net_put_oi_chg is not None and net_put_oi_chg < 0)
        )
    else:
        accel_oi_wall = bool((ce_sc_count + pe_sc_count + ce_roll_sc_count + pe_roll_sc_count) >= 1)

    accel_coil = bool((cpr_w is not None and cpr_w <= 0.45) or (bb_w is not None and bb_w <= 0.85))

    accelerators_met: list[str] = []
    if accel_neg_gex_or_flip:
        accelerators_met.append("NEGATIVE_GEX_OR_FLIP")
    if accel_oi_wall:
        accelerators_met.append("OI_WALL_SHORT_COVERING")
    if accel_coil:
        accelerators_met.append("COIL_EXPANSION")

    accel_count = len(accelerators_met)

    # Institutional precision filters (rolling ΔOI velocity, wall headroom, convexity, MTF, breadth, VWAP stretch)
    rolling_oi_velocity_ok: bool | None = None
    if has_rolling_sample:
        if eff_dir == "BULLISH":
            rolling_oi_velocity_ok = ce_roll_sc_count >= 1 or ce_roll_sb_count == 0
        elif eff_dir == "BEARISH":
            rolling_oi_velocity_ok = pe_roll_sc_count >= 1 or pe_roll_sb_count == 0
        else:
            rolling_oi_velocity_ok = (ce_roll_sc_count + pe_roll_sc_count) >= 1

    next_wall_clear = True
    if eff_dir == "BULLISH" and "call_wall_clear" in wall_headroom:
        next_wall_clear = bool(wall_headroom["call_wall_clear"])
    elif eff_dir == "BEARISH" and "put_wall_clear" in wall_headroom:
        next_wall_clear = bool(wall_headroom["put_wall_clear"])

    opt_side = "PE" if eff_dir == "BEARISH" else "CE"
    conv_list = near_convexities.get(opt_side) or []
    convexity_efficiency: float | None = None
    if conv_list:
        conv_list.sort(key=lambda pair: pair[0])
        convexity_efficiency = round(conv_list[0][1], 3)
    convexity_ok = True if convexity_efficiency is None else convexity_efficiency >= 0.22

    vwap_stretch_ok = True
    if eff_dir == "BULLISH" and vwap_up is not None and spot_f > 0 and spot_f > vwap_up * 1.004:
        vwap_stretch_ok = False
    elif eff_dir == "BEARISH" and vwap_dn is not None and spot_f > 0 and spot_f < vwap_dn * 0.996:
        vwap_stretch_ok = False

    mtf_aligned: bool | None = None
    if mtf_alignment_score is not None:
        if eff_dir == "BULLISH":
            mtf_aligned = False if mtf_alignment_score <= -20 else (True if mtf_alignment_score >= 15 else None)
        elif eff_dir == "BEARISH":
            mtf_aligned = False if mtf_alignment_score >= 20 else (True if mtf_alignment_score <= -15 else None)

    breadth_aligned: bool | None = None
    if constituent_breadth_score is not None and u_name in {"NIFTY", "BANKNIFTY", "FINNIFTY"}:
        if eff_dir == "BULLISH":
            breadth_aligned = (
                False
                if constituent_breadth_score <= -35.0
                else (True if constituent_breadth_score >= 20.0 else None)
            )
        elif eff_dir == "BEARISH":
            breadth_aligned = (
                False
                if constituent_breadth_score >= 35.0
                else (True if constituent_breadth_score <= -20.0 else None)
            )

    synthetic_basis_pct: float | None = None
    basis_aligned: bool | None = None
    if synth_fwd_f is not None and spot_f > 0:
        synthetic_basis_pct = round((synth_fwd_f - spot_f) / spot_f * 100.0, 3)
        if eff_dir == "BULLISH":
            basis_aligned = synthetic_basis_pct >= -0.02
        elif eff_dir == "BEARISH":
            basis_aligned = synthetic_basis_pct <= 0.08

    skew_aligned: bool | None = None
    if skew_25d_f is not None:
        if eff_dir == "BULLISH":
            skew_aligned = skew_25d_f <= 2.5
        elif eff_dir == "BEARISH":
            skew_aligned = skew_25d_f >= -2.5

    of_aligned: bool | None = None
    if order_flow_ratio is not None and abs(order_flow_ratio) >= 0.08:
        of_aligned = (
            (eff_dir == "BULLISH" and order_flow_ratio > 0)
            or (eff_dir == "BEARISH" and order_flow_ratio < 0)
        )

    confirmations_passed = sum(
        1
        for flag in (
            rolling_oi_velocity_ok is True,
            neg_strike_gex_count >= 1,
            next_wall_clear,
            convexity_ok and convexity_efficiency is not None,
            vwap_stretch_ok,
            adx_rising is True,
            mtf_aligned is True,
            breadth_aligned is True,
            basis_aligned is True,
            of_aligned is True,
        )
        if flag
    )
    confirmation_edge_pts = round(min(6.0, max(-4.0, (confirmations_passed - 2) * 0.8)), 2)
    accuracy_tier = (
        "INSTITUTIONAL_A+"
        if (accel_count == 3 and confirmations_passed >= 5)
        else ("HIGH_PRECISION" if (accel_count >= 2 and confirmations_passed >= 3) else "STANDARD")
    )

    ivp_f = _to_float(iv_percentile) if iv_history_status == "VALID" else None
    vrp_f = _to_float(vrp_pct)
    use_debit_spread_upgrade = bool(
        (ivp_f is not None and ivp_f >= 75.0) or (vrp_f is not None and vrp_f >= 6.5)
    )
    structure_mode = "DEBIT_SPREAD_0.45D_0.15D" if use_debit_spread_upgrade else "SINGLE_LEG_0.44D"

    precision_gates_ok = bool(
        next_wall_clear
        and vwap_stretch_ok
        and convexity_ok
        and (mtf_aligned is not False)
        and (breadth_aligned is not False)
        and (rolling_oi_velocity_ok is not False)
    )
    active = bool(
        dte_eligible
        and win["time_window_ok"]
        and eff_dir in {"BULLISH", "BEARISH"}
        and has_breakout
        and volume_ok
        and accel_count >= 2
        and precision_gates_ok
    )
    if active:
        status = "ACTIVE"
    elif dte_eligible and (accel_count >= 1 or has_breakout):
        status = "WATCHING"
    else:
        status = "INACTIVE"

    if not dte_eligible:
        score = round(min(24.0, float(accel_count) * 8.0), 1)
    else:
        dte_pts = 25.0 if dte == 0 else (18.0 if dte == 1 else 12.0)
        accel_pts = float(accel_count) * 18.0
        breakout_pts = 15.0 if (has_breakout and volume_ok) else (6.0 if has_breakout else 0.0)
        win_pts = 6.0 if win["time_window_ok"] else 0.0
        score = round(min(100.0, max(0.0, dte_pts + accel_pts + breakout_pts + win_pts)), 1)

    if active:
        trigger_reason = (
            f"{dte}-DTE {eff_dir} Gamma Blast: {' + '.join(accelerators_met)} "
            f"with {vr_f:.2f}x volume breakout"
            if vr_f is not None
            else f"{dte}-DTE {eff_dir} Gamma Blast: {' + '.join(accelerators_met)}"
        )
    elif status == "WATCHING":
        missing: list[str] = []
        if not has_breakout:
            missing.append("breakout")
        if not volume_ok:
            missing.append("vol>=1.25x")
        if accel_count < 2:
            missing.append(f"accel({accel_count}/2)")
        if not win["time_window_ok"]:
            missing.append("window(12:30-14:45)")
        trigger_reason = (
            f"{dte}-DTE coil watching ({eff_dir}); awaiting {', '.join(missing)}"
            if missing
            else f"{dte}-DTE coil watching"
        )
    else:
        trigger_reason = f"DTE {dte} outside 0-2 DTE expiry zone" if not dte_eligible else "No active accelerators"

    return {
        "active": active,
        "status": status,
        "score": score,
        "direction": eff_dir,
        "dte": dte,
        "dte_eligible": dte_eligible,
        "time_window_ok": bool(win["time_window_ok"]),
        "window_label": str(win["window_label"]),
        "in_afternoon_expiry_window": bool(win["in_afternoon_expiry_window"]),
        "exempt_midday_chop": bool(win["exempt_midday_chop"]),
        "has_breakout": has_breakout,
        "volume_ok": volume_ok,
        "volume_ratio": round(vr_f, 2) if vr_f is not None else None,
        "accelerators_met": accelerators_met,
        "accelerators_count": accel_count,
        "wall_short_covering_count": ce_sc_count + pe_sc_count,
        "call_short_covering_count": ce_sc_count,
        "put_short_covering_count": pe_sc_count,
        "rolling_short_covering_count": ce_roll_sc_count + pe_roll_sc_count,
        "rolling_oi_velocity_ok": rolling_oi_velocity_ok,
        "strike_gex_aligned": neg_strike_gex_count >= 1,
        "next_wall_clear": next_wall_clear,
        "convexity_efficiency": convexity_efficiency,
        "convexity_ok": convexity_ok,
        "synthetic_basis_pct": synthetic_basis_pct,
        "skew_aligned": skew_aligned,
        "adx_rising": adx_rising,
        "vwap_stretch_ok": vwap_stretch_ok,
        "mtf_aligned": mtf_aligned,
        "breadth_aligned": breadth_aligned,
        "accuracy_tier": accuracy_tier,
        "confirmation_edge_pts": confirmation_edge_pts,
        "confirmations_passed": confirmations_passed,
        "peak_atm_gamma": round(peak_atm_gamma, 6),
        "structure_mode": structure_mode,
        "use_debit_spread_upgrade": use_debit_spread_upgrade,
        "trigger_reason": trigger_reason,
    }
