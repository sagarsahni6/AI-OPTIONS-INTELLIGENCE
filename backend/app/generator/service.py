"""POP Strategy Generator service (Track B: API + DB + orchestration).

Generation is research-only: it evaluates defined-risk structures against
a fresh option chain, persists runs/candidates, and records every
evaluation in the shadow ledger for counterfactual settlement. The only
trading-adjacent path is ``send_to_paper``, which creates a standard
TradeProposal through ProposalApprovalService — never a direct order.

Engine maths (structures / POP / solver / scenarios / calibration) live in
Track A modules and are imported lazily so this module stays importable
while those land.
"""

from __future__ import annotations

import asyncio
import time as _time_mod
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.payoff import OptionLegSpec
from app.analytics.service import AnalyticsService
from app.audit.service import record_audit_log
from app.brokers.base import BrokerCandle, MarginLegRequest
from app.brokers.factory import get_broker_adapter
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, SafetyViolationError
from app.core.logging import get_logger
from app.core.market_session import get_nse_market_status
from app.core.time_utils import to_ist, to_utc, utc_now
from app.execution.approval_service import ProposalApprovalService
from app.generator.explain import deterministic_summary, nim_explanation
from app.generator.schemas import KNOWN_FAMILIES, GenerateRequest
from app.market_data.recorder import is_nse_market_hours
from app.models.generator import GeneratorCandidate, GeneratorRun, PopCalibrationState
from app.models.market import Instrument, InstrumentExpiry, MarketCandle, OptionChainSnapshot
from app.models.paper import PaperAccount, PaperPosition
from app.models.shadow import ShadowCandidate
from app.models.strategy import StrategyCandidate
from app.models.trading import Position
from app.regimes.lab import get_current_regime_lab
from app.risk.kill_switch import get_or_create_risk_profile
from app.risk.profit_gates import is_small_account_profile
from app.shadow.service import record_generated_candidates
from app.strategies.registry import STRATEGY_BY_CODE, sync_strategy_catalog
from app.volatility.metrics import compute_historical_volatility

logger = get_logger(__name__)

STALE_CHAIN_MAX_AGE_SECONDS = 180
MIN_OPEN_INTEREST = 1000
MIN_VOLUME = 100
MIN_LIQUIDITY_SCORE = Decimal("35")
MAX_SPREAD_CAP_PCT = Decimal("2.50")
TOP_CANDIDATES = 24
MAX_TEMPLATES = 400
MAX_MULTI_EXPIRIES = 3
MULTI_EXPIRY_TEMPLATES_PER_EXPIRY = 250
MARGIN_FETCH_LIMIT_MOCK = 6
MARGIN_FETCH_LIMIT_LIVE = 3
MARGIN_TIMEOUT_SECONDS = 2.5

PRESETS: dict[str, dict[str, Any]] = {
    "SAGAR_50K": {
        "label": "Sagar 50k",
        "description": "₹50,000 capital, max loss 3%, profit target 8%, POP target 30%.",
        "capital_inr": Decimal("50000"),
        "max_loss_pct": Decimal("3"),
        "profit_target_pct": Decimal("8"),
        "pop_target_pct": Decimal("30"),
        "stability_weighted": False,
    },
    "SAGAR_10L": {
        "label": "Sagar 10L",
        "description": "₹10,00,000 capital, max loss 3%, profit target 8%, POP target 30%.",
        "capital_inr": Decimal("1000000"),
        "max_loss_pct": Decimal("3"),
        "profit_target_pct": Decimal("8"),
        "pop_target_pct": Decimal("30"),
        "stability_weighted": False,
    },
    "HIGH_POP_INCOME": {
        "label": "High POP income",
        "description": "POP target 80%, max loss 2%, capital from risk profile.",
        "capital_inr": None,
        "max_loss_pct": Decimal("2"),
        "profit_target_pct": None,
        "pop_target_pct": Decimal("80"),
        "stability_weighted": False,
    },
    "EXPIRY_DAY": {
        "label": "Expiry day",
        "description": "Nearest expiry, POP target 35%, stability-weighted ranking.",
        "capital_inr": None,
        "max_loss_pct": None,
        "profit_target_pct": None,
        "pop_target_pct": Decimal("35"),
        "stability_weighted": True,
    },
}


# --------------------------------------------------------------------- utils


def _dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _money_str(value: Any) -> str | None:
    dec = _dec(value)
    if dec is None:
        return None
    return str(dec.quantize(Decimal("0.01")))


def _num(value: Any, places: str = "0.01") -> float | None:
    dec = _dec(value)
    if dec is None:
        return None
    return float(dec.quantize(Decimal(places)))


def _jsonable(value: Any) -> Any:
    """Deep-convert Decimals/dates to JSON-safe values (Decimal -> float)."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


_MONEY_KEYS = {
    "pnl_inr",
    "expiry_pnl_inr",
    "est_cost_inr",
    "new_max_loss_inr",
    "exit_cost_inr",
    "cost_inr",
    "max_loss_inr",
    "max_profit_inr",
}


def _moneyify(value: Any) -> Any:
    """Convert known money fields to strings inside Track A dict payloads."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if str(key) in _MONEY_KEYS and _dec(item) is not None:
                out[str(key)] = _money_str(item)
            else:
                out[str(key)] = _moneyify(item)
        return out
    if isinstance(value, list):
        return [_moneyify(v) for v in value]
    return _jsonable(value)


def _parse_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return to_utc(value)
    try:
        return to_utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except ValueError:
        return None


def list_presets() -> dict[str, Any]:
    return {
        "presets": [
            {
                "code": code,
                "label": preset["label"],
                "description": preset["description"],
                "constraints": {
                    "capital_inr": _money_str(preset["capital_inr"]),
                    "max_loss_pct": _num(preset["max_loss_pct"]),
                    "profit_target_pct": _num(preset["profit_target_pct"]),
                    "pop_target_pct": _num(preset["pop_target_pct"]),
                    "stability_weighted": bool(preset["stability_weighted"]),
                    "expiry": "NEAREST" if code == "EXPIRY_DAY" else None,
                },
            }
            for code, preset in PRESETS.items()
        ]
    }


# --------------------------------------------------------------- constraints


def _resolve_constraints(request: GenerateRequest, profile: Any) -> dict[str, Any]:
    settings = get_settings()
    preset_code = request.preset.strip().upper() if request.preset else None
    preset: dict[str, Any] = {}
    if preset_code:
        if preset_code not in PRESETS:
            raise SafetyViolationError(f"Unknown preset '{preset_code}'", code="INVALID_PRESET")
        preset = PRESETS[preset_code]

    families: set[str] | None = None
    if request.families:
        families = {str(f).strip().upper() for f in request.families if str(f).strip()}
        unknown = families - KNOWN_FAMILIES
        if unknown:
            raise SafetyViolationError(
                f"Unknown structure families: {', '.join(sorted(unknown))}", code="INVALID_FAMILY"
            )

    pop_target = request.pop_target_pct or preset.get("pop_target_pct") or Decimal("30")
    profit_target = (
        request.profit_target_pct if request.profit_target_pct is not None else preset.get("profit_target_pct")
    )
    max_loss = request.max_loss_pct if request.max_loss_pct is not None else preset.get("max_loss_pct")
    capital = request.capital_inr or preset.get("capital_inr") or profile.capital_inr
    capital = _dec(capital) or Decimal("50000")

    risk_pct = _dec(profile.risk_per_trade_pct) or Decimal("0")
    tier_budget = (capital * risk_pct / Decimal("100")).quantize(Decimal("0.01"))
    if is_small_account_profile(profile) and capital < settings.small_account_capital_threshold_inr:
        ev_ratio = settings.small_account_expectancy_ratio
    else:
        ev_ratio = settings.min_expectancy_to_max_loss_ratio

    w_min = request.wing_width_min_steps
    w_max = request.wing_width_max_steps
    if w_min is not None and w_max is not None and w_min > w_max:
        raise SafetyViolationError(
            "wing_width_min_steps cannot exceed wing_width_max_steps",
            code="INVALID_WING_WIDTH",
        )

    return {
        "preset": preset_code,
        "pop_target_pct": pop_target,
        "profit_target_pct": profit_target,
        "max_loss_pct": max_loss,
        "capital_inr": capital,
        "risk_per_trade_pct": risk_pct,
        "ev_ratio_required": ev_ratio,
        "cost_ratio_max": settings.cost_coverage_max_ratio,
        "tier_risk_budget_inr": tier_budget,
        "families": families,
        "direction": request.direction,
        "payoff_type": request.payoff_type,
        "horizon": request.horizon,
        "expiry_mode": request.expiry_mode,
        "wing_width_min_steps": w_min,
        "wing_width_max_steps": w_max,
        "include_near_misses": bool(request.include_near_misses),
        "stability_weighted": bool(preset.get("stability_weighted")),
        "expiry_date": request.expiry_date,
        "source": request.source,
    }


def _constraints_payload(resolved: dict[str, Any]) -> dict[str, Any]:
    return {
        "preset": resolved["preset"],
        "pop_target_pct": _num(resolved["pop_target_pct"]),
        "profit_target_pct": _num(resolved["profit_target_pct"]),
        "max_loss_pct": _num(resolved["max_loss_pct"]),
        "capital_inr": _money_str(resolved["capital_inr"]),
        "ev_ratio_required": _num(resolved["ev_ratio_required"], "0.0001"),
        "cost_ratio_max": _num(resolved["cost_ratio_max"], "0.0001"),
        "tier_risk_budget_inr": _money_str(resolved["tier_risk_budget_inr"]),
        "families": sorted(resolved["families"]) if resolved["families"] else None,
        "direction": resolved.get("direction", "ALL"),
        "payoff_type": resolved.get("payoff_type", "ALL"),
        "horizon": resolved.get("horizon", "AUTO"),
        "expiry_mode": resolved.get("expiry_mode", "SINGLE"),
        "wing_width_min_steps": resolved.get("wing_width_min_steps"),
        "wing_width_max_steps": resolved.get("wing_width_max_steps"),
        "include_near_misses": bool(resolved.get("include_near_misses", True)),
        "stability_weighted": bool(resolved["stability_weighted"]),
        "source": resolved["source"],
    }


# -------------------------------------------------------------------- chains


