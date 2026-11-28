from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from app.greeks.bsm import compute_option_greeks, time_to_expiry_years
from app.volatility.metrics import compute_expected_move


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


def enrich_option_chain(raw_chain: dict[str, Any]) -> dict[str, Any]:
    """Attach BSM Greeks, IV, liquidity scores, max pain, and 1-SD expected move to raw option chain."""
    spot = Decimal(str(raw_chain["spot_price"]))
    expiry_dt: date = raw_chain["expiry_date"]
    strikes = raw_chain.get("strikes") or []
    atm_strike = Decimal(str(raw_chain["atm_strike"]))

    atm_ivs: list[Decimal] = []
    highest_call_oi: tuple[int, str | None] = (-1, None)
    highest_put_oi: tuple[int, str | None] = (-1, None)
    enriched_strikes: list[dict[str, Any]] = []

    for row in strikes:
        strike = Decimal(str(row["strike_price"]))
        new_row: dict[str, Any] = {
            "strike_price": str(strike),
            "is_atm": strike == atm_strike,
            "CE": None,
            "PE": None,
        }
        for opt_type in ("CE", "PE"):
            leg = row.get(opt_type)
            if not leg:
                continue
            ltp = Decimal(str(leg["ltp"]))
            bid = Decimal(str(leg["bid_price"])) if leg.get("bid_price") is not None else None
            ask = Decimal(str(leg["ask_price"])) if leg.get("ask_price") is not None else None
            mid = ((bid + ask) / Decimal("2")) if (bid is not None and ask is not None) else ltp

            greeks = compute_option_greeks(
                spot_price=spot,
                strike_price=strike,
                expiry_date=expiry_dt,
                option_type=opt_type,
                market_price=mid,
            )
            liq_score, liq_warnings = score_contract_liquidity(
                bid_price=bid,
                ask_price=ask,
                volume=int(leg.get("volume") or 0),
                open_interest=int(leg.get("open_interest") or 0),
            )
            combined_warnings = list(dict.fromkeys([*(leg.get("warnings") or []), *liq_warnings]))

            if strike == atm_strike and greeks.implied_volatility is not None:
                atm_ivs.append(greeks.implied_volatility)

            oi = int(leg.get("open_interest") or 0)
            if opt_type == "CE" and oi > highest_call_oi[0]:
                highest_call_oi = (oi, str(strike))
            if opt_type == "PE" and oi > highest_put_oi[0]:
                highest_put_oi = (oi, str(strike))

            new_row[opt_type] = {
                **leg,
                "ltp": str(ltp),
                "bid_price": str(bid) if bid is not None else None,
                "ask_price": str(ask) if ask is not None else None,
                "spread_pct": str(leg["spread_pct"]) if leg.get("spread_pct") is not None else None,
                "iv": str(greeks.implied_volatility) if greeks.implied_volatility is not None else None,
                "iv_status": greeks.iv_status,
                "delta": str(greeks.delta),
                "gamma": str(greeks.gamma),
                "theta": str(greeks.theta_per_day),
                "vega": str(greeks.vega_per_1pct),
                "liquidity_score": str(liq_score),
                "warnings": combined_warnings,
            }
        enriched_strikes.append(new_row)

    atm_iv = (sum(atm_ivs) / Decimal(len(atm_ivs))).quantize(Decimal("0.01")) if atm_ivs else None
    t_years = time_to_expiry_years(expiry_dt)
    exp_move_pts, exp_move_pct = compute_expected_move(spot_price=spot, atm_iv_pct=atm_iv, time_to_expiry_years=t_years)
    max_pain = calculate_max_pain_strike(strikes)

    return {
        "underlying_name": raw_chain["underlying_name"],
        "expiry_date": expiry_dt.isoformat(),
        "available_expiries": [e.isoformat() for e in raw_chain.get("available_expiries", [])],
        "spot_price": str(spot),
        "atm_strike": str(atm_strike),
        "pcr_oi": str(raw_chain["pcr_oi"]) if raw_chain.get("pcr_oi") is not None else None,
        "pcr_volume": str(raw_chain["pcr_volume"]) if raw_chain.get("pcr_volume") is not None else None,
        "atm_iv": str(atm_iv) if atm_iv is not None else None,
        "expected_move_points": str(exp_move_pts) if exp_move_pts is not None else None,
        "expected_move_pct": str(exp_move_pct) if exp_move_pct is not None else None,
        "max_pain_strike": str(max_pain) if max_pain is not None else None,
        "oi_resistance_strike": highest_call_oi[1],
        "oi_support_strike": highest_put_oi[1],
        "snapshot_ts_utc": raw_chain["snapshot_ts_utc"].isoformat(),
        "provenance": raw_chain["provenance"],
        "strikes": enriched_strikes,
    }
