from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from app.greeks.bsm import compute_option_greeks, compute_synthetic_forward, time_to_expiry_years
from app.option_chain.gex_v2 import compute_gex_v2_profile
from app.strategies.gamma_blast import evaluate_gamma_blast
from app.volatility.metrics import compute_expected_move
from app.volatility.svi import fit_svi_surface


def score_contract_liquidity(
    *,
    bid_price: Decimal | None,
    ask_price: Decimal | None,
    volume: int,
    open_interest: int,
) -> tuple[Decimal, list[str]]:
    """Documented 0..100 liquidity score weighted across spread (45), OI (30), and volume (25)."""
    warnings: list[str] = []
    if bid_price is None or ask_price is None or bid_price <= Decimal("0") or ask_price <= Decimal("0"):
        return Decimal("10.00"), ["MISSING_OR_ZERO_BID_ASK"]
    if ask_price < bid_price:
        return Decimal("0.00"), ["CROSSED_BID_ASK"]

    mid = (bid_price + ask_price) / Decimal("2")
    spread_pct = float(((ask_price - bid_price) / mid) * Decimal("100")) if mid > Decimal("0") else 100.0

    # Spread component: 0% -> 45 pts, >= 3.0% -> 0 pts
    spread_score = max(0.0, 45.0 * (1.0 - min(spread_pct, 3.0) / 3.0))
    if spread_pct > 1.5:
        warnings.append(f"WIDE_SPREAD_{round(spread_pct, 2)}%")

    # OI component: >= 100,000 -> 30 pts
    oi_score = min(30.0, (open_interest / 100_000.0) * 30.0)
    if open_interest < 10_000:
        warnings.append("LOW_OPEN_INTEREST")

    # Volume component: >= 50,000 -> 25 pts
    vol_score = min(25.0, (volume / 50_000.0) * 25.0)
    if volume < 1_000:
        warnings.append("LOW_VOLUME")

    total = Decimal(str(round(spread_score + oi_score + vol_score, 2)))
    return total, warnings


def calculate_max_pain_strike(strikes_data: list[dict[str, Any]]) -> Decimal | None:
    """Compute option seller Max Pain strike where total intrinsic payout is minimized."""
    if not strikes_data:
        return None
    candidate_strikes = [Decimal(str(row["strike_price"])) for row in strikes_data]
    best_strike: Decimal | None = None
    min_payout: Decimal | None = None

    for settle in candidate_strikes:
        payout = Decimal("0")
        for row in strikes_data:
            k = Decimal(str(row["strike_price"]))
            ce = row.get("CE") or {}
            pe = row.get("PE") or {}
            ce_oi = Decimal(str(ce.get("open_interest") or 0))
            pe_oi = Decimal(str(pe.get("open_interest") or 0))
            if settle > k:
                payout += (settle - k) * ce_oi
            elif settle < k:
                payout += (k - settle) * pe_oi
        if min_payout is None or payout < min_payout:
            min_payout = payout
            best_strike = settle
    return best_strike


def _classify_oi_buildup(
    *,
    ltp: Decimal,
    prev_close: Decimal | None,
    oi_change: int | None,
) -> str:
    if oi_change is None or oi_change == 0 or prev_close is None or prev_close <= Decimal("0"):
        return "NEUTRAL"
    px_chg_pct = ((ltp - prev_close) / prev_close) * Decimal("100")
    if px_chg_pct > Decimal("0.20") and oi_change > 0:
        return "LONG_BUILDUP"
    if px_chg_pct < Decimal("-0.20") and oi_change > 0:
        return "SHORT_BUILDUP"
    if px_chg_pct > Decimal("0.20") and oi_change < 0:
        return "SHORT_COVERING"
    if px_chg_pct < Decimal("-0.20") and oi_change < 0:
        return "LONG_UNWINDING"
    return "NEUTRAL"


