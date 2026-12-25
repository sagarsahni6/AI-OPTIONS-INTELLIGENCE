"""Point-in-time backtest for the POP Strategy Generator.

Replays recorded option-chain history bar by bar: at each sampled bar the
generator sees only contracts visible at that instant (PointInTimeWindow),
builds the same structures it would live, and settles the chosen candidate
at expiry. Results are honest about their limits — recorded underlyings
only, fills at bid/ask, expiry settlement, no intraday management.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.backtesting.charges import calculate_option_exercise_stt, calculate_option_trade_charges
from app.backtesting.data_loader import PointInTimeWindow, load_dataset_from_recorded_history
from app.backtesting.live_stack import pit_chain_context
from app.brokers.base import BrokerCandle
from app.core.logging import get_logger
from app.core.time_utils import IST, to_ist, to_utc, utc_now
from app.generator.schemas import BacktestRequest
from app.generator.service import (
    MAX_SPREAD_CAP_PCT,
    MIN_LIQUIDITY_SCORE,
    MIN_OPEN_INTEREST,
    MIN_VOLUME,
    _dec,
    _money_str,
    _normalize_legs,
    _num,
)
from app.models.generator import GeneratorRun
from app.risk.kill_switch import get_or_create_risk_profile
from app.strategies.registry import STRATEGY_BY_CODE
from app.volatility.metrics import compute_historical_volatility

logger = get_logger(__name__)

MAX_EVALUATIONS = 200
MIN_SETTLED_FOR_OK = 30

CAVEATS = [
    "Survivorship: only recorded underlyings/expiries present in the recorded history are evaluated.",
    "Fills assume entry at bid/ask (buy at ask, sell at bid); no queue or partial-fill modelling.",
    "Settlement is at expiry spot only; no intraday take-profit/stop-loss management is simulated.",
    "Exercise STT is charged on in-the-money long legs at expiry; assignment mechanics are not modelled.",
    "Regime probabilities are not reconstructed point-in-time; physical POP uses realized vol only.",
]


def _insufficient_report(*, counts: dict[str, Any], caveats: list[str] | None = None) -> dict[str, Any]:
    return {
        "status": "INSUFFICIENT_DATA",
        "counts": counts,
        "folds": [],
        "pop_buckets": [],
        "ev_predicted_vs_realised": {"predicted_ev_mean_inr": None, "realised_mean_pnl_inr": None, "n": 0},
        "caveats": caveats or list(CAVEATS),
    }


def _daily_hv_pct(underlying_bars: list[BrokerCandle], as_of_utc: datetime) -> float | None:
    """HV20 from daily closes derived from bars up to ``as_of_utc`` (no look-ahead)."""
    by_day: dict[date, BrokerCandle] = {}
    for bar in underlying_bars:
        if bar.candle_ts_utc > as_of_utc:
            continue
        by_day[to_ist(bar.candle_ts_utc).date()] = bar
    days = sorted(by_day)
    if len(days) < 10:
        return None
    daily = [
        BrokerCandle(
            candle_ts_utc=datetime.combine(day, time(15, 30), tzinfo=IST).astimezone(UTC),
            open_price=by_day[day].close_price,
            high_price=by_day[day].close_price,
            low_price=by_day[day].close_price,
            close_price=by_day[day].close_price,
            volume=int(by_day[day].volume or 0),
        )
        for day in days
    ]
    window = min(20, len(daily) - 1)
    if window < 2:
        return None
    hv = compute_historical_volatility(daily, window=window, timeframe="1D")
    return float(hv) if hv is not None and hv > Decimal("0") else None


def _expiry_spot(underlying_bars: list[BrokerCandle], expiry: date) -> Decimal | None:
    cutoff = datetime.combine(expiry, time(15, 30), tzinfo=IST).astimezone(UTC)
    best: BrokerCandle | None = None
    for bar in underlying_bars:
        if bar.candle_ts_utc <= cutoff and (best is None or bar.candle_ts_utc > best.candle_ts_utc):
            best = bar
    return best.close_price if best is not None else None


def _settle_candidate(ev: Any, expiry_spot: Decimal) -> dict[str, Any] | None:
    """Expiry settlement per lot: payoff − net entry − entry charges − exercise STT."""
    legs = _normalize_legs(ev, int(ev.lots))
    if not legs:
        return None
    gross = Decimal("0")
    entry_charges = Decimal("0")
    exercise_stt = Decimal("0")
    for leg in legs:
        strike = _dec(leg["strike"]) or Decimal("0")
        qty = max(1, leg["ratio"] * leg["lot_size"])
        intrinsic = (
            max(Decimal("0"), expiry_spot - strike)
            if leg["option_type"] == "CE"
            else max(Decimal("0"), strike - expiry_spot)
        )
        sign = Decimal("1") if leg["side"] == "BUY" else Decimal("-1")
        gross += sign * intrinsic * Decimal(qty)
        entry_charges += calculate_option_trade_charges(
            side=leg["side"], price=_dec(leg["entry_price"]) or Decimal("0"), quantity=qty
        ).total_charges_inr
        if leg["side"] == "BUY" and intrinsic > Decimal("0"):
            exercise_stt += calculate_option_exercise_stt(intrinsic_value=intrinsic, quantity=qty)
    net_paid = _dec(ev.net_debit_credit_inr) or Decimal("0")
    pnl = (gross - net_paid - entry_charges - exercise_stt).quantize(Decimal("0.01"))
    max_loss = _dec(ev.max_loss_per_lot_inr) or Decimal("0")
    r_multiple = float(pnl / max_loss) if max_loss > Decimal("0") else None
    return {
        "pnl_per_lot_inr": pnl,
        "r_multiple": r_multiple,
        "won": 1 if pnl > Decimal("0") else 0,
        "predicted_pop_pct": float(_dec(getattr(ev.pop, "pop_rank_pct", None)) or Decimal("0")),
        "predicted_ev_inr": _dec(ev.ev_per_lot_inr) or Decimal("0"),
        "actionable": bool(ev.actionable),
        "catalog_code": ev.template.catalog_code,
    }


async def run_generator_backtest(
    db: AsyncSession, *, user_id: uuid.UUID, request: BacktestRequest
) -> dict[str, Any]:
    from app.generator.calibration import summarize_buckets
    from app.generator.solver import GeneratorConstraints, evaluate_candidate, rank_and_pareto
    from app.generator.structures import build_chain_view, enumerate_structures, liquid_leg_keys

    underlying = request.underlying.strip().upper()
    profile = await get_or_create_risk_profile(db, user_id)
    capital = request.capital_inr or _dec(profile.capital_inr) or Decimal("50000")
    tier_budget = (capital * (_dec(profile.risk_per_trade_pct) or Decimal("0")) / Decimal("100")).quantize(
        Decimal("0.01")
    )
    constraints_payload = {
        "pop_target_pct": _num(request.pop_target_pct),
        "profit_target_pct": _num(request.profit_target_pct),
        "max_loss_pct": _num(request.max_loss_pct),
        "capital_inr": _money_str(capital),
        "tier_risk_budget_inr": _money_str(tier_budget),
        "horizon": request.horizon,
        "direction": request.direction,
        "payoff_type": request.payoff_type,
        "families": sorted({f.strip().upper() for f in (request.families or []) if f.strip()}) or None,
        "include_paper": bool(request.include_paper),
        "start_date": request.start_date.isoformat(),
        "end_date": request.end_date.isoformat(),
    }

    dataset = await load_dataset_from_recorded_history(
        db,
        underlying_name=underlying,
        start_date=request.start_date,
        end_date=request.end_date,
        include_paper=bool(request.include_paper),
    )
    bars = sorted(dataset.underlying_bars, key=lambda b: b.candle_ts_utc) if dataset is not None else []
    option_bar_count = sum(len(v) for v in dataset.option_bars_by_ts.values()) if dataset is not None else 0
    if dataset is None or len(bars) < 25:
        report = _insufficient_report(
            counts={
                "underlying_bars": len(bars),
                "option_bars": option_bar_count,
                "evaluations": 0,
                "settled": 0,
                "data_source": dataset.data_source if dataset is not None else None,
            }
        )
        return await _persist_backtest_run(
            db,
            user_id=user_id,
            underlying=underlying,
            request=request,
            constraints_payload=constraints_payload,
            report=report,
        )

    from app.core.config import get_settings
    from app.risk.profit_gates import is_small_account_profile

    settings = get_settings()
    if is_small_account_profile(profile) and capital < settings.small_account_capital_threshold_inr:
        ev_ratio = settings.small_account_expectancy_ratio
    else:
        ev_ratio = settings.min_expectancy_to_max_loss_ratio
    constraints = GeneratorConstraints(
        pop_target_pct=request.pop_target_pct,
        profit_target_pct=request.profit_target_pct,
        max_loss_pct=request.max_loss_pct,
        capital_inr=capital,
        ev_ratio_required=ev_ratio,
        cost_ratio_max=settings.cost_coverage_max_ratio,
        tier_risk_budget_inr=tier_budget,
        max_lots_cap=20,
        horizon=request.horizon,
        payoff_type=request.payoff_type,
        risk_per_trade_pct=_dec(profile.risk_per_trade_pct),
    )
    req_families = {f.strip().upper() for f in (request.families or []) if f.strip()} or None
    max_spread = min(_dec(profile.max_bid_ask_spread_pct) or MAX_SPREAD_CAP_PCT, MAX_SPREAD_CAP_PCT)

    window = PointInTimeWindow(dataset)
    # Sampling: first bar >= 09:30 IST per (day, expiry) + every 12th bar.
    samples: list[tuple[BrokerCandle, date]] = []
    seen_day_expiry: set[tuple[date, date]] = set()
    for idx, bar in enumerate(bars):
        visible = [o for o in window.visible_option_contracts(bar.candle_ts_utc) if o.has_two_sided_quote]
        if not visible:
            continue
        expiries = sorted({o.expiry_date for o in visible})
        ist_dt = to_ist(bar.candle_ts_utc)
        for expiry in expiries:
            key = (ist_dt.date(), expiry)
            first_of_day = key not in seen_day_expiry and ist_dt.time() >= time(9, 30)
            if first_of_day:
                seen_day_expiry.add(key)
                samples.append((bar, expiry))
        if idx % 12 == 0 and expiries:
            samples.append((bar, expiries[0]))
        if len(samples) >= MAX_EVALUATIONS:
            break
    samples = samples[:MAX_EVALUATIONS]

    settled: list[dict[str, Any]] = []
    evaluations = 0
    skipped = 0
    context_cache: dict[tuple[datetime, date], dict[str, Any]] = {}
    expiry_spot_cache: dict[date, Decimal | None] = {}
    for bar, expiry in samples:
        visible = [o for o in window.visible_option_contracts(bar.candle_ts_utc) if o.has_two_sided_quote]
        spot = bar.close_price
        ctx = pit_chain_context(
            visible, spot=spot, expiry_dt=expiry, as_of_utc=bar.candle_ts_utc, context_cache=context_cache
        )
        strikes = ctx.get("strikes") or []
        if not strikes:
            skipped += 1
            continue
        atm_strike = min((Decimal(str(r["strike_price"])) for r in strikes), key=lambda k: abs(k - spot))
        wrapper: dict[str, Any] = {
            "underlying_name": underlying,
            "expiry_date": expiry.isoformat(),
            "spot_price": str(spot),
            "atm_strike": str(atm_strike),
            "snapshot_ts_utc": to_utc(bar.candle_ts_utc).isoformat(),
            "provenance": "RECORDED",
            "strikes": strikes,
        }
        if ctx.get("max_pain") is not None:
            wrapper["max_pain_strike"] = str(ctx["max_pain"])
        if ctx.get("atm_iv") is not None:
            wrapper["atm_iv"] = str(ctx["atm_iv"])
        try:
            view = build_chain_view(wrapper, as_of_utc=bar.candle_ts_utc)
        except ValueError:
            skipped += 1
            continue
        liquid = liquid_leg_keys(
            view,
            max_spread_pct=max_spread,
            min_open_interest=MIN_OPEN_INTEREST,
            min_volume=MIN_VOLUME,
            min_liquidity_score=MIN_LIQUIDITY_SCORE,
        )
        templates = enumerate_structures(
            view,
            liquid=liquid,
            families=req_families,
            direction=request.direction,
            max_templates=400,
        )
        realized_vol = _daily_hv_pct(bars, bar.candle_ts_utc)
        evals: list[Any] = []
        for template in templates:
            spec = STRATEGY_BY_CODE.get(template.catalog_code)
            max_holding = int(getattr(spec, "max_holding_minutes", 240) or 240) if spec is not None else 240
            try:
                cand_ev = evaluate_candidate(
                    template,
                    view,
                    constraints,
                    realized_vol_pct=realized_vol,
                    regime_probs=None,
                    max_holding_minutes=max_holding,
                )
                if request.payoff_type == "CREDIT" and cand_ev.net_debit_credit_inr >= Decimal("0"):
                    continue
                if request.payoff_type == "DEBIT" and cand_ev.net_debit_credit_inr <= Decimal("0"):
                    continue
                evals.append(cand_ev)
            except Exception as exc:
                logger.info("popgen_backtest_eval_failed", template=template.label, error=str(exc))
                continue
        if not evals:
            skipped += 1
            continue
        evaluations += 1
        ranking = rank_and_pareto(evals, constraints)
        ranked = list(ranking.get("ranked") or [])
        chosen = ranked[0] if ranked else None
        if chosen is None:
            nearest = (ranking.get("feasibility") or {}).get("nearest") or {}
            nearest_idx = nearest.get("candidate_index") if isinstance(nearest, dict) else None
            if nearest_idx is not None and 0 <= int(nearest_idx) < len(evals):
                chosen = evals[int(nearest_idx)]
        if chosen is None:
            skipped += 1
            continue
        if expiry not in expiry_spot_cache:
            expiry_spot_cache[expiry] = _expiry_spot(bars, expiry)
        settle_spot = expiry_spot_cache[expiry]
        if settle_spot is None:
            skipped += 1
            continue
        outcome = _settle_candidate(chosen, settle_spot)
        if outcome is None:
            skipped += 1
            continue
        outcome["expiry_date"] = expiry.isoformat()
        outcome["bar_ts_utc"] = to_utc(bar.candle_ts_utc).isoformat()
        settled.append(outcome)

    folds_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for outcome in settled:
        folds_map[outcome["expiry_date"]].append(outcome)
    folds: list[dict[str, Any]] = []
    for expiry_iso in sorted(folds_map):
        rows = folds_map[expiry_iso]
        n = len(rows)
        wins = sum(r["won"] for r in rows)
        rs = [r["r_multiple"] for r in rows if r["r_multiple"] is not None]
        folds.append(
            {
                "expiry_date": expiry_iso,
                "n": n,
                "win_rate_pct": round(100.0 * wins / n, 2) if n else None,
                "mean_r": round(sum(rs) / len(rs), 4) if rs else None,
                "mean_pnl_inr": _money_str(sum((r["pnl_per_lot_inr"] for r in rows), Decimal("0")) / Decimal(n))
                if n
                else None,
                "predicted_pop_mean_pct": round(sum(r["predicted_pop_pct"] for r in rows) / n, 2) if n else None,
                "realised_win_rate_pct": round(100.0 * wins / n, 2) if n else None,
            }
        )
    pop_buckets = summarize_buckets([(r["predicted_pop_pct"], r["won"]) for r in settled]) if settled else []
    n_settled = len(settled)
    report = {
        "status": "OK" if n_settled >= MIN_SETTLED_FOR_OK else "INSUFFICIENT_DATA",
        "include_paper": bool(request.include_paper),
        "provenance_warning": (
            "Includes non-LIVE (PAPER/backfill) snapshots — results are exploratory only."
            if request.include_paper
            else None
        ),
        "counts": {
            "underlying_bars": len(bars),
            "option_bars": option_bar_count,
            "evaluations": evaluations,
            "settled": n_settled,
            "skipped": skipped,
            "data_source": dataset.data_source,
            "provenance_mix": dict(dataset.provenance_mix or {}),
        },
        "folds": folds,
        "pop_buckets": pop_buckets,
        "ev_predicted_vs_realised": {
            "predicted_ev_mean_inr": _money_str(
                sum((r["predicted_ev_inr"] for r in settled), Decimal("0")) / Decimal(n_settled)
            )
            if n_settled
            else None,
            "realised_mean_pnl_inr": _money_str(
                sum((r["pnl_per_lot_inr"] for r in settled), Decimal("0")) / Decimal(n_settled)
            )
            if n_settled
            else None,
            "n": n_settled,
        },
        "caveats": list(CAVEATS),
    }
    return await _persist_backtest_run(
        db,
        user_id=user_id,
        underlying=underlying,
        request=request,
        constraints_payload=constraints_payload,
        report=report,
    )


async def _persist_backtest_run(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    underlying: str,
    request: BacktestRequest,
    constraints_payload: dict[str, Any],
    report: dict[str, Any],
) -> dict[str, Any]:
    run = GeneratorRun(
        user_id=user_id,
        underlying_name=underlying,
        expiry_date=None,
        run_type="BACKTEST",
        preset=None,
        constraints={"resolved": constraints_payload, "context": {}},
        chain_snapshot_ts=None,
        chain_provenance="RECORDED",
        spot_price=None,
        status="COMPLETED",
        feasibility={
            "feasible": report.get("status") == "OK",
            "binding_constraint": None,
            "explanation": "",
            "nearest_candidate_id": None,
        },
        pareto=[],
        calibration={},
        evaluated_count=int((report.get("counts") or {}).get("evaluations") or 0),
        actionable_count=0,
        backtest_report=report,
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return {
        "run_id": str(run.id),
        "status": report.get("status"),
        "underlying": underlying,
        "start_date": request.start_date.isoformat(),
        "end_date": request.end_date.isoformat(),
        "constraints": constraints_payload,
        "report": report,
        "generated_at": to_utc(run.created_at).isoformat() if run.created_at else utc_now().isoformat(),
    }