async def _persist_failed_run(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    underlying: str,
    resolved: dict[str, Any],
    status: str,
    reason: str,
    chain_ts: datetime | None = None,
    provenance: str | None = None,
    spot: Decimal | None = None,
    expiry: date | None = None,
) -> GeneratorRun:
    run = GeneratorRun(
        user_id=user_id,
        underlying_name=underlying,
        expiry_date=expiry,
        run_type=resolved["source"],
        preset=resolved["preset"],
        constraints={
            "resolved": _constraints_payload(resolved),
            "context": {"refusal_reason": reason},
        },
        chain_snapshot_ts=chain_ts,
        chain_provenance=provenance,
        spot_price=spot,
        status=status,
        feasibility={
            "feasible": False,
            "binding_constraint": None,
            "explanation": reason,
            "nearest_candidate_id": None,
        },
        pareto=[],
        calibration={},
        evaluated_count=0,
        actionable_count=0,
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return run


async def _active_expiries(db: AsyncSession, underlying: str, *, limit: int = 8) -> list[date]:
    today_ist = to_ist(utc_now()).date()
    rows = (
        await db.scalars(
            select(InstrumentExpiry.expiry_date)
            .where(
                InstrumentExpiry.underlying_name == underlying,
                InstrumentExpiry.instrument_type.in_(["OPTIDX", "OPTSTK"]),
                InstrumentExpiry.is_active.is_(True),
                InstrumentExpiry.expiry_date >= today_ist,
            )
            .order_by(InstrumentExpiry.expiry_date.asc())
        )
    ).all()
    return sorted(set(rows))[:limit]


def _pick_multi_expiries(active: list[date]) -> list[date]:
    """Select nearest weekly, next weekly, and nearest monthly (deduped, <=3)."""
    if len(active) <= MAX_MULTI_EXPIRIES:
        return list(active)
    selected: list[date] = [active[0], active[1]]
    first_month = (active[0].year, active[0].month)
    same_month = [d for d in active if (d.year, d.month) == first_month]
    monthly = same_month[-1] if same_month else active[2]
    if monthly not in selected:
        selected.append(monthly)
    elif len(active) > 2 and active[2] not in selected:
        selected.append(active[2])
    return sorted(set(selected))[:MAX_MULTI_EXPIRIES]


async def _load_live_chain(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    underlying: str,
    resolved: dict[str, Any],
    expiry_override: date | None = None,
) -> dict[str, Any]:
    broker = get_broker_adapter()
    chain = await AnalyticsService(broker).get_enriched_option_chain(
        db, underlying, expiry_date=expiry_override or resolved["expiry_date"]
    )
    snapshot_ts = _parse_ts(chain.get("snapshot_ts_utc"))
    provenance = str(chain.get("provenance") or "UNKNOWN")
    spot = _dec(chain.get("spot_price"))
    expiry_raw = chain.get("expiry_date")
    expiry = expiry_raw if isinstance(expiry_raw, date) else None
    if expiry is None and expiry_raw:
        try:
            expiry = date.fromisoformat(str(expiry_raw)[:10])
        except ValueError:
            expiry = None

    refusal: str | None = None
    snapshot_iso = snapshot_ts.isoformat() if snapshot_ts is not None else "unknown"
    if provenance == "STALE":
        refusal = f"Option chain provenance is STALE (snapshot {snapshot_iso}); generation refused."
    elif snapshot_ts is None:
        refusal = "Option chain has no snapshot timestamp; generation refused."
    elif (utc_now() - snapshot_ts).total_seconds() > STALE_CHAIN_MAX_AGE_SECONDS:
        refusal = (
            f"Option chain snapshot {snapshot_iso} is older than "
            f"{STALE_CHAIN_MAX_AGE_SECONDS} seconds; generation refused."
        )
    elif not is_nse_market_hours():
        refusal = f"NSE market is closed (chain snapshot {snapshot_iso}); live generation refused."
    if refusal is not None:
        run = await _persist_failed_run(
            db,
            user_id=user_id,
            underlying=underlying,
            resolved=resolved,
            status="REFUSED_STALE",
            reason=refusal,
            chain_ts=snapshot_ts,
            provenance=provenance,
            spot=spot,
            expiry=expiry,
        )
        raise SafetyViolationError(refusal, code="STALE_CHAIN", details={"run_id": str(run.id)})
    return chain


async def _load_recorded_chain(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    underlying: str,
    resolved: dict[str, Any],
    snapshot_ts: datetime | None,
    expiry_override: date | None = None,
) -> dict[str, Any]:
    cutoff = to_utc(snapshot_ts) if snapshot_ts is not None else utc_now()
    stmt = (
        select(OptionChainSnapshot)
        .where(
            OptionChainSnapshot.underlying_name == underlying,
            OptionChainSnapshot.snapshot_ts <= cutoff,
        )
        .order_by(desc(OptionChainSnapshot.snapshot_ts))
        .limit(1)
    )
    target_expiry = expiry_override or resolved["expiry_date"]
    if target_expiry is not None:
        stmt = stmt.where(OptionChainSnapshot.expiry_date == target_expiry)
    snap = await db.scalar(stmt)
    if snap is None:
        reason = f"No recorded option chain snapshot for {underlying} at or before the requested time."
        run = await _persist_failed_run(
            db,
            user_id=user_id,
            underlying=underlying,
            resolved=resolved,
            status="FAILED",
            reason=reason,
        )
        raise SafetyViolationError(reason, code="NO_RECORDED_CHAIN", details={"run_id": str(run.id)})
    payload = snap.chain_payload if isinstance(snap.chain_payload, dict) else {}
    wrapper: dict[str, Any] = {
        "underlying_name": snap.underlying_name,
        "expiry_date": snap.expiry_date.isoformat(),
        "spot_price": str(snap.spot_price),
        "atm_strike": str(snap.atm_strike),
        "snapshot_ts_utc": to_utc(snap.snapshot_ts).isoformat(),
        "provenance": snap.provenance,
        "strikes": payload.get("strikes") or [],
    }
    for key in ("max_pain_strike", "atm_iv", "synthetic_forward_price", "forward_source"):
        if payload.get(key) is not None:
            wrapper[key] = payload[key]
    return wrapper


# -------------------------------------------------------------- market inputs


async def _realized_vol_pct(db: AsyncSession, underlying: str) -> float | None:
    """HV20 from MarketCandle 1D closes; None when history is too thin."""
    spot_inst = await db.scalar(
        select(Instrument)
        .where(
            Instrument.underlying_name == underlying,
            Instrument.instrument_type.in_(["INDEX", "EQ"]),
            Instrument.is_active.is_(True),
        )
        .order_by(Instrument.exchange)
        .limit(1)
    )
    if spot_inst is None:
        return None
    rows = (
        await db.scalars(
            select(MarketCandle)
            .where(MarketCandle.instrument_id == spot_inst.id, MarketCandle.timeframe == "1D")
            .order_by(desc(MarketCandle.candle_ts))
            .limit(40)
        )
    ).all()
    if len(rows) < 10:
        return None
    candles = [
        BrokerCandle(
            candle_ts_utc=to_utc(row.candle_ts),
            open_price=row.open_price,
            high_price=row.high_price,
            low_price=row.low_price,
            close_price=row.close_price,
            volume=int(row.volume or 0),
        )
        for row in reversed(rows)
    ]
    window = min(20, len(candles) - 1)
    if window < 2:
        return None
    hv = compute_historical_volatility(candles, window=window, timeframe="1D")
    return float(hv) if hv is not None and hv > Decimal("0") else None


async def _regime_context(db: AsyncSession, underlying: str) -> dict[str, Any]:
    try:
        result = await get_current_regime_lab(db, underlying=underlying)
    except Exception as exc:  # regime is an input, never a blocker
        logger.warning("popgen_regime_unavailable", underlying=underlying, error=str(exc))
        return {
            "lab_regime": "INSUFFICIENT_DATA",
            "platform_regime": "INSUFFICIENT_DATA",
            "probabilities": None,
            "calibrated": False,
        }
    probs_raw = result.get("probabilities") or {}
    probabilities: dict[str, float] | None = None
    if result.get("status") != "INSUFFICIENT_DATA" and probs_raw and all(v is not None for v in probs_raw.values()):
        probabilities = {str(k): float(v) for k, v in probs_raw.items()}
    return {
        "lab_regime": str(result.get("lab_regime") or "INSUFFICIENT_DATA"),
        "platform_regime": str(result.get("platform_regime") or "INSUFFICIENT_DATA"),
        "probabilities": probabilities,
        "calibrated": bool(result.get("calibrated", False)),
    }


def _symbol_option_type(symbol: str) -> str | None:
    sym = (symbol or "").upper()
    if sym.endswith("CE"):
        return "CE"
    if sym.endswith("PE"):
        return "PE"
    return None


def _delta_sign(legs: list[tuple[str, str, int]]) -> int:
    """Approximate net delta sign from (side, option_type, ratio) legs."""
    total = 0
    for side, option_type, ratio in legs:
        side_sign = 1 if str(side).upper() == "BUY" else -1
        type_sign = 1 if str(option_type).upper() == "CE" else -1
        total += side_sign * type_sign * max(1, int(ratio))
    return (total > 0) - (total < 0)


async def _paper_book_state(db: AsyncSession, user_id: uuid.UUID) -> dict[str, Any]:
    account = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user_id))
    if account is None:
        return {"open_positions": 0, "heat_before_inr": Decimal("0"), "basket_delta_signs": {}}
    positions = (
        await db.scalars(
            select(PaperPosition).where(
                PaperPosition.paper_account_id == account.id,
                PaperPosition.status == "OPEN",
            )
        )
    ).all()
    baskets: dict[str, list[PaperPosition]] = {}
    for pos in positions:
        key = str(pos.basket_id) if pos.basket_id else str(pos.id)
        baskets.setdefault(key, []).append(pos)
    heat = Decimal("0")
    signs: dict[str, set[int]] = {}
    for rows in baskets.values():
        basket_loss = next((r.basket_stop_loss_inr for r in rows if r.basket_stop_loss_inr is not None), None)
        if basket_loss is not None:
            heat += _dec(basket_loss) or Decimal("0")
        else:
            heat += sum((_dec(r.reserved_margin_inr) or Decimal("0") for r in rows), Decimal("0"))
        underlying = str(rows[0].underlying_name or "").upper()
        legs = [
            (
                str(r.side),
                _symbol_option_type(r.trading_symbol) or "CE",
                max(1, abs(int(r.quantity)) // max(1, int(r.lot_size or 1))),
            )
            for r in rows
        ]
        sign = _delta_sign(legs)
        if underlying and sign != 0:
            signs.setdefault(underlying, set()).add(sign)
    return {"open_positions": len(baskets), "heat_before_inr": heat, "basket_delta_signs": signs}


async def _live_book_state(db: AsyncSession, user_id: uuid.UUID) -> dict[str, Any]:
    positions = (
        await db.scalars(
            select(Position).where(
                Position.user_id == user_id,
                Position.status == "OPEN",
            )
        )
    ).all()
    baskets: dict[str, list[Position]] = {}
    for pos in positions:
        key = str(pos.basket_id) if pos.basket_id else str(pos.id)
        baskets.setdefault(key, []).append(pos)
    heat = Decimal("0")
    signs: dict[str, set[int]] = {}
    for rows in baskets.values():
        for r in rows:
            entry = _dec(r.average_entry_price) or Decimal("0")
            sl = _dec(r.stop_loss_price) or Decimal("0")
            qty = abs(int(r.quantity or 0))
            if sl > Decimal("0") and entry > Decimal("0"):
                heat += abs(entry - sl) * Decimal(qty)
            else:
                heat += entry * Decimal(qty)
        underlying = str(rows[0].underlying_name or "").upper()
        legs = [
            (str(r.side), _symbol_option_type(r.trading_symbol) or "CE", max(1, abs(int(r.quantity or 0))))
            for r in rows
        ]
        sign = _delta_sign(legs)
        if underlying and sign != 0:
            signs.setdefault(underlying, set()).add(sign)
    return {"open_positions": len(baskets), "heat_before_inr": heat, "basket_delta_signs": signs}


async def _portfolio_state(db: AsyncSession, user_id: uuid.UUID) -> dict[str, Any]:
    """Mode-aware open risk heat: keeps PAPER and LIVE books strictly separated."""
    paper_book = await _paper_book_state(db, user_id)
    live_book = await _live_book_state(db, user_id)
    active_mode = "LIVE" if get_settings().live_execution_enabled else "PAPER"
    active = live_book if active_mode == "LIVE" else paper_book
    return {
        "execution_mode": active_mode,
        "open_positions": active["open_positions"],
        "heat_before_inr": active["heat_before_inr"],
        "basket_delta_signs": active["basket_delta_signs"],
        "paper": {
            "open_positions": paper_book["open_positions"],
            "heat_before_inr": paper_book["heat_before_inr"],
        },
        "live": {
            "open_positions": live_book["open_positions"],
            "heat_before_inr": live_book["heat_before_inr"],
        },
    }


# ------------------------------------------------------------- eval handling


def _leg_field(detail: dict[str, Any], *names: str) -> Any:
    for name in names:
        if detail.get(name) is not None:
            return detail[name]
    return None


def _normalize_legs(ev: Any, lots: int) -> list[dict[str, Any]]:
    legs: list[dict[str, Any]] = []
    for detail in ev.leg_details or []:
        if not isinstance(detail, dict):
            continue
        ratio = int(_leg_field(detail, "ratio", "lots") or 1)
        lot_size = int(_leg_field(detail, "lot_size") or 1)
        legs.append(
            {
                "trading_symbol": str(_leg_field(detail, "trading_symbol", "symbol") or ""),
                "option_type": str(_leg_field(detail, "option_type", "opt", "opt_type") or "").upper(),
                "side": str(_leg_field(detail, "side") or "").upper(),
                "strike": _money_str(_leg_field(detail, "strike", "strike_price")),
                "ratio": ratio,
                "lots": ratio * max(0, lots),
                "lot_size": lot_size,
                "entry_price": _money_str(_leg_field(detail, "entry_price", "price", "premium")),
                "iv_pct": _num(_leg_field(detail, "iv_pct", "iv", "implied_volatility")),
                "liquidity_score": _num(_leg_field(detail, "liquidity_score", "liquidity")),
            }
        )
    return legs


def _pop_block(ev: Any, calibrated_pop: float | None) -> dict[str, Any]:
    pop = ev.pop
    return {
        "pop_rn_pct": _num(getattr(pop, "pop_rn_pct", None)),
        "pop_physical_pct": _num(getattr(pop, "pop_physical_pct", None)),
        "pop_rank_pct": _num(getattr(pop, "pop_rank_pct", None)),
        "pop_calibrated_pct": _num(calibrated_pop) if calibrated_pop is not None else None,
        "density_method": getattr(pop, "density_method", None),
        "physical_method": getattr(pop, "physical_method", None),
        "mc_pop_pct": _num(getattr(pop, "mc_pop_pct", None)),
        "mc_agreement_pp": _num(getattr(pop, "mc_agreement_pp", None)),
        "pop_iv_plus2_pct": _num(getattr(pop, "pop_iv_plus2_pct", None)),
        "pop_iv_minus2_pct": _num(getattr(pop, "pop_iv_minus2_pct", None)),
        "pop_spot_up_half_pct": _num(getattr(pop, "pop_spot_up_half_pct", None)),
        "pop_spot_down_half_pct": _num(getattr(pop, "pop_spot_down_half_pct", None)),
        "stability_pp": _num(getattr(pop, "stability_pp", None)),
        "managed_pop_pct": _num(getattr(pop, "managed_pop_pct", None)),
        "horizon_used": getattr(pop, "horizon_used", None),
        "holding_minutes_used": getattr(pop, "holding_minutes_used", None),
        "warnings": [str(w) for w in (getattr(pop, "warnings", None) or [])],
    }


def _ev_block(ev: Any, ev_ratio_required: Decimal) -> dict[str, Any]:
    pop = ev.pop
    return {
        "ev_per_lot_inr": _money_str(ev.ev_per_lot_inr),
        "ev_ratio": _num(ev.ev_ratio, "0.0001"),
        "ev_ratio_required": _num(ev_ratio_required, "0.0001"),
        "cost_ratio": _num(ev.cost_ratio, "0.0001"),
        "charges_per_lot_inr": _money_str(ev.charges_per_lot_inr),
        "slippage_per_lot_inr": _money_str(ev.slippage_per_lot_inr),
        "expiry_ev_inr": _money_str(getattr(pop, "expiry_ev_inr", None)),
        "managed_ev_inr": _money_str(getattr(pop, "managed_ev_inr", None)),
        "tp_hit_pct": _num(getattr(pop, "tp_hit_pct", None)),
        "sl_hit_pct": _num(getattr(pop, "sl_hit_pct", None)),
    }


def _payoff_block(ev: Any) -> dict[str, Any]:
    return {
        "net_debit_credit_inr": _money_str(ev.net_debit_credit_inr),
        "max_loss_per_lot_inr": _money_str(ev.max_loss_per_lot_inr),
        "max_profit_per_lot_inr": _money_str(ev.max_profit_per_lot_inr),
        "breakevens": [_money_str(b) for b in (ev.breakevens or [])],
        "reward_to_risk": _num(ev.reward_to_risk, "0.0001"),
    }


def _sizing_block(ev: Any) -> dict[str, Any]:
    return {
        "lots": int(ev.lots),
        "capital_feasible": bool(ev.capital_feasible),
        "max_loss_total_inr": _money_str(ev.max_loss_total_inr),
        "max_profit_total_inr": _money_str(ev.max_profit_total_inr),
        "profit_pct_of_capital": _num(ev.profit_pct_of_capital),
        "loss_pct_of_capital": _num(ev.loss_pct_of_capital),
        "margin_estimate_per_lot_inr": _money_str(ev.margin_estimate_per_lot_inr),
        "margin_is_estimated": bool(ev.margin_is_estimated),
        "min_capital_for_1_lot_inr": _money_str(getattr(ev, "min_capital_for_1_lot_inr", None)),
    }


def _candidate_expiry_from_row(row: GeneratorCandidate, run: GeneratorRun) -> tuple[str | None, int | None]:
    raw_exp = (row.sizing or {}).get("expiry_date") or (
        run.expiry_date.isoformat() if run.expiry_date else None
    )
    if not raw_exp:
        return None, None
    try:
        exp_d = date.fromisoformat(str(raw_exp)[:10])
    except ValueError:
        return str(raw_exp), None
    ref_day = to_ist(run.chain_snapshot_ts).date() if run.chain_snapshot_ts else to_ist(utc_now()).date()
    return exp_d.isoformat(), max(0, (exp_d - ref_day).days)


def _candidate_payload(row: GeneratorCandidate, run: GeneratorRun) -> dict[str, Any]:
    exp_iso, dte = _candidate_expiry_from_row(row, run)
    return {
        "candidate_id": str(row.id),
        "rank": row.rank,
        "label": row.label,
        "family": row.family,
        "catalog_code": row.catalog_code,
        "direction": row.direction,
        "expiry_date": exp_iso,
        "dte": dte,
        "actionable": bool(row.actionable),
        "veto_reasons": list(row.veto_reasons or []),
        "legs": list(row.legs or []),
        "payoff": dict(row.payoff or {}),
        "pop": dict(row.pop or {}),
        "ev": dict(row.ev or {}),
        "sizing": dict(row.sizing or {}),
        "constraint_results": dict(row.constraint_results or {}),
        "score": _num(row.score),
        "score_breakdown": dict(row.score_breakdown or {}),
        "greeks": row.greeks,
        "scenarios": row.scenarios,
        "adjustment": row.adjustment,
        "portfolio_impact": row.portfolio_impact,
        "explanation": row.explanation,
        "action_status": row.action_status,
        "saved": bool(row.saved),
        "proposal_id": str(row.proposal_id) if row.proposal_id else None,
        "pareto": bool(row.pareto),
        "chain_snapshot_ts_utc": to_utc(run.chain_snapshot_ts).isoformat() if run.chain_snapshot_ts else None,
    }


def _run_payload(run: GeneratorRun, candidates: list[GeneratorCandidate]) -> dict[str, Any]:
    stored = run.constraints or {}
    context = stored.get("context") or {}
    ordered = sorted(
        candidates,
        key=lambda r: (r.rank is None, r.rank if r.rank is not None else 0, -float(r.score or 0)),
    )
    payload: dict[str, Any] = {
        "run_id": str(run.id),
        "status": run.status,
        "underlying": run.underlying_name,
        "expiry_date": run.expiry_date.isoformat() if run.expiry_date else None,
        "source": run.run_type,
        "chain": context.get("chain")
        or {
            "snapshot_ts_utc": to_utc(run.chain_snapshot_ts).isoformat() if run.chain_snapshot_ts else None,
            "provenance": run.chain_provenance,
            "spot_price": _money_str(run.spot_price),
            "atm_iv_pct": None,
            "density_method": None,
            "svi_fit_ok": False,
        },
        "constraints": stored.get("resolved") or {},
        "feasibility": run.feasibility or {},
        "calibration": run.calibration or {},
        "regime": context.get("regime") or {},
        "portfolio": context.get("portfolio") or {"open_positions": 0, "heat_before_pct": 0.0},
        "candidates": [_candidate_payload(row, run) for row in ordered[:TOP_CANDIDATES]],
        "pareto": list(run.pareto or []),
        "evaluated_count": int(run.evaluated_count),
        "actionable_count": int(run.actionable_count),
        "expiries_scanned": list(
            context.get("expiries_scanned") or ([run.expiry_date.isoformat()] if run.expiry_date else [])
        ),
        "expiry_mode": (stored.get("resolved") or {}).get("expiry_mode", "SINGLE"),
        "horizon": (stored.get("resolved") or {}).get("horizon", "AUTO"),
        "duration_ms": context.get("duration_ms"),
        "generated_at": to_utc(run.created_at).isoformat() if run.created_at else None,
    }
    if run.backtest_report is not None:
        payload["backtest_report"] = run.backtest_report
    return payload


# ------------------------------------------------------------------ generate


async def run_generation(db: AsyncSession, *, user_id: uuid.UUID, request: GenerateRequest) -> dict[str, Any]:
    from app.generator.calibration import apply_calibration
    from app.generator.scenarios import adjustment_plan, greeks_now_and_target, scenario_table
    from app.generator.solver import GeneratorConstraints, evaluate_candidate, rank_and_pareto
    from app.generator.structures import build_chain_view, enumerate_structures, liquid_leg_keys

    t0 = _time_mod.perf_counter()
    underlying = request.underlying.strip().upper()
    profile = await get_or_create_risk_profile(db, user_id)
    resolved = _resolve_constraints(request, profile)
    capital: Decimal = resolved["capital_inr"]

    # Determine target expiries (SINGLE vs MULTI up to 3 active expiries).
    target_expiries: list[date | None]
    if resolved["expiry_mode"] == "MULTI" and resolved["expiry_date"] is None:
        if resolved["source"] == "RECORDED":
            cutoff = to_utc(request.snapshot_ts) if request.snapshot_ts is not None else utc_now()
            rec_exp_rows = (
                await db.scalars(
                    select(OptionChainSnapshot.expiry_date)
                    .where(
                        OptionChainSnapshot.underlying_name == underlying,
                        OptionChainSnapshot.snapshot_ts <= cutoff,
                        OptionChainSnapshot.expiry_date >= to_ist(cutoff).date(),
                    )
                    .distinct()
                    .order_by(OptionChainSnapshot.expiry_date.asc())
                )
            ).all()
            picked = _pick_multi_expiries(sorted(set(rec_exp_rows)))
        else:
            picked = _pick_multi_expiries(await _active_expiries(db, underlying))
        target_expiries = list(picked) if picked else [None]
    else:
        target_expiries = [resolved["expiry_date"]]

    views: list[Any] = []
    last_error: SafetyViolationError | None = None
    for exp_opt in target_expiries:
        try:
            if resolved["source"] == "RECORDED":
                chain = await _load_recorded_chain(
                    db,
                    user_id=user_id,
                    underlying=underlying,
                    resolved=resolved,
                    snapshot_ts=request.snapshot_ts,
                    expiry_override=exp_opt,
                )
                as_of = _parse_ts(chain.get("snapshot_ts_utc")) or utc_now()
            else:
                chain = await _load_live_chain(
                    db, user_id=user_id, underlying=underlying, resolved=resolved, expiry_override=exp_opt
                )
                as_of = utc_now()
        except SafetyViolationError as exc:
            last_error = exc
            if len(target_expiries) == 1:
                raise
            logger.info("popgen_multi_expiry_load_skipped", expiry=str(exp_opt), code=exc.code)
            continue
        try:
            views.append(build_chain_view(chain, as_of_utc=as_of))
        except ValueError as exc:
            if len(target_expiries) == 1:
                reason = f"Option chain is unusable for generation: {exc}"
                run = await _persist_failed_run(
                    db,
                    user_id=user_id,
                    underlying=underlying,
                    resolved=resolved,
                    status="FAILED",
                    reason=reason,
                    chain_ts=_parse_ts(chain.get("snapshot_ts_utc")),
                    provenance=str(chain.get("provenance") or "UNKNOWN"),
                    spot=_dec(chain.get("spot_price")),
                )
                raise SafetyViolationError(reason, code="CHAIN_UNUSABLE", details={"run_id": str(run.id)}) from exc
            logger.info("popgen_multi_expiry_unusable", expiry=str(exp_opt), error=str(exc))

    if not views:
        if last_error is not None:
            raise last_error
        reason = "No usable option chains were found for generation."
        run = await _persist_failed_run(
            db, user_id=user_id, underlying=underlying, resolved=resolved, status="FAILED", reason=reason
        )
        raise SafetyViolationError(reason, code="CHAIN_UNUSABLE", details={"run_id": str(run.id)})

    primary_view = views[0]
    realized_vol = await _realized_vol_pct(db, underlying)
    regime = await _regime_context(db, underlying)
    regime_probs = regime["probabilities"]

    max_spread = min(_dec(profile.max_bid_ask_spread_pct) or MAX_SPREAD_CAP_PCT, MAX_SPREAD_CAP_PCT)
    per_expiry_cap = MULTI_EXPIRY_TEMPLATES_PER_EXPIRY if len(views) > 1 else MAX_TEMPLATES
    max_exposure_pct = _dec(profile.max_open_exposure_pct) or Decimal("80")
    max_exposure_inr = (capital * max_exposure_pct / Decimal("100")).quantize(Decimal("0.01"))
    constraints = GeneratorConstraints(
        pop_target_pct=resolved["pop_target_pct"],
        profit_target_pct=resolved["profit_target_pct"],
        max_loss_pct=resolved["max_loss_pct"],
        capital_inr=capital,
        ev_ratio_required=resolved["ev_ratio_required"],
        cost_ratio_max=resolved["cost_ratio_max"],
        tier_risk_budget_inr=resolved["tier_risk_budget_inr"],
        max_lots_cap=20,
        horizon=resolved["horizon"],
        payoff_type=resolved["payoff_type"],
        risk_per_trade_pct=resolved["risk_per_trade_pct"],
        max_exposure_inr=max_exposure_inr,
    )

    def _evaluate_views_sync() -> tuple[list[tuple[Any, Any]], int, int]:
        out_pairs: list[tuple[Any, Any]] = []
        tpl_total = 0
        failures = 0
        payoff_filter = str(resolved["payoff_type"] or "ALL").upper()
        for v in views:
            liquid = liquid_leg_keys(
                v,
                max_spread_pct=max_spread,
                min_open_interest=MIN_OPEN_INTEREST,
                min_volume=MIN_VOLUME,
                min_liquidity_score=MIN_LIQUIDITY_SCORE,
            )
            templates = enumerate_structures(
                v,
                liquid=liquid,
                families=resolved["families"],
                direction=resolved["direction"],
                wing_width_min_steps=resolved["wing_width_min_steps"],
                wing_width_max_steps=resolved["wing_width_max_steps"],
                max_templates=per_expiry_cap,
            )
            tpl_total += len(templates)
            for template in templates:
                spec = STRATEGY_BY_CODE.get(template.catalog_code)
                max_holding = int(getattr(spec, "max_holding_minutes", 240) or 240) if spec is not None else 240
                try:
                    ev_item = evaluate_candidate(
                        template,
                        v,
                        constraints,
                        realized_vol_pct=realized_vol,
                        regime_probs=regime_probs,
                        max_holding_minutes=max_holding,
                    )
                except Exception as exc:  # fail-closed per candidate: skip, never fabricate
                    failures += 1
                    logger.warning("popgen_eval_failed", template=template.label, error=str(exc))
                    continue
                if payoff_filter == "CREDIT" and ev_item.net_debit_credit_inr >= Decimal("0"):
                    continue
                if payoff_filter == "DEBIT" and ev_item.net_debit_credit_inr <= Decimal("0"):
                    continue
                out_pairs.append((ev_item, v))
        return out_pairs, tpl_total, failures

    eval_view_pairs, templates_enumerated, eval_failures = await asyncio.to_thread(_evaluate_views_sync)
    evals: list[Any] = [pair[0] for pair in eval_view_pairs]
    view_by_eval: dict[int, Any] = {id(ev_item): v for ev_item, v in eval_view_pairs}
    view = primary_view

    if not evals:
        reason = "No structures matched your filters on this chain (check family/direction/payoff/liquidity)."
        run = await _persist_failed_run(
            db,
            user_id=user_id,
            underlying=underlying,
            resolved=resolved,
            status="FAILED",
            reason=reason,
            chain_ts=view.snapshot_ts_utc,
            provenance=view.provenance,
            spot=view.spot,
            expiry=view.expiry_date,
        )
        raise SafetyViolationError(reason, code="CHAIN_UNUSABLE", details={"run_id": str(run.id)})

    # Calibration: POP constraint uses min(pop_rank, calibrated) when active.
    calib_state = await _load_active_calibration(db)
    calibrated_by_id: dict[int, float] = {}
    if calib_state is not None:
        for ev in evals:
            pop_rank = _dec(getattr(ev.pop, "pop_rank_pct", None))
            if pop_rank is None:
                continue
            calibrated = float(
                apply_calibration(
                    float(pop_rank), method=calib_state.method, params=dict(calib_state.params or {})
                )
            )
            calibrated = max(0.0, min(100.0, calibrated))
            calibrated_by_id[id(ev)] = calibrated
            effective = min(float(pop_rank), calibrated)
            _apply_calibrated_pop_constraint(
                ev, effective=effective, calibrated=calibrated, target=resolved["pop_target_pct"]
            )

    # Portfolio heat veto + concentration penalty (before ranking).
    portfolio = await _portfolio_state(db, user_id)
    heat_before: Decimal = portfolio["heat_before_inr"]
    heat_cap = capital * (_dec(profile.daily_loss_limit_pct) or Decimal("0")) / Decimal("100")
    basket_signs: dict[str, set[int]] = portfolio["basket_delta_signs"]
    for ev in evals:
        legs_norm = _normalize_legs(ev, int(ev.lots))
        cand_sign = _delta_sign([(leg["side"], leg["option_type"], leg["ratio"]) for leg in legs_norm])
        concentration = cand_sign != 0 and cand_sign in basket_signs.get(underlying, set())
        if concentration:
            ev.score = max(Decimal("0"), (_dec(ev.score) or Decimal("0")) - Decimal("10"))
            breakdown = dict(ev.score_breakdown or {})
            breakdown["portfolio_concentration_penalty_pts"] = -10.0
            ev.score_breakdown = breakdown
        heat_after = heat_before + (_dec(ev.max_loss_total_inr) or Decimal("0"))
        heat_veto = int(ev.lots) >= 1 and heat_cap > Decimal("0") and heat_after > heat_cap
        if heat_veto:
            ev.actionable = False
            if "PORTFOLIO_HEAT_CAP" not in ev.veto_reasons:
                ev.veto_reasons = [*ev.veto_reasons, "PORTFOLIO_HEAT_CAP"]
        ev.portfolio_impact = {
            "execution_mode": portfolio["execution_mode"],
            "open_positions": int(portfolio["open_positions"]),
            "heat_before_inr": _money_str(heat_before),
            "heat_after_inr": _money_str(heat_after),
            "heat_before_pct": _num(heat_before / capital * Decimal("100")) if capital > 0 else None,
            "heat_after_pct": _num(heat_after / capital * Decimal("100")) if capital > 0 else None,
            "heat_cap_pct": _num(profile.daily_loss_limit_pct),
            "concentration_penalty_applied": bool(concentration),
            "score_penalty": -10.0 if concentration else 0.0,
            "veto": bool(heat_veto),
        }

    ranking = rank_and_pareto(evals, constraints)
    ranked: list[Any] = list(ranking.get("ranked") or [])
    if resolved["stability_weighted"] and ranked:
        ranked.sort(
            key=lambda e: float(_dec(e.score) or Decimal("0"))
            - float(_dec(getattr(e.pop, "stability_pp", None)) or Decimal("0")),
            reverse=True,
        )
        for idx, ev in enumerate(ranked, start=1):
            ev.rank = idx
    pareto_points: list[dict[str, Any]] = list(ranking.get("pareto_points") or [])
    feasibility_raw: dict[str, Any] = dict(ranking.get("feasibility") or {})

    eval_uuid: dict[int, uuid.UUID] = {id(ev): uuid.uuid4() for ev in evals}
    pareto_indices = {int(p["candidate_index"]) for p in pareto_points if p.get("candidate_index") is not None}
    for idx in pareto_indices:
        if 0 <= idx < len(evals):
            evals[idx].pareto = True
    nearest_raw = feasibility_raw.get("nearest") or {}
    nearest_index = nearest_raw.get("candidate_index") if isinstance(nearest_raw, dict) else None

    greyed_by_score = sorted(
        [ev for ev in evals if not ev.actionable], key=lambda e: float(_dec(e.score) or Decimal("0")), reverse=True
    )
    payload_evals: list[Any] = list(ranked[:TOP_CANDIDATES])
    for ev in greyed_by_score:
        if len(payload_evals) >= TOP_CANDIDATES:
            break
        if ev not in payload_evals:
            payload_evals.append(ev)
    persist_ids = {id(ev) for ev in payload_evals}
    persist_ids |= {id(evals[i]) for i in pareto_indices if 0 <= i < len(evals)}
    if nearest_index is not None and 0 <= int(nearest_index) < len(evals):
        persist_ids.add(id(evals[int(nearest_index)]))

    # Margin (bounded concurrent broker check for top candidates only) + Greeks/scenarios/adjustment.
    broker = get_broker_adapter()
    exchange = "BFO" if underlying == "SENSEX" else "NFO"
    is_live_angel = getattr(broker, "adapter_name", "") == "angel_one"
    margin_limit = MARGIN_FETCH_LIMIT_LIVE if is_live_angel else MARGIN_FETCH_LIMIT_MOCK
    sem = asyncio.Semaphore(3)

    async def _fetch_margin_one(ev_item: Any, ev_view: Any) -> None:
        legs_norm = _normalize_legs(ev_item, int(ev_item.lots))
        margin_reqs: list[MarginLegRequest] = []
        for leg in legs_norm:
            strike = _dec(leg["strike"]) or Decimal("0")
            chain_leg = ev_view.legs.get((strike, leg["option_type"]))
            margin_reqs.append(
                MarginLegRequest(
                    exchange=exchange,
                    token=str(getattr(chain_leg, "token", "") or leg["trading_symbol"]),
                    trading_symbol=leg["trading_symbol"],
                    side=leg["side"],
                    quantity=max(1, leg["ratio"] * leg["lot_size"]),
                    price=_dec(leg["entry_price"]) or Decimal("0"),
                    product_type="INTRADAY",
                    underlying_name=underlying,
                    option_type=leg["option_type"],
                    expiry_date=ev_view.expiry_date,
                    strike_price=strike,
                    spot_price=ev_view.spot,
                )
            )
        try:
            async with sem:
                estimate = await asyncio.wait_for(broker.get_margin(margin_reqs), timeout=MARGIN_TIMEOUT_SECONDS)
            if estimate.total_margin_inr > Decimal("0"):
                ev_item.margin_estimate_per_lot_inr = estimate.total_margin_inr
                ev_item.margin_is_estimated = bool(estimate.is_estimated)
                # Keep sized lots aligned with R11 max open exposure cap using real margin.
                rem_exposure = max(Decimal("0"), max_exposure_inr - heat_before)
                exposure_lots = int(rem_exposure // estimate.total_margin_inr)
                if ev_item.lots > exposure_lots:
                    ev_item.lots = max(0, exposure_lots)
                    eff_lots = max(ev_item.lots, 1)
                    ev_item.capital_feasible = ev_item.lots >= 1
                    ev_item.max_loss_total_inr = (ev_item.max_loss_per_lot_inr * Decimal(eff_lots)).quantize(
                        Decimal("0.01")
                    )
                    if ev_item.max_profit_per_lot_inr is not None:
                        ev_item.max_profit_total_inr = (ev_item.max_profit_per_lot_inr * Decimal(eff_lots)).quantize(
                            Decimal("0.01")
                        )
                    if capital > Decimal("0"):
                        ev_item.loss_pct_of_capital = (
                            ev_item.max_loss_total_inr / capital * Decimal("100")
                        ).quantize(Decimal("0.01"))
                        if ev_item.max_profit_total_inr is not None:
                            ev_item.profit_pct_of_capital = (
                                ev_item.max_profit_total_inr / capital * Decimal("100")
                            ).quantize(Decimal("0.01"))
                    if ev_item.lots == 0:
                        ev_item.actionable = False
                        if "PORTFOLIO_HEAT_CAP" not in ev_item.veto_reasons:
                            ev_item.veto_reasons = [*ev_item.veto_reasons, "PORTFOLIO_HEAT_CAP"]
        except Exception as exc:
            logger.info("popgen_margin_estimate_kept", template=ev_item.template.label, error=str(exc))

    await asyncio.gather(
        *[_fetch_margin_one(ev_item, view_by_eval[id(ev_item)]) for ev_item in payload_evals[:margin_limit]]
    )

    def _enrich_analytics_sync() -> None:
        for ev_item in payload_evals:
            ev_view = view_by_eval[id(ev_item)]
            legs_norm = _normalize_legs(ev_item, int(ev_item.lots))
            leg_specs = [
                OptionLegSpec(
                    option_type=leg["option_type"],
                    side=leg["side"],
                    strike=_dec(leg["strike"]) or Decimal("0"),
                    premium=_dec(leg["entry_price"]) or Decimal("0"),
                    quantity=max(1, leg["ratio"] * leg["lot_size"]),
                )
                for leg in legs_norm
            ]
            try:
                ev_item.greeks = _jsonable(
                    greeks_now_and_target(legs=leg_specs, view=ev_view, target_date=ev_view.expiry_date)
                )
            except Exception as exc:
                logger.info("popgen_greeks_unavailable", template=ev_item.template.label, error=str(exc))
                ev_item.greeks = None
            try:
                ev_item.scenarios = _moneyify(scenario_table(legs=leg_specs, view=ev_view))
            except Exception as exc:
                logger.info("popgen_scenarios_unavailable", template=ev_item.template.label, error=str(exc))
                ev_item.scenarios = None
            try:
                ev_item.adjustment = _moneyify(adjustment_plan(eval_=ev_item, view=ev_view, constraints=constraints))
            except Exception as exc:
                logger.info("popgen_adjustment_unavailable", template=ev_item.template.label, error=str(exc))
                ev_item.adjustment = None

    await asyncio.to_thread(_enrich_analytics_sync)

    actionable_count = sum(1 for ev in evals if ev.actionable)
    density_method = getattr(getattr(view, "density", None), "method", None) or (
        getattr(evals[0].pop, "density_method", None) if evals else None
    )
    svi_fit_ok = bool(getattr(getattr(view, "svi", None), "fit_ok", False))
    chain_block = {
        "snapshot_ts_utc": to_utc(view.snapshot_ts_utc).isoformat(),
        "provenance": view.provenance,
        "spot_price": _money_str(view.spot),
        "atm_iv_pct": _num(view.atm_iv_pct),
        "density_method": density_method,
        "svi_fit_ok": svi_fit_ok,
    }
    regime_block = {
        "lab_regime": regime["lab_regime"],
        "platform_regime": regime["platform_regime"],
        "probabilities": regime_probs,
        "calibrated": regime["calibrated"],
        "realized_vol_pct": _num(realized_vol) if realized_vol is not None else None,
    }
    portfolio_block = {
        "execution_mode": portfolio["execution_mode"],
        "open_positions": int(portfolio["open_positions"]),
        "heat_before_pct": _num(heat_before / capital * Decimal("100")) if capital > 0 else None,
        "paper": {
            "open_positions": int(portfolio["paper"]["open_positions"]),
            "heat_before_inr": _money_str(portfolio["paper"]["heat_before_inr"]),
        },
        "live": {
            "open_positions": int(portfolio["live"]["open_positions"]),
            "heat_before_inr": _money_str(portfolio["live"]["heat_before_inr"]),
        },
    }
    calibration_block = _calibration_block(calib_state, n_settled_live=await _settled_popgen_count(db))

    nearest_candidate_id: str | None = None
    if nearest_index is not None and 0 <= int(nearest_index) < len(evals):
        nearest_candidate_id = str(eval_uuid[id(evals[int(nearest_index)])])
    feasible = bool(feasibility_raw.get("feasible")) and actionable_count > 0
    explanation = str(
        feasibility_raw.get("explanation")
        or (nearest_raw or {}).get("explanation")
        or "No candidate meets all constraints on this chain."
    )
    feasibility_block = {
        "feasible": feasible,
        "binding_constraint": feasibility_raw.get("binding_constraint"),
        "explanation": explanation,
        "nearest_candidate_id": nearest_candidate_id,
        "nearest_violations": _jsonable((nearest_raw or {}).get("violations") or {}),
        "binding_suggestions": list(feasibility_raw.get("binding_suggestions") or []),
    }
    pareto_block = [
        {
            "candidate_id": str(eval_uuid[id(evals[int(p["candidate_index"])])])
            if p.get("candidate_index") is not None and 0 <= int(p["candidate_index"]) < len(evals)
            else None,
            "pop_rank_pct": _num(p.get("pop_rank_pct")),
            "ev_ratio": _num(p.get("ev_ratio"), "0.0001"),
            "actionable": bool(p.get("actionable")),
        }
        for p in pareto_points
    ]

    run = GeneratorRun(
        user_id=user_id,
        underlying_name=underlying,
        expiry_date=view.expiry_date,
        run_type=resolved["source"],
        preset=resolved["preset"],
        constraints={
            "resolved": _constraints_payload(resolved),
            "context": {
                "chain": chain_block,
                "regime": regime_block,
                "portfolio": portfolio_block,
                "eval_failures": eval_failures,
                "templates_enumerated": templates_enumerated,
                "expiries_scanned": [v.expiry_date.isoformat() for v in views],
                "duration_ms": int((_time_mod.perf_counter() - t0) * 1000),
            },
        },
        chain_snapshot_ts=view.snapshot_ts_utc,
        chain_provenance=view.provenance,
        spot_price=view.spot,
        status="COMPLETED" if actionable_count > 0 else "INFEASIBLE",
        feasibility=feasibility_block,
        pareto=pareto_block,
        calibration=calibration_block,
        evaluated_count=len(evals),
        actionable_count=actionable_count,
    )
    db.add(run)
    await db.flush()

    persisted: list[GeneratorCandidate] = []
    for ev in evals:
        if id(ev) not in persist_ids:
            continue
        ev_view = view_by_eval[id(ev)]
        cand_id = eval_uuid[id(ev)]
        sizing_dict = _sizing_block(ev)
        sizing_dict["expiry_date"] = ev_view.expiry_date.isoformat()
        row = GeneratorCandidate(
            id=cand_id,
            run_id=run.id,
            user_id=user_id,
            candidate_ref=cand_id.hex,
            catalog_code=ev.template.catalog_code,
            family=ev.template.family,
            direction=ev.template.direction,
            label=ev.template.label,
            legs=_normalize_legs(ev, int(ev.lots)),
            payoff=_payoff_block(ev),
            pop=_pop_block(ev, calibrated_by_id.get(id(ev))),
            ev=_ev_block(ev, resolved["ev_ratio_required"]),
            sizing=sizing_dict,
            constraint_results=_jsonable(dict(ev.constraint_results or {})),
            veto_reasons=[str(v) for v in (ev.veto_reasons or [])],
            actionable=bool(ev.actionable),
            score=_dec(ev.score) or Decimal("0"),
            score_breakdown=_jsonable(dict(ev.score_breakdown or {})),
            rank=int(ev.rank) if ev.rank is not None else None,
            pareto=bool(ev.pareto),
            greeks=ev.greeks,
            scenarios=ev.scenarios,
            adjustment=ev.adjustment,
            portfolio_impact=ev.portfolio_impact,
            action_status="NONE",
            saved=False,
            shadow_candidate_ref=str(cand_id),
        )
        db.add(row)
        persisted.append(row)
    await db.flush()

    # Deterministic explanation summaries for the payload candidates.
    persisted_by_id = {row.id: row for row in persisted}
    for ev in payload_evals:
        persisted_row = persisted_by_id.get(eval_uuid[id(ev)])
        if persisted_row is None:
            continue
        payload_dict = _candidate_payload(persisted_row, run)
        persisted_row.explanation = {
            "status": "DETERMINISTIC",
            "summary": deterministic_summary(payload_dict),
            "observations": [],
            "risks": [],
            "grounding_status": "NOT_CHECKED",
            "model_id": None,
            "generated_at": utc_now().isoformat(),
        }
    await db.flush()

    # Shadow ledger: every evaluation, taken or greyed (best-effort inside).
    records = [
        _shadow_record(
            ev,
            candidate_uuid=eval_uuid[id(ev)],
            underlying=underlying,
            run_id=run.id,
            calibrated_pop=calibrated_by_id.get(id(ev)),
            pop_target=resolved["pop_target_pct"],
            platform_regime=regime["platform_regime"],
            expiry_date=view_by_eval[id(ev)].expiry_date,
        )
        for ev in evals
    ]
    await record_generated_candidates(
        db,
        records,
        source="POP_GENERATOR",
        user_id=user_id,
        capital_inr=capital,
        risk_pct=_dec(profile.risk_per_trade_pct),
        regime_by_symbol={underlying: regime["platform_regime"]},
        spot_by_symbol={underlying: view.spot},
    )
    await db.commit()
    await db.refresh(run)
    for row in persisted:
        await db.refresh(row)
    return _run_payload(run, persisted)


def _apply_calibrated_pop_constraint(ev: Any, *, effective: float, calibrated: float, target: Decimal) -> None:
    results = dict(ev.constraint_results or {})
    pop_key = next((k for k in results if "pop" in str(k).lower()), None)
    required = float(target)
    passed = effective >= required
    if pop_key is not None and isinstance(results.get(pop_key), dict):
        entry = dict(results[pop_key])
        entry["actual"] = round(effective, 2)
        entry["passed"] = passed
        entry["calibrated_pop_pct"] = round(calibrated, 2)
        results[pop_key] = entry
    else:
        results["pop_target"] = {
            "required": required,
            "actual": round(effective, 2),
            "passed": passed,
            "calibrated_pop_pct": round(calibrated, 2),
        }
    ev.constraint_results = results
    if not passed and ev.actionable:
        ev.actionable = False
        if not any("POP" in str(v).upper() for v in (ev.veto_reasons or [])):
            ev.veto_reasons = [*ev.veto_reasons, "POP_CALIBRATED_BELOW_TARGET"]


def _shadow_record(
    ev: Any,
    *,
    candidate_uuid: uuid.UUID,
    underlying: str,
    run_id: uuid.UUID,
    calibrated_pop: float | None,
    pop_target: Decimal,
    platform_regime: str,
    expiry_date: date | None = None,
) -> dict[str, Any]:
    lots = int(ev.lots)
    legs_norm = _normalize_legs(ev, lots)
    exp_iso = expiry_date.isoformat() if expiry_date is not None else None
    shadow_legs = [
        {
            "trading_symbol": leg["trading_symbol"],
            "option_type": leg["option_type"],
            "side": leg["side"],
            "strike_price": leg["strike"],
            "lot_size": leg["lot_size"],
            "lots": leg["ratio"],
            "entry_price": leg["entry_price"],
            **({"expiry_date": exp_iso} if exp_iso is not None else {}),
        }
        for leg in legs_norm
    ]
    horizon_used = str(getattr(ev.pop, "horizon_used", "INTRADAY") or "INTRADAY").upper()
    holding_mode = "SWING" if horizon_used == "TO_EXPIRY" else "INTRADAY"
    lot_size = legs_norm[0]["lot_size"] if legs_norm else 1
    net_per_lot = _dec(ev.net_debit_credit_inr) or Decimal("0")
    net_price = (net_per_lot / Decimal(max(1, lot_size))).quantize(Decimal("0.01"))
    if net_price < 0:  # credit structure: SL 1.8x credit, target 0.3x (approval defaults)
        credit = max(Decimal("0.05"), -net_price)
        stop_loss = (credit * Decimal("1.8")).quantize(Decimal("0.01"))
        target_price = max(Decimal("0.05"), (credit * Decimal("0.3")).quantize(Decimal("0.01")))
    else:  # debit structure: SL 0.5x debit, target 2x
        debit = max(Decimal("0.05"), net_price)
        stop_loss = max(Decimal("0.05"), (debit * Decimal("0.5")).quantize(Decimal("0.01")))
        target_price = (debit * Decimal("2")).quantize(Decimal("0.01"))
    veto_reasons = [] if lots == 0 else [str(v) for v in (ev.veto_reasons or [])]
    return {
        "candidate_id": str(candidate_uuid),
        "strategy_code": ev.template.catalog_code,
        "underlying_name": underlying,
        "status": "CANDIDATE" if ev.actionable else "GREYED",
        "capital_feasible": bool(ev.capital_feasible) and lots >= 1,
        "veto_reasons": veto_reasons,
        "entry_rule_failures": [],
        "quality_score": _dec(ev.score),
        "expected_value_inr": _dec(ev.ev_per_lot_inr),
        "prob_of_profit_pct": _dec(getattr(ev.pop, "pop_rank_pct", None)),
        "max_loss_per_lot_inr": _dec(ev.max_loss_per_lot_inr),
        "max_profit_per_lot_inr": _dec(ev.max_profit_per_lot_inr),
        "reward_to_risk": _dec(ev.reward_to_risk),
        "suggested_lots": lots,
        "direction": ev.template.direction,
        "holding_mode": holding_mode,
        "legs": shadow_legs,
        "score_breakdown": _jsonable(dict(ev.score_breakdown or {})),
        "stop_loss_price": stop_loss,
        "target_price": target_price,
        "market_regime": platform_regime,
        "extra_features": {
            "pop_rn_pct": _num(getattr(ev.pop, "pop_rn_pct", None)),
            "pop_physical_pct": _num(getattr(ev.pop, "pop_physical_pct", None)),
            "pop_rank_pct": _num(getattr(ev.pop, "pop_rank_pct", None)),
            "pop_calibrated_pct": _num(calibrated_pop) if calibrated_pop is not None else None,
            "density_method": getattr(ev.pop, "density_method", None),
            "ev_ratio": _num(ev.ev_ratio, "0.0001"),
            "generator_run_id": str(run_id),
            "family": ev.template.family,
            "pop_target_pct": _num(pop_target),
        },
    }


# ------------------------------------------------------------ candidate ops


async def _load_candidate(
    db: AsyncSession, *, user_id: uuid.UUID, candidate_id: uuid.UUID
) -> tuple[GeneratorCandidate, GeneratorRun]:
    row = await db.scalar(
        select(GeneratorCandidate).where(
            GeneratorCandidate.id == candidate_id,
            GeneratorCandidate.user_id == user_id,
        )
    )
    if row is None:
        raise NotFoundError("GeneratorCandidate", str(candidate_id))
    run = await db.scalar(select(GeneratorRun).where(GeneratorRun.id == row.run_id))
    if run is None:
        raise NotFoundError("GeneratorRun", str(row.run_id))
    return row, run


async def get_run_payload(db: AsyncSession, *, user_id: uuid.UUID, run_id: uuid.UUID) -> dict[str, Any]:
    run = await db.scalar(
        select(GeneratorRun).where(GeneratorRun.id == run_id, GeneratorRun.user_id == user_id)
    )
    if run is None:
        raise NotFoundError("GeneratorRun", str(run_id))
    candidates = (
        await db.scalars(select(GeneratorCandidate).where(GeneratorCandidate.run_id == run.id))
    ).all()
    return _run_payload(run, list(candidates))


async def get_candidate_payload(db: AsyncSession, *, user_id: uuid.UUID, candidate_id: uuid.UUID) -> dict[str, Any]:
    row, run = await _load_candidate(db, user_id=user_id, candidate_id=candidate_id)
    return _candidate_payload(row, run)


async def send_to_paper(db: AsyncSession, *, user_id: uuid.UUID, candidate_id: uuid.UUID) -> dict[str, Any]:
    """Create a paper TradeProposal for an actionable candidate (never an order)."""
    row, run = await _load_candidate(db, user_id=user_id, candidate_id=candidate_id)
    if not row.actionable:
        raise SafetyViolationError(
            "Candidate is not actionable; it cannot be sent to paper trading.",
            code="CANDIDATE_NOT_ACTIONABLE",
            details={"veto_reasons": list(row.veto_reasons or [])},
        )
    legs = list(row.legs or [])
    if not legs:
        raise SafetyViolationError("Candidate has no legs.", code="CANDIDATE_NOT_ACTIONABLE")
    lots = int((row.sizing or {}).get("lots") or 0)
    if lots < 1:
        raise SafetyViolationError("Candidate has no feasible lots.", code="CANDIDATE_NOT_ACTIONABLE")
    first = legs[0]
    ev_per_lot = _dec((row.ev or {}).get("ev_per_lot_inr")) or Decimal("0")
    analysis_snapshot = {
        "source": "POP_GENERATOR",
        "generator_run_id": str(run.id),
        "candidate_id": str(row.id),
        "pop_rank_pct": (row.pop or {}).get("pop_rank_pct"),
        "pop_rn_pct": (row.pop or {}).get("pop_rn_pct"),
        "pop_physical_pct": (row.pop or {}).get("pop_physical_pct"),
        "expected_value_inr": str((ev_per_lot * Decimal(lots)).quantize(Decimal("0.01"))),
        "ev_ratio": (row.ev or {}).get("ev_ratio"),
        "max_loss_inr": (row.sizing or {}).get("max_loss_total_inr"),
        "chain_snapshot_ts_utc": to_utc(run.chain_snapshot_ts).isoformat() if run.chain_snapshot_ts else None,
    }
    proposal = await ProposalApprovalService(get_broker_adapter()).create_proposal(
        db,
        user_id=user_id,
        trading_symbol=str(first["trading_symbol"]),
        strategy_code=row.catalog_code,
        side=str(first["side"]),
        order_type="LIMIT",
        ttl_seconds=300,
        legs_override=[
            {"trading_symbol": str(leg["trading_symbol"]), "side": str(leg["side"]), "ratio": int(leg["ratio"])}
            for leg in legs
        ],
        fixed_lots=lots,
        analysis_snapshot=analysis_snapshot,
    )
    # create_proposal commits; re-fetch before mutating.
    row, run = await _load_candidate(db, user_id=user_id, candidate_id=candidate_id)
    row.action_status = "SENT_TO_PAPER"
    row.proposal_id = proposal.id
    await record_audit_log(
        db,
        action="GENERATOR_SENT_TO_PAPER",
        resource_type="generator_candidate",
        actor_user_id=user_id,
        resource_id=str(row.id),
        details={
            "proposal_id": str(proposal.id),
            "generator_run_id": str(run.id),
            "strategy_code": row.catalog_code,
            "lots": lots,
            "execution_mode": proposal.execution_mode,
        },
    )
    await db.commit()
    return {
        "candidate_id": str(row.id),
        "proposal_id": str(proposal.id),
        "status": proposal.status,
        "execution_mode": proposal.execution_mode,
        "action_status": row.action_status,
    }


async def shadow_watch(db: AsyncSession, *, user_id: uuid.UUID, candidate_id: uuid.UUID) -> dict[str, Any]:
    """Queue the candidate structure into shadow validation (duplicate-safe, no orders)."""
    row, run = await _load_candidate(db, user_id=user_id, candidate_id=candidate_id)
    # Duplicate-safe: reuse an existing StrategyCandidate linked to this generator candidate.
    existing_rows = (
        await db.scalars(
            select(StrategyCandidate)
            .where(
                StrategyCandidate.underlying_name == run.underlying_name,
                StrategyCandidate.status == "SHADOW_QUEUED",
            )
            .order_by(desc(StrategyCandidate.created_at))
            .limit(200)
        )
    ).all()
    for existing in existing_rows:
        sb = existing.score_breakdown if isinstance(existing.score_breakdown, dict) else {}
        if sb.get("generator_candidate_id") == str(row.id):
            if row.action_status != "SENT_TO_PAPER":
                row.action_status = "SHADOW_WATCH"
                await db.commit()
            return {
                "candidate_id": str(row.id),
                "shadow_candidate_id": str(existing.id),
                "strategy_code": row.catalog_code,
                "status": existing.status,
                "execution_mode": "SHADOW",
                "action_status": row.action_status,
                "duplicate": True,
            }
    versions = await sync_strategy_catalog(db)
    ver = versions.get(row.catalog_code) or versions.get("IRON_CONDOR") or next(iter(versions.values()))
    exp_iso, _ = _candidate_expiry_from_row(row, run)
    legs_spec = [
        {
            "trading_symbol": str(leg.get("trading_symbol") or ""),
            "option_type": str(leg.get("option_type") or ""),
            "side": str(leg.get("side") or ""),
            "strike_price": leg.get("strike"),
            "lot_size": int(leg.get("lot_size") or 1),
            "lots": int(leg.get("ratio") or 1),
            "entry_price": leg.get("entry_price"),
            **({"expiry_date": exp_iso} if exp_iso is not None else {}),
        }
        for leg in (row.legs or [])
    ]
    cand = StrategyCandidate(
        strategy_version_id=ver.id,
        underlying_name=run.underlying_name,
        direction=(row.direction or "NEUTRAL")[:16],
        quality_score=_dec(row.score) or Decimal("0"),
        status="SHADOW_QUEUED",
        legs_spec=legs_spec,
        score_breakdown={
            "source": "POP_GENERATOR",
            "generator_run_id": str(run.id),
            "generator_candidate_id": str(row.id),
            "requested_strategy_code": row.catalog_code,
            "execution_mode": "SHADOW",
            "pop_rank_pct": (row.pop or {}).get("pop_rank_pct"),
            "ev_ratio": (row.ev or {}).get("ev_ratio"),
        },
    )
    db.add(cand)
    await db.flush()
    if row.action_status != "SENT_TO_PAPER":
        row.action_status = "SHADOW_WATCH"
    await record_audit_log(
        db,
        action="GENERATOR_SHADOW_WATCH",
        resource_type="generator_candidate",
        actor_user_id=user_id,
        resource_id=str(row.id),
        details={
            "shadow_candidate_id": str(cand.id),
            "generator_run_id": str(run.id),
            "strategy_code": row.catalog_code,
            "execution_mode": "SHADOW",
        },
    )
    await db.commit()
    return {
        "candidate_id": str(row.id),
        "shadow_candidate_id": str(cand.id),
        "strategy_code": row.catalog_code,
        "status": "SHADOW_QUEUED",
        "execution_mode": "SHADOW",
        "action_status": row.action_status,
    }


async def set_candidate_saved(
    db: AsyncSession, *, user_id: uuid.UUID, candidate_id: uuid.UUID, saved: bool
) -> dict[str, Any]:
    row, run = await _load_candidate(db, user_id=user_id, candidate_id=candidate_id)
    row.saved = bool(saved)
    if saved and row.action_status == "NONE":
        row.action_status = "SAVED"
    elif not saved and row.action_status == "SAVED":
        row.action_status = "NONE"
    await db.commit()
    await db.refresh(row)
    return _candidate_payload(row, run)


async def save_candidate(db: AsyncSession, *, user_id: uuid.UUID, candidate_id: uuid.UUID) -> dict[str, Any]:
    return await set_candidate_saved(db, user_id=user_id, candidate_id=candidate_id, saved=True)


async def list_runs(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    underlying: str | None = None,
    run_type: str | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    stmt = select(GeneratorRun).where(GeneratorRun.user_id == user_id)
    if underlying:
        stmt = stmt.where(GeneratorRun.underlying_name == underlying.strip().upper())
    if run_type:
        stmt = stmt.where(GeneratorRun.run_type == run_type.strip().upper())
    rows = (
        await db.scalars(stmt.order_by(desc(GeneratorRun.created_at)).limit(max(1, min(int(limit), 100))))
    ).all()
    out: list[dict[str, Any]] = []
    for run in rows:
        stored = run.constraints or {}
        context = stored.get("context") or {}
        resolved = stored.get("resolved") or {}
        out.append(
            {
                "run_id": str(run.id),
                "run_type": run.run_type,
                "status": run.status,
                "underlying": run.underlying_name,
                "expiry_date": run.expiry_date.isoformat() if run.expiry_date else None,
                "expiries_scanned": list(context.get("expiries_scanned") or []),
                "expiry_mode": resolved.get("expiry_mode", "SINGLE"),
                "horizon": resolved.get("horizon", "AUTO"),
                "preset": run.preset,
                "pop_target_pct": resolved.get("pop_target_pct"),
                "capital_inr": resolved.get("capital_inr"),
                "max_loss_pct": resolved.get("max_loss_pct"),
                "profit_target_pct": resolved.get("profit_target_pct"),
                "evaluated_count": int(run.evaluated_count),
                "actionable_count": int(run.actionable_count),
                "binding_constraint": (run.feasibility or {}).get("binding_constraint"),
                "chain_provenance": run.chain_provenance,
                "duration_ms": context.get("duration_ms"),
                "generated_at": to_utc(run.created_at).isoformat() if run.created_at else None,
            }
        )
    return out


async def compare_candidates(
    db: AsyncSession, *, user_id: uuid.UUID, candidate_ids: list[uuid.UUID]
) -> dict[str, Any]:
    unique_ids = list(dict.fromkeys(candidate_ids))[:3]
    items: list[dict[str, Any]] = []
    for cid in unique_ids:
        row, run = await _load_candidate(db, user_id=user_id, candidate_id=cid)
        items.append(_candidate_payload(row, run))
    return {"candidates": items}


async def refresh_candidate_margin(
    db: AsyncSession, *, user_id: uuid.UUID, candidate_id: uuid.UUID
) -> dict[str, Any]:
    """On-demand live broker margin lookup for a persisted candidate."""
    row, run = await _load_candidate(db, user_id=user_id, candidate_id=candidate_id)
    legs = list(row.legs or [])
    if not legs:
        raise SafetyViolationError("Candidate has no legs.", code="CANDIDATE_NOT_ACTIONABLE")
    exp_iso, _ = _candidate_expiry_from_row(row, run)
    exp_date = date.fromisoformat(exp_iso[:10]) if exp_iso else None
    exchange = "BFO" if run.underlying_name.upper() == "SENSEX" else "NFO"
    margin_reqs = [
        MarginLegRequest(
            exchange=exchange,
            token=str(leg.get("trading_symbol") or ""),
            trading_symbol=str(leg.get("trading_symbol") or ""),
            side=str(leg.get("side") or "BUY").upper(),
            quantity=max(1, int(leg.get("ratio") or 1) * int(leg.get("lot_size") or 1)),
            price=_dec(leg.get("entry_price")) or Decimal("0"),
            product_type="INTRADAY",
            underlying_name=run.underlying_name,
            option_type=str(leg.get("option_type") or "CE").upper(),
            expiry_date=exp_date,
            strike_price=_dec(leg.get("strike")) or Decimal("0"),
            spot_price=_dec(run.spot_price) or Decimal("0"),
        )
        for leg in legs
    ]
    broker = get_broker_adapter()
    sizing = dict(row.sizing or {})
    try:
        estimate = await asyncio.wait_for(broker.get_margin(margin_reqs), timeout=5.0)
        if estimate.total_margin_inr > Decimal("0"):
            sizing["margin_estimate_per_lot_inr"] = _money_str(estimate.total_margin_inr)
            sizing["margin_is_estimated"] = bool(estimate.is_estimated)
            row.sizing = sizing
            await db.commit()
            await db.refresh(row)
    except Exception as exc:
        logger.info("popgen_margin_refresh_kept_estimate", candidate_id=str(row.id), error=str(exc))
    return _candidate_payload(row, run)


async def get_preflight(db: AsyncSession, *, user_id: uuid.UUID, underlying: str) -> dict[str, Any]:
    """Fast read-only preflight snapshot: market status, chain age, expiries, capital, heat, calibration."""
    u_name = underlying.strip().upper()
    now = utc_now()
    now_ist = to_ist(now)
    mkt = get_nse_market_status(now_ist)
    profile = await get_or_create_risk_profile(db, user_id)
    capital = _dec(profile.capital_inr) or Decimal("50000")
    risk_pct = _dec(profile.risk_per_trade_pct) or Decimal("0")
    tier_budget = (capital * risk_pct / Decimal("100")).quantize(Decimal("0.01"))

    live_snap = await db.scalar(
        select(OptionChainSnapshot)
        .where(OptionChainSnapshot.underlying_name == u_name, OptionChainSnapshot.provenance == "LIVE")
        .order_by(desc(OptionChainSnapshot.snapshot_ts))
        .limit(1)
    )
    live_ts = to_utc(live_snap.snapshot_ts) if live_snap is not None else None
    live_age_s = max(0, int((now - live_ts).total_seconds())) if live_ts is not None else None
    live_stale = (
        live_snap is None
        or live_age_s is None
        or live_age_s > STALE_CHAIN_MAX_AGE_SECONDS
        or not mkt.is_open
    )

    rec_snap = await db.scalar(
        select(OptionChainSnapshot)
        .where(OptionChainSnapshot.underlying_name == u_name)
        .order_by(desc(OptionChainSnapshot.snapshot_ts))
        .limit(1)
    )
    rec_count = int(
        await db.scalar(
            select(func.count())
            .select_from(OptionChainSnapshot)
            .where(OptionChainSnapshot.underlying_name == u_name)
        )
        or 0
    )

    expiries_raw = await _active_expiries(db, u_name, limit=8)
    last_of_month: dict[tuple[int, int], date] = {}
    for d in expiries_raw:
        last_of_month[(d.year, d.month)] = d
    expiries = [
        {
            "expiry_date": d.isoformat(),
            "dte": max(0, (d - now_ist.date()).days),
            "tag": "MONTHLY" if last_of_month.get((d.year, d.month)) == d else "WEEKLY",
        }
        for d in expiries_raw
    ]

    portfolio = await _portfolio_state(db, user_id)
    paper_heat = portfolio["paper"]["heat_before_inr"]
    live_heat = portfolio["live"]["heat_before_inr"]

    n_open_shadow = int(
        await db.scalar(
            select(func.count())
            .select_from(ShadowCandidate)
            .where(ShadowCandidate.source == "POP_GENERATOR", ShadowCandidate.status == "OPEN")
        )
        or 0
    )
    calib = await calibration_status(db)
    max_bucket_n = max((int(b.get("n") or 0) for b in (calib.get("buckets") or [])), default=0)

    return {
        "underlying": u_name,
        "checked_at_utc": now.isoformat(),
        "market": {
            "state": mkt.state,
            "is_open": bool(mkt.is_open),
            "label": mkt.state.replace("_", " ").title(),
        },
        "live_chain": {
            "available": live_snap is not None,
            "snapshot_ts_utc": live_ts.isoformat() if live_ts else None,
            "age_seconds": live_age_s,
            "is_stale": bool(live_stale),
            "spot_price": _money_str(live_snap.spot_price) if live_snap is not None else None,
            "expiry_date": live_snap.expiry_date.isoformat() if live_snap is not None else None,
        },
        "recorded_chain": {
            "available": rec_snap is not None,
            "latest_snapshot_ts_utc": to_utc(rec_snap.snapshot_ts).isoformat() if rec_snap else None,
            "provenance": rec_snap.provenance if rec_snap else None,
            "snapshot_count": rec_count,
        },
        "expiries": expiries,
        "profile": {
            "capital_inr": _money_str(capital),
            "risk_per_trade_pct": _num(risk_pct),
            "tier_risk_budget_inr": _money_str(tier_budget),
            "daily_loss_limit_pct": _num(profile.daily_loss_limit_pct),
            "max_bid_ask_spread_pct": _num(
                min(_dec(profile.max_bid_ask_spread_pct) or MAX_SPREAD_CAP_PCT, MAX_SPREAD_CAP_PCT)
            ),
            "execution_mode": portfolio["execution_mode"],
        },
        "portfolio": {
            "paper": {
                "open_positions": int(portfolio["paper"]["open_positions"]),
                "heat_before_inr": _money_str(paper_heat),
                "heat_before_pct": _num(paper_heat / capital * Decimal("100")) if capital > 0 else 0.0,
            },
            "live": {
                "open_positions": int(portfolio["live"]["open_positions"]),
                "heat_before_inr": _money_str(live_heat),
                "heat_before_pct": _num(live_heat / capital * Decimal("100")) if capital > 0 else 0.0,
            },
        },
        "calibration_progress": {
            "n_open": n_open_shadow,
            "n_settled": int(calib.get("n_settled") or 0),
            "max_bucket_n": max_bucket_n,
            "target_per_bucket": 30,
        },
    }


async def list_saved(db: AsyncSession, *, user_id: uuid.UUID, limit: int = 50) -> list[dict[str, Any]]:
    rows = (
        await db.scalars(
            select(GeneratorCandidate)
            .where(GeneratorCandidate.user_id == user_id, GeneratorCandidate.saved.is_(True))
            .order_by(desc(GeneratorCandidate.created_at))
            .limit(max(1, min(int(limit), 200)))
        )
    ).all()
    out: list[dict[str, Any]] = []
    runs: dict[uuid.UUID, GeneratorRun] = {}
    for row in rows:
        cached_run = runs.get(row.run_id)
        if cached_run is None:
            found_run = await db.scalar(select(GeneratorRun).where(GeneratorRun.id == row.run_id))
            if found_run is None:
                continue
            runs[row.run_id] = found_run
            cached_run = found_run
        out.append(_candidate_payload(row, cached_run))
    return out


async def explain_candidate(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    candidate_id: uuid.UUID,
    nim_client: Any | None = None,
) -> dict[str, Any]:
    row, run = await _load_candidate(db, user_id=user_id, candidate_id=candidate_id)
    payload = _candidate_payload(row, run)
    result = await nim_explanation(db, row, candidate_payload=payload, nim_client=nim_client)
    return {"candidate_id": str(row.id), "explanation": result}


# ---------------------------------------------------------------- calibration


async def _load_active_calibration(db: AsyncSession) -> PopCalibrationState | None:
    return await db.scalar(
        select(PopCalibrationState)
        .where(PopCalibrationState.active.is_(True))
        .order_by(desc(PopCalibrationState.trained_at))
        .limit(1)
    )


async def _settled_popgen_pairs(db: AsyncSession) -> list[tuple[float, int]]:
    rows = (
        await db.scalars(
            select(ShadowCandidate).where(
                ShadowCandidate.source == "POP_GENERATOR",
                ShadowCandidate.status == "SETTLED",
                ShadowCandidate.prob_of_profit_pct.is_not(None),
                ShadowCandidate.net_pnl_inr.is_not(None),
            )
        )
    ).all()
    return [
        (float(r.prob_of_profit_pct), 1 if (r.net_pnl_inr or Decimal("0")) > 0 else 0)
        for r in rows
        if r.prob_of_profit_pct is not None
    ]


async def _settled_popgen_count(db: AsyncSession) -> int:
    return len(await _settled_popgen_pairs(db))


def _calibration_block(state: PopCalibrationState | None, *, n_settled_live: int) -> dict[str, Any]:
    if state is None:
        return {
            "status": "UNCALIBRATED",
            "badge": f"uncalibrated — n={n_settled_live}",
            "n_settled": n_settled_live,
            "method": None,
            "brier_raw": None,
            "brier_calibrated": None,
        }
    raw = _num(state.brier_raw, "0.0001")
    cal = _num(state.brier_calibrated, "0.0001")
    badge = f"calibrated — n={state.n_settled}"
    if raw is not None and cal is not None:
        badge += f", Brier {raw:.3f}→{cal:.3f}"
    return {
        "status": "CALIBRATED",
        "badge": badge,
        "n_settled": int(state.n_settled),
        "method": state.method,
        "brier_raw": raw,
        "brier_calibrated": cal,
    }


async def calibration_status(db: AsyncSession) -> dict[str, Any]:
    from app.generator.calibration import summarize_buckets

    state = await _load_active_calibration(db)
    pairs = await _settled_popgen_pairs(db)
    buckets = _jsonable(summarize_buckets(pairs)) if pairs else []
    block = _calibration_block(state, n_settled_live=len(pairs))
    return {
        **block,
        "buckets": buckets,
        "trained_at": to_utc(state.trained_at).isoformat() if state is not None else None,
    }


async def train_calibration(db: AsyncSession) -> dict[str, Any]:
    from app.generator.calibration import apply_calibration, brier_score, fit_isotonic, fit_platt, summarize_buckets

    pairs = await _settled_popgen_pairs(db)
    buckets = summarize_buckets(pairs) if pairs else []
    trainable = any(int(b.get("n") or 0) >= 30 for b in buckets)
    if not trainable:
        state = await _load_active_calibration(db)
        block = _calibration_block(state, n_settled_live=len(pairs))
        return {
            "trained": False,
            "reason": "INSUFFICIENT_SETTLED_OUTCOMES",
            **block,
            "buckets": _jsonable(buckets),
        }

    xs = [p for p, _ in pairs]
    ys = [y for _, y in pairs]
    blocks = fit_isotonic(xs, ys)
    if len(blocks) >= 3:
        method = "ISOTONIC"
        params: dict[str, Any] = {"blocks": [[float(x), float(y)] for x, y in blocks]}
    else:
        a, b = fit_platt(xs, ys)
        method = "PLATT"
        params = {"a": float(a), "b": float(b)}

    raw_brier = float(brier_score(pairs))
    calibrated_pairs = [
        (max(0.0, min(100.0, float(apply_calibration(p, method=method, params=params)))), y) for p, y in pairs
    ]
    calibrated_brier = float(brier_score(calibrated_pairs))

    await db.execute(update(PopCalibrationState).where(PopCalibrationState.active.is_(True)).values(active=False))
    state = PopCalibrationState(
        method=method,
        params=params,
        buckets=_jsonable(buckets),
        n_settled=len(pairs),
        brier_raw=Decimal(str(round(raw_brier, 6))),
        brier_calibrated=Decimal(str(round(calibrated_brier, 6))),
        active=True,
        trained_at=utc_now(),
    )
    db.add(state)
    await db.commit()
    await db.refresh(state)
    block = _calibration_block(state, n_settled_live=len(pairs))
    return {"trained": True, **block, "buckets": _jsonable(buckets)}