def enrich_option_chain(
    raw_chain: dict[str, Any],
    *,
    prev_oi_map: dict[str, int] | None = None,
    rolling_oi_map: dict[str, int] | None = None,
    next_expiry_atm_iv: Decimal | None = None,
) -> dict[str, Any]:
    """Attach forward-adjusted BSM Greeks, IV skew, GEX, ΔOI, liquidity scores, max pain, and 1-SD move."""
    spot = Decimal(str(raw_chain["spot_price"]))
    expiry_dt: date = raw_chain["expiry_date"]
    strikes = raw_chain.get("strikes") or []
    atm_strike = Decimal(str(raw_chain["atm_strike"]))
    t_years = time_to_expiry_years(expiry_dt)

    # Put-call parity synthetic forward from ATM CE/PE mids — only from
    # genuine two-sided quotes within a spread cap. LTP fallbacks and wide
    # ATM markets make parity noise, not a forward (audit H3/M11); when
    # parity is unusable the forward stays None and Greeks use q=0.
    synthetic_forward: Decimal | None = None
    forward_source = "UNAVAILABLE_NO_ATM_LEGS"
    atm_raw = next((r for r in strikes if Decimal(str(r["strike_price"])) == atm_strike), None)
    if atm_raw and atm_raw.get("CE") and atm_raw.get("PE"):
        ce_mid = _two_sided_mid(atm_raw["CE"], max_spread_pct=3.0)
        pe_mid = _two_sided_mid(atm_raw["PE"], max_spread_pct=3.0)
        if ce_mid is None or pe_mid is None:
            forward_source = "UNAVAILABLE_NO_TWO_SIDED_ATM"
        else:
            fwd_f = compute_synthetic_forward(
                spot=float(spot),
                strike=float(atm_strike),
                call_price=ce_mid,
                put_price=pe_mid,
                t_years=t_years,
            )
            if fwd_f is None:
                forward_source = "UNAVAILABLE_PARITY_DEVIATION"
            else:
                synthetic_forward = Decimal(str(round(fwd_f, 2)))
                forward_source = "PARITY_TWO_SIDED"

    atm_ivs: list[Decimal] = []
    highest_call_oi: tuple[int, str | None] = (-1, None)
    highest_put_oi: tuple[int, str | None] = (-1, None)
    call_oi_ranked: list[tuple[int, str]] = []
    put_oi_ranked: list[tuple[int, str]] = []
    call_25d_candidates: list[tuple[float, Decimal]] = []
    put_25d_candidates: list[tuple[float, Decimal]] = []
    total_net_gex = Decimal("0.00")
    strike_gex_pairs: list[tuple[Decimal, Decimal]] = []
    any_atm_stale = False
    enriched_strikes: list[dict[str, Any]] = []
    net_call_oi_chg = 0
    net_put_oi_chg = 0
    weighted_put_writing_flow = 0.0
    weighted_call_writing_flow = 0.0
    weighted_call_buying_flow = 0.0
    weighted_put_buying_flow = 0.0
    fallback_iv_count = 0
    total_iv_attempts = 0
    call_delta_flow = Decimal("0.00")
    put_delta_flow = Decimal("0.00")
    buildup_counts: dict[str, dict[str, int]] = {"CE": {}, "PE": {}}
    rolling_sc_strikes: dict[str, list[str]] = {"CE": [], "PE": []}

    for row in strikes:
        strike = Decimal(str(row["strike_price"]))
        is_atm = strike == atm_strike
        new_row: dict[str, Any] = {
            "strike_price": str(strike),
            "is_atm": is_atm,
            "CE": None,
            "PE": None,
            "net_gex": "0.00",
        }
        strike_gex = Decimal("0.00")
        for opt_type in ("CE", "PE"):
            leg = row.get(opt_type)
            if not leg:
                continue
            ltp = Decimal(str(leg.get("ltp") or "0"))
            bid = Decimal(str(leg["bid_price"])) if leg.get("bid_price") is not None else None
            ask = Decimal(str(leg["ask_price"])) if leg.get("ask_price") is not None else None
            # IV is priced from mid only on a genuine two-sided market
            # (0 < bid <= ask). LTP-priced or zero-mid IVs and fallback-IV
            # Greeks are fabricated measurements (audit H2): such legs emit
            # Greeks as unavailable with an explicit iv_status instead.
            two_sided = bid is not None and ask is not None and bid > Decimal("0") and ask >= bid

            if is_atm and leg.get("provenance") == "STALE":
                any_atm_stale = True

            iv_status = "NO_TWO_SIDED_QUOTE"
            iv_value: Decimal | None = None
            delta_v: Decimal | None = None
            gamma_v: Decimal | None = None
            theta_v: Decimal | None = None
            vega_v: Decimal | None = None
            rho_v: Decimal | None = None
            theo_v: Decimal | None = None
            prob_itm_v: Decimal | None = None
            pricing_model_v: str | None = None
            if two_sided:
                greeks = compute_option_greeks(
                    spot_price=spot,
                    strike_price=strike,
                    expiry_date=expiry_dt,
                    option_type=opt_type,
                    market_price=(bid + ask) / Decimal("2"),  # type: ignore[operator]
                    forward_price=synthetic_forward,
                )
                iv_status = greeks.iv_status
                if greeks.iv_status == "VALID" and greeks.implied_volatility is not None:
                    iv_value = greeks.implied_volatility
                    delta_v = greeks.delta
                    gamma_v = greeks.gamma
                    theta_v = greeks.theta_per_day
                    vega_v = greeks.vega_per_1pct
                    rho_v = greeks.rho_per_1pct
                    theo_v = greeks.theoretical_price
                    prob_itm_v = greeks.prob_itm
                    pricing_model_v = greeks.pricing_model
            iv_valid = iv_status == "VALID" and iv_value is not None

            liq_score, liq_warnings = score_contract_liquidity(
                bid_price=bid,
                ask_price=ask,
                volume=int(leg.get("volume") or 0),
                open_interest=int(leg.get("open_interest") or 0),
            )
            combined_warnings = list(dict.fromkeys([*(leg.get("warnings") or []), *liq_warnings]))

            if not iv_valid:
                fallback_iv_count += 1
            total_iv_attempts += 1

            if is_atm and iv_value is not None:
                atm_ivs.append(iv_value)
            if iv_valid and delta_v is not None and iv_value is not None:
                delta_f = float(delta_v)
                if opt_type == "CE" and 0.05 < delta_f < 0.90:
                    call_25d_candidates.append((abs(delta_f - 0.25), iv_value))
                elif opt_type == "PE" and -0.90 < delta_f < -0.05:
                    put_25d_candidates.append((abs(abs(delta_f) - 0.25), iv_value))

            oi = int(leg.get("open_interest") or 0)
            lot_sz = int(leg.get("lot_size") or 1)
            if opt_type == "CE" and oi > highest_call_oi[0]:
                highest_call_oi = (oi, str(strike))
            if opt_type == "PE" and oi > highest_put_oi[0]:
                highest_put_oi = (oi, str(strike))
            if opt_type == "CE":
                if oi > highest_call_oi[0]:
                    highest_call_oi = (oi, str(strike))
                if oi > 0:
                    call_oi_ranked.append((oi, str(strike)))
            if opt_type == "PE":
                if oi > highest_put_oi[0]:
                    highest_put_oi = (oi, str(strike))
                if oi > 0:
                    put_oi_ranked.append((oi, str(strike)))

            # Dealer Gamma Exposure (GEX): positive for long dealer calls,
            # negative for puts. Only VALID-IV legs contribute — a fallback
            # gamma in GEX/flip is fabricated positioning (audit H2).
            gex_val: Decimal | None = None
            if iv_valid and gamma_v is not None:
                gex_val = (gamma_v * Decimal(oi) * Decimal(lot_sz) * spot * spot * Decimal("0.01")).quantize(
                    Decimal("0.01")
                )
                if opt_type == "PE":
                    gex_val = -gex_val
                strike_gex += gex_val

            sym_key = str(leg.get("trading_symbol"))
            prev_oi = (prev_oi_map or {}).get(sym_key)
            oi_change = (oi - prev_oi) if prev_oi is not None else leg.get("oi_change")
            rolling_prev_oi = (rolling_oi_map or {}).get(sym_key)
            rolling_oi_change = (oi - rolling_prev_oi) if rolling_prev_oi is not None else None
            prev_close = Decimal(str(leg["prev_close"])) if leg.get("prev_close") is not None else None
            oi_buildup = _classify_oi_buildup(
                ltp=ltp, prev_close=prev_close if ltp > Decimal("0") else None, oi_change=oi_change
            )
            if (
                rolling_oi_change is not None
                and rolling_oi_change < 0
                and (prev_close is None or ltp >= prev_close)
            ):
                rolling_sc_strikes[opt_type].append(str(strike))
            buildup_counts[opt_type][oi_buildup] = buildup_counts[opt_type].get(oi_buildup, 0) + 1
            if oi_change is not None:
                # OI change is an observed fact and always counts; delta
                # flow needs a measured delta, so it is VALID-IV only.
                if opt_type == "CE":
                    net_call_oi_chg += int(oi_change)
                else:
                    net_put_oi_chg += int(oi_change)
                if iv_valid and delta_v is not None:
                    abs_d = abs(float(delta_v))
                    flow_mag = abs(int(oi_change)) * (0.5 + abs_d) if abs_d >= 0.08 else 0.0
                    if opt_type == "CE":
                        call_delta_flow += delta_v * Decimal(int(oi_change))
                        if oi_buildup == "SHORT_BUILDUP":
                            weighted_call_writing_flow += flow_mag
                        elif oi_buildup == "LONG_BUILDUP":
                            weighted_call_buying_flow += flow_mag
                    else:
                        put_delta_flow += delta_v * Decimal(int(oi_change))
                        if oi_buildup == "SHORT_BUILDUP":
                            weighted_put_writing_flow += flow_mag
                        elif oi_buildup == "LONG_BUILDUP":
                            weighted_put_buying_flow += flow_mag

            new_row[opt_type] = {
                **leg,
                "quote_ts_utc": (
                    leg["quote_ts_utc"].isoformat()
                    if hasattr(leg.get("quote_ts_utc"), "isoformat")
                    else leg.get("quote_ts_utc")
                ),
                "ltp": str(ltp),
                "prev_close": str(prev_close) if prev_close is not None else None,
                "bid_price": str(bid) if bid is not None else None,
                "ask_price": str(ask) if ask is not None else None,
                "spread_pct": str(leg["spread_pct"]) if leg.get("spread_pct") is not None else None,
                "oi_change": oi_change,
                "rolling_oi_change": rolling_oi_change,
                "oi_buildup": oi_buildup,
                "theoretical_price": str(theo_v) if theo_v is not None else None,
                "iv": str(iv_value) if iv_value is not None else None,
                "iv_status": iv_status,
                "pricing_model": pricing_model_v,
                "delta": str(delta_v) if delta_v is not None else None,
                "gamma": str(gamma_v) if gamma_v is not None else None,
                "theta": str(theta_v) if theta_v is not None else None,
                "vega": str(vega_v) if vega_v is not None else None,
                "rho": str(rho_v) if rho_v is not None else None,
                "prob_itm": str(prob_itm_v) if prob_itm_v is not None else None,
                "gex": str(gex_val) if gex_val is not None else None,
                "liquidity_score": str(liq_score),
                "warnings": combined_warnings,
            }
        new_row["net_gex"] = str(strike_gex.quantize(Decimal("0.01")))
        total_net_gex += strike_gex
        strike_gex_pairs.append((strike, strike_gex))
        enriched_strikes.append(new_row)

    atm_iv = (sum(atm_ivs) / Decimal(len(atm_ivs))).quantize(Decimal("0.01")) if atm_ivs else None
    exp_move_pts, exp_move_pct = compute_expected_move(spot_price=spot, atm_iv_pct=atm_iv, time_to_expiry_years=t_years)
    # Max pain / PCR scopes are labelled honestly (audit M3): ingestion
    # computes both over the full contract set when it can; anything
    # derived here covers only the quoted ±17-strike window.
    raw_max_pain = raw_chain.get("max_pain_strike")
    max_pain: Decimal | None
    if raw_max_pain is not None:
        max_pain = Decimal(str(raw_max_pain))
        max_pain_scope = str(raw_chain.get("max_pain_scope") or "FULL_CHAIN")
    else:
        max_pain = calculate_max_pain_strike(strikes)
        max_pain_scope = "WINDOW_35"
    pcr_oi_scope = str(raw_chain.get("pcr_oi_scope") or "WINDOW_35")

    call_25d_iv = min(call_25d_candidates, key=lambda x: x[0])[1] if call_25d_candidates else None
    put_25d_iv = min(put_25d_candidates, key=lambda x: x[0])[1] if put_25d_candidates else None
    iv_skew_25d = (put_25d_iv - call_25d_iv).quantize(Decimal("0.01")) if (put_25d_iv and call_25d_iv) else None
    iv_term_spread = (
        (atm_iv - next_expiry_atm_iv).quantize(Decimal("0.01"))
        if (atm_iv is not None and next_expiry_atm_iv is not None)
        else None
    )

    # Adjacent-strike flip heuristic (fallback only; GEX v2's spot-swept
    # cumulative profile supersedes it below). Strict sign change with
    # non-zero magnitudes, and no flip at all when gross positioning is
    # zero — a flip manufactured from an empty chain is fabrication (H4).
    gamma_flip_strike: str | None = None
    gross_strike_gex = sum((abs(g) for _k, g in strike_gex_pairs), Decimal("0"))
    if gross_strike_gex > Decimal("0"):
        best_flip_dist: Decimal | None = None
        for idx in range(len(strike_gex_pairs) - 1):
            k1, g1 = strike_gex_pairs[idx]
            k2, g2 = strike_gex_pairs[idx + 1]
            if g1 == 0 or g2 == 0 or (g1 < 0) == (g2 < 0):
                continue
            frac = abs(g1) / (abs(g1) + abs(g2))
            flip_k = (k1 + frac * (k2 - k1)).quantize(Decimal("0.01"))
            dist = abs(flip_k - spot)
            if best_flip_dist is None or dist < best_flip_dist:
                best_flip_dist = dist
                gamma_flip_strike = str(flip_k)

    provenance = "STALE" if (raw_chain["provenance"] == "STALE" or any_atm_stale) else raw_chain["provenance"]

    if weighted_put_writing_flow > weighted_call_writing_flow * 1.15 and net_put_oi_chg > 0:
        dominant_pos = "PUT_WRITING_SUPPORT"
    elif weighted_call_writing_flow > weighted_put_writing_flow * 1.15 and net_call_oi_chg > 0:
        dominant_pos = "CALL_WRITING_RESISTANCE"
    elif weighted_call_buying_flow > weighted_put_buying_flow * 1.15:
        dominant_pos = "LONG_CALL_ACCUMULATION"
    elif weighted_put_buying_flow > weighted_call_buying_flow * 1.15:
        dominant_pos = "LONG_PUT_HEDGING"
    elif net_put_oi_chg > net_call_oi_chg and buildup_counts["PE"].get("SHORT_BUILDUP", 0) > buildup_counts["CE"].get(
        "SHORT_BUILDUP", 0
    ):
        dominant_pos = "PUT_WRITING_SUPPORT"
    elif net_call_oi_chg > net_put_oi_chg and buildup_counts["CE"].get("SHORT_BUILDUP", 0) > buildup_counts["PE"].get(
        "SHORT_BUILDUP", 0
    ):
        dominant_pos = "CALL_WRITING_RESISTANCE"
    elif buildup_counts["CE"].get("LONG_BUILDUP", 0) > buildup_counts["PE"].get("LONG_BUILDUP", 0):
        dominant_pos = "LONG_CALL_ACCUMULATION"
    elif buildup_counts["PE"].get("LONG_BUILDUP", 0) > buildup_counts["CE"].get("LONG_BUILDUP", 0):
        dominant_pos = "LONG_PUT_HEDGING"
    else:
        dominant_pos = "BALANCED"

    fallback_iv_ratio = round(fallback_iv_count / max(1, total_iv_attempts), 4)
    call_oi_ranked.sort(key=lambda x: x[0], reverse=True)
    put_oi_ranked.sort(key=lambda x: x[0], reverse=True)
    oi_resistance_walls = [k for _, k in call_oi_ranked[:3]]
    oi_support_walls = [k for _, k in put_oi_ranked[:3]]

    # Evaluate directional OI-wall headroom above/below spot
    above_calls = [(k, oi_val) for oi_val, k in call_oi_ranked if Decimal(k) > spot]
    above_calls.sort(key=lambda x: Decimal(x[0]))
    below_puts = [(k, oi_val) for oi_val, k in put_oi_ranked if Decimal(k) < spot]
    below_puts.sort(key=lambda x: Decimal(x[0]), reverse=True)

    call_wall_k = above_calls[0][0] if above_calls else None
    put_wall_k = below_puts[0][0] if below_puts else None
    call_dist_pct = (
        round(float((Decimal(call_wall_k) - spot) / spot * Decimal("100")), 3)
        if (call_wall_k is not None and spot > 0)
        else None
    )
    put_dist_pct = (
        round(float((spot - Decimal(put_wall_k)) / spot * Decimal("100")), 3)
        if (put_wall_k is not None and spot > 0)
        else None
    )
    call_wall_row = next((r for r in enriched_strikes if r.get("strike_price") == call_wall_k), None)
    put_wall_row = next((r for r in enriched_strikes if r.get("strike_price") == put_wall_k), None)
    call_wall_sc = bool(
        call_wall_row
        and call_wall_row.get("CE")
        and (
            call_wall_row["CE"].get("oi_buildup") == "SHORT_COVERING"
            or (
                call_wall_row["CE"].get("rolling_oi_change") is not None
                and int(call_wall_row["CE"]["rolling_oi_change"]) < 0
            )
        )
    )
    put_wall_sc = bool(
        put_wall_row
        and put_wall_row.get("PE")
        and (
            put_wall_row["PE"].get("oi_buildup") == "SHORT_COVERING"
            or (
                put_wall_row["PE"].get("rolling_oi_change") is not None
                and int(put_wall_row["PE"]["rolling_oi_change"]) < 0
            )
        )
    )

    atm_index = next(
        (i for i, r in enumerate(enriched_strikes) if Decimal(str(r["strike_price"])) == atm_strike),
        min(
            range(len(enriched_strikes)),
            key=lambda i: abs(Decimal(str(enriched_strikes[i]["strike_price"])) - spot),
            default=0,
        ),
    )

    payload = {
        "underlying_name": raw_chain["underlying_name"],
        "expiry_date": expiry_dt.isoformat(),
        "available_expiries": [e.isoformat() for e in raw_chain.get("available_expiries", [])],
        "spot_price": str(spot),
        # None when parity is unusable — never spot substituted as a
        # measured forward (audit M11). forward_source says why.
        "synthetic_forward_price": str(synthetic_forward) if synthetic_forward is not None else None,
        "forward_source": forward_source,
        "atm_strike": str(atm_strike),
        "atm_index": atm_index,
        "pcr_oi": str(raw_chain["pcr_oi"]) if raw_chain.get("pcr_oi") is not None else None,
        "pcr_oi_scope": pcr_oi_scope,
        "pcr_volume": str(raw_chain["pcr_volume"]) if raw_chain.get("pcr_volume") is not None else None,
        "atm_iv": str(atm_iv) if atm_iv is not None else None,
        "next_expiry_atm_iv": str(next_expiry_atm_iv) if next_expiry_atm_iv is not None else None,
        "iv_term_spread": str(iv_term_spread) if iv_term_spread is not None else None,
        "iv_skew_25d": str(iv_skew_25d) if iv_skew_25d is not None else None,
        "total_net_gex": str(total_net_gex.quantize(Decimal("0.01"))),
        "gamma_flip_strike": gamma_flip_strike,
        "flip_method": "ADJACENT_STRIKE_HEURISTIC" if gamma_flip_strike is not None else "UNAVAILABLE_NO_POSITIONING",
        "greeks_excluded_legs": fallback_iv_count,
        "expected_move_points": str(exp_move_pts) if exp_move_pts is not None else None,
        "expected_move_pct": str(exp_move_pct) if exp_move_pct is not None else None,
        "max_pain_strike": str(max_pain) if max_pain is not None else None,
        "max_pain_scope": max_pain_scope,
        "oi_resistance_strike": highest_call_oi[1],
        "oi_support_strike": highest_put_oi[1],
        "oi_resistance_walls": oi_resistance_walls,
        "oi_support_walls": oi_support_walls,
        "wall_headroom": {
            "call_wall_strike": call_wall_k,
            "call_dist_pct": call_dist_pct,
            "call_wall_clear": True if (call_dist_pct is None or call_dist_pct >= 0.30 or call_wall_sc) else False,
            "put_wall_strike": put_wall_k,
            "put_dist_pct": put_dist_pct,
            "put_wall_clear": True if (put_dist_pct is None or put_dist_pct >= 0.30 or put_wall_sc) else False,
        },
        "fallback_iv_ratio": fallback_iv_ratio,
        "greeks_flow": {
            "net_call_oi_change": net_call_oi_chg,
            "net_put_oi_change": net_put_oi_chg,
            "call_delta_flow": str(call_delta_flow.quantize(Decimal("0.01"))),
            "put_delta_flow": str(put_delta_flow.quantize(Decimal("0.01"))),
            "buildup_counts": buildup_counts,
            "rolling_short_covering": rolling_sc_strikes,
            "dominant_positioning": dominant_pos,
        },
        "snapshot_ts_utc": raw_chain["snapshot_ts_utc"].isoformat(),
        "provenance": provenance,
        "strikes": enriched_strikes,
    }
    fwd_for_svi = float(synthetic_forward if synthetic_forward is not None else spot)
    svi_pairs: list[tuple[Decimal, float]] = []
    for row in enriched_strikes:
        k_dec = Decimal(str(row["strike_price"]))
        k_f = float(k_dec)
        leg_candidates = [
            row.get(k_side)
            for k_side in (("PE", "CE") if k_f < fwd_for_svi else ("CE", "PE"))
        ]
        chosen_iv: float | None = None
        for l_c in leg_candidates:
            if (
                isinstance(l_c, dict)
                and l_c.get("iv") is not None
                and l_c.get("iv_status") in (None, "VALID")
            ):
                v = float(l_c["iv"])
                if 1.0 <= v <= 250.0:
                    chosen_iv = v
                    break
        if chosen_iv is not None:
            svi_pairs.append((k_dec, chosen_iv))
    svi_res = fit_svi_surface(
        svi_pairs,
        forward_price=fwd_for_svi,
        t_years=t_years,
        expiry_label=expiry_dt.isoformat(),
    )
    payload["svi_surface"] = {
        "fit_ok": svi_res.fit_ok,
        "params": svi_res.params,
        "rmse_iv_pct": svi_res.rmse_iv_pct,
        "durrleman_min_g": svi_res.durrleman_min_g,
        "fit_reject_reason": svi_res.fit_reject_reason,
        "forward_source": forward_source,
        "skew_signal": svi_res.skew_signal,
        "wing_mispricings": svi_res.wing_mispricings,
        "surface_iv_by_strike": {str(k): v for k, v in svi_res.surface_iv_by_strike.items()},
    }
    gex_v2 = compute_gex_v2_profile(payload)
    payload["gex_v2"] = gex_v2
    if gex_v2.get("gamma_flip_level") is not None:
        payload["gamma_flip_strike"] = gex_v2["gamma_flip_level"]
        payload["flip_method"] = gex_v2.get("flip_method")
    elif gex_v2.get("flip_method") == "UNAVAILABLE_NO_POSITIONING":
        payload["gamma_flip_strike"] = None
        payload["flip_method"] = "UNAVAILABLE_NO_POSITIONING"
    payload["gamma_blast"] = evaluate_gamma_blast(chain=payload)
    return payload


def _two_sided_mid(leg: dict[str, Any], *, max_spread_pct: float | None = None) -> float | None:
    """Mid of a genuine two-sided quote (0 < bid <= ask), else None.

    No LTP fallback: a last-trade price is not a market midpoint and must
    never feed parity or IV pricing (audit H2/H3).
    """
    bid = leg.get("bid_price")
    ask = leg.get("ask_price")
    if bid is None or ask is None:
        return None
    try:
        bid_f, ask_f = float(bid), float(ask)
    except (TypeError, ValueError):
        return None
    if bid_f <= 0 or ask_f < bid_f:
        return None
    mid = (bid_f + ask_f) / 2.0
    if max_spread_pct is not None and mid > 0 and (ask_f - bid_f) / mid * 100.0 > max_spread_pct:
        return None
    return mid
