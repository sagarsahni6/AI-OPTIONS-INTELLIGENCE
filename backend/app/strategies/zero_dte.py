"""Tuesday 0DTE Playbook: defined-risk iron flies/condors, ELM margin, 13:30 cutoff, 15:15 flatten & 0.5% budget."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.payoff import OptionLegSpec, analyze_strategy_payoff
from app.analytics.service import AnalyticsService
from app.backtesting.charges import LegChargeSpec, calculate_round_trip_charges
from app.brokers.angel_one.margin import compute_expiry_day_elm_inr
from app.brokers.base import BrokerAdapter, MarginLegRequest
from app.core.config import get_settings
from app.core.time_utils import IST, NSE_0DTE_ENTRY_CUTOFF, NSE_0DTE_FLATTEN, utc_now
from app.option_chain.gex_v2 import evaluate_gex_v2_outcome_validation
from app.risk.kill_switch import get_or_create_risk_profile

ALLOWED_0DTE_STRUCTURES = frozenset({"IRON_FLY", "IRON_CONDOR", "MAX_PAIN_IRON_FLY", "EXPIRY_ZERO_DTE_DECAY"})


def zero_dte_leg_price(cell: dict[str, Any] | None, side: str) -> Decimal | None:
    """Executable price for a 0DTE leg, or None when no honest quote exists.

    SELL legs price at bid, BUY legs at ask; LTP is the last resort and
    must be positive. No fabricated premium (M8): a leg without a usable
    price makes the whole structure unavailable.
    """
    if not isinstance(cell, dict):
        return None
    raw = cell.get("bid_price") if side == "SELL" else cell.get("ask_price")
    if raw is None:
        raw = cell.get("ltp")
    if raw is None:
        return None
    try:
        px = Decimal(str(raw))
    except Exception:  # noqa: BLE001 - malformed quote is unusable, not fatal
        return None
    return px if px > Decimal("0") else None


def zero_dte_round_trip_charges(
    legs: list[tuple[str, str, Decimal, Decimal, int]], *, spot: Decimal
) -> Decimal:
    """Round-trip charges for 0DTE legs incl. exercise STT (M8/H1).

    legs: (option_type, side, strike, price, quantity) per leg.
    """
    specs = [
        LegChargeSpec(
            side=side,
            entry_price=px,
            quantity=qty,
            option_type=opt_t,
            strike_price=strike,
            spot_price=spot,
            hold_to_expiry=True,
        )
        for opt_t, side, strike, px, qty in legs
    ]
    return calculate_round_trip_charges(specs).total_charges_inr


async def build_tuesday_zero_dte_playbook(
    db: AsyncSession,
    broker: BrokerAdapter,
    *,
    underlying: str = "NIFTY",
    user_id: Any = None,
    structure_preference: str = "IRON_FLY",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Build scrip-master-driven 0DTE defined-risk iron fly/condor playbook with ELM & gamma/theta metrics."""
    settings = get_settings()
    u_key = underlying.strip().upper()
    pref = structure_preference.strip().upper()
    if pref not in ALLOWED_0DTE_STRUCTURES:
        pref = "IRON_FLY"

    analytics = AnalyticsService(broker)
    chain = await analytics.get_enriched_option_chain(db, u_key)
    exp_dt = date.fromisoformat(str(chain["expiry_date"])[:10])
    now = now_utc or utc_now()
    now_ist = now.astimezone(IST)
    today_ist = now_ist.date()
    dte_days = (exp_dt - today_ist).days
    is_0dte_today = dte_days == 0
    is_tuesday_expiry = exp_dt.weekday() == 1
    entry_cutoff_passed = is_0dte_today and now_ist.time() > NSE_0DTE_ENTRY_CUTOFF

    gex_val = await evaluate_gex_v2_outcome_validation(db, underlying_name=u_key)
    gex_v2 = chain.get("gex_v2") or {}
    use_gex_strikes = bool(gex_val.get("may_gate_trades"))
    gex_inputs = gex_v2.get("zero_dte_strike_inputs") or {}

    strikes = sorted(chain.get("strikes") or [], key=lambda r: Decimal(str(r["strike_price"])))
    atm_strike = Decimal(str(chain["atm_strike"]))
    spot = Decimal(str(chain["spot_price"]))
    lot_size = int(
        next(
            (
                (r.get("CE") or r.get("PE") or {}).get("lot_size")
                for r in strikes
                if (r.get("CE") or r.get("PE") or {}).get("lot_size")
            ),
            65,
        )
        or 65
    )
    mid_idx = min(
        range(len(strikes)),
        key=lambda idx: abs(Decimal(str(strikes[idx]["strike_price"])) - atm_strike),
        default=0,
    )

    legs_out: list[dict[str, Any]] = []
    payoff_specs: list[OptionLegSpec] = []
    margin_reqs: list[MarginLegRequest] = []
    charge_legs: list[tuple[str, str, Decimal, Decimal, int]] = []
    quote_unavailable = False
    net_gamma_trade = 0.0
    net_theta_trade = 0.0

    if len(strikes) >= 5:
        if pref in {"IRON_FLY", "MAX_PAIN_IRON_FLY"}:
            center_k = (
                Decimal(str(gex_inputs["iron_fly_center_strike"]))
                if use_gex_strikes and gex_inputs.get("iron_fly_center_strike")
                else atm_strike
            )
            c_idx = min(
                range(len(strikes)),
                key=lambda i: abs(Decimal(str(strikes[i]["strike_price"])) - center_k),
            )
            short_ce_idx = c_idx
            short_pe_idx = c_idx
            long_ce_idx = min(len(strikes) - 1, c_idx + 2)
            long_pe_idx = max(0, c_idx - 2)
        else:
            short_ce_idx = min(len(strikes) - 2, mid_idx + 1)
            short_pe_idx = max(1, mid_idx - 1)
            long_ce_idx = min(len(strikes) - 1, short_ce_idx + 2)
            long_pe_idx = max(0, short_pe_idx - 2)

        spec_plan = [
            (strikes[short_ce_idx].get("CE"), "CE", "SELL", Decimal(str(strikes[short_ce_idx]["strike_price"]))),
            (strikes[short_pe_idx].get("PE"), "PE", "SELL", Decimal(str(strikes[short_pe_idx]["strike_price"]))),
            (strikes[long_ce_idx].get("CE"), "CE", "BUY", Decimal(str(strikes[long_ce_idx]["strike_price"]))),
            (strikes[long_pe_idx].get("PE"), "PE", "BUY", Decimal(str(strikes[long_pe_idx]["strike_price"]))),
        ]
        for cell, opt_t, side, strike_dec in spec_plan:
            px = zero_dte_leg_price(cell if isinstance(cell, dict) else None, side)
            if px is None:
                quote_unavailable = True
                continue
            qty = lot_size
            sign = 1.0 if side == "BUY" else -1.0
            net_gamma_trade += sign * float(cell.get("gamma") or 0.0) * qty
            net_theta_trade += sign * float(cell.get("theta") or 0.0) * qty
            charge_legs.append((opt_t, side, strike_dec, px, qty))
            legs_out.append(
                {
                    "trading_symbol": str(cell.get("trading_symbol") or ""),
                    "option_type": opt_t,
                    "side": side,
                    "strike_price": str(strike_dec),
                    "quantity": qty,
                    "price": str(px),
                    "delta": str(cell.get("delta") or "0"),
                    "gamma": str(cell.get("gamma") or "0"),
                    "theta_per_day": str(cell.get("theta") or "0"),
                }
            )
            payoff_specs.append(
                OptionLegSpec(option_type=opt_t, side=side, strike=strike_dec, premium=px, quantity=qty)
            )
            margin_reqs.append(
                MarginLegRequest(
                    exchange="BFO" if u_key == "SENSEX" else "NFO",
                    token=str(cell.get("token") or "1"),
                    trading_symbol=str(cell.get("trading_symbol") or ""),
                    side=side,
                    quantity=qty,
                    price=px,
                    underlying_name=u_key,
                    option_type=opt_t,
                    expiry_date=exp_dt,
                    strike_price=strike_dec,
                    spot_price=spot,
                )
            )

    # Round-trip charges incl. exercise STT flow into max loss and the
    # 0.5% budget check (M8): the budget is on true cost, not entry only.
    charges_total = zero_dte_round_trip_charges(charge_legs, spot=spot) if charge_legs else Decimal("0.00")
    payoff = (
        analyze_strategy_payoff(payoff_specs, estimated_charges_inr=charges_total)
        if len(payoff_specs) == 4 and not quote_unavailable
        else None
    )
    margin_est = await broker.get_margin(margin_reqs) if margin_reqs else None
    elm_on_expiry = compute_expiry_day_elm_inr(margin_reqs, today_ist=exp_dt) if margin_reqs else Decimal("0.00")

    capital_inr = settings.initial_capital_inr
    if user_id is not None:
        profile = await get_or_create_risk_profile(db, user_id)
        capital_inr = profile.capital_inr
    budget_0dte = (capital_inr * settings.zero_dte_risk_budget_pct / Decimal("100")).quantize(Decimal("0.01"))
    max_loss_raw = payoff.max_loss_inr if payoff else None
    max_loss_1l = max_loss_raw if max_loss_raw is not None else Decimal("0.00")
    within_budget = bool(payoff and payoff.is_defined_risk and max_loss_raw is not None and max_loss_raw <= budget_0dte)

    blockers: list[str] = []
    if quote_unavailable:
        blockers.append("0DTE_QUOTE_UNAVAILABLE")
    if not is_0dte_today:
        blockers.append(f"NEXT_EXPIRY_IS_{dte_days}_DTE_NOT_0DTE_TODAY")
    if entry_cutoff_passed:
        blockers.append(f"AFTER_0DTE_1330_IST_CUTOFF ({NSE_0DTE_ENTRY_CUTOFF.strftime('%H:%M')})")
    if payoff is not None and not payoff.is_defined_risk:
        blockers.append("0DTE_REQUIRES_DEFINED_RISK_IRON_FLY_OR_CONDOR")
    if not within_budget:
        blockers.append(f"0DTE_MAX_LOSS_{max_loss_1l}_EXCEEDS_0.5PCT_BUDGET_{budget_0dte}")

    return {
        "module": "TUESDAY_0DTE_PLAYBOOK",
        "profit_term": "FREQUENCY_AND_BLOW_UPS",
        "underlying_name": u_key,
        "expiry_date": exp_dt.isoformat(),
        "is_tuesday_expiry": is_tuesday_expiry,
        "is_0dte_today": is_0dte_today,
        "dte_days": dte_days,
        "entry_cutoff_ist": NSE_0DTE_ENTRY_CUTOFF.strftime("%H:%M"),
        "flatten_deadline_ist": NSE_0DTE_FLATTEN.strftime("%H:%M"),
        "entry_window_open": is_0dte_today and not entry_cutoff_passed,
        "structure_mode": pref,
        "defined_risk_only": True,
        "gex_v2_strike_selection_used": use_gex_strikes,
        "gex_v2_regime": gex_v2.get("dealer_regime"),
        "legs": legs_out,
        "max_loss_per_lot_inr": str(max_loss_1l),
        "max_profit_per_lot_inr": (
            str(payoff.max_profit_inr) if (payoff and payoff.max_profit_inr is not None) else None
        ),
        "zero_dte_budget_pct": str(settings.zero_dte_risk_budget_pct),
        "zero_dte_budget_inr": str(budget_0dte),
        "within_0dte_budget": within_budget,
        "elm_margin_inr": str(elm_on_expiry),
        "estimated_total_margin_inr": str(margin_est.total_margin_inr) if margin_est else "0.00",
        "per_trade_greeks": {
            "net_gamma": round(net_gamma_trade, 6),
            "net_theta_per_day_inr": round(net_theta_trade, 2),
            "theta_to_gamma_ratio": round(abs(net_theta_trade) / max(1e-6, abs(net_gamma_trade)), 2),
        },
        "blockers": blockers,
        "ready_for_0dte_entry": len(blockers) == 0,
    }
