"""Shadow-ledger service: recording, settlement ticks and analytics queries.

Recording is strictly best-effort: every public write path swallows and logs
failures (inside a savepoint, so the caller's transaction is never poisoned)
— the ledger must never break paper or live trading.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.backtesting.charges import calculate_option_trade_charges
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import to_ist, utc_now
from app.models.shadow import ShadowCandidate
from app.shadow.settlement import DEFAULT_SLIPPAGE_BPS, settle_candidate
from app.strategies.registry import STRATEGY_BY_CODE

logger = get_logger(__name__)

MAX_MARK_PATH = 1000


def shadow_ledger_enabled() -> bool:
    return bool(getattr(get_settings(), "shadow_ledger_enabled", True))


def _dec_or_none(val: Any) -> Decimal | None:
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val))
    except Exception:
        return None


def decision_for_record(record: dict[str, Any]) -> str:
    """Map a generate_candidates record to a ledger decision."""
    status = str(record.get("status") or "").upper()
    feasible = bool(record.get("capital_feasible"))
    vetoes = list(record.get("veto_reasons") or [])
    if status == "CANDIDATE":
        return "TAKEN" if feasible else "CAPITAL_INFEASIBLE"
    if vetoes:
        return "VETOED"
    if not feasible:
        return "CAPITAL_INFEASIBLE"
    return "WAIT"


def extract_features(record: dict[str, Any]) -> dict[str, Any]:
    """Calibration feature snapshot from a candidate record.

    ``agreement`` is the fraction of scoring components at/above half marks
    (regime, liquidity, reward-to-risk, volatility fit, history, quant edge).
    ``cost_ratio`` is estimated round-trip statutory charges over max loss.
    """
    breakdown = record.get("score_breakdown") or {}
    quality = _dec_or_none(record.get("quality_score"))
    ev = _dec_or_none(record.get("expected_value_inr"))
    max_loss = _dec_or_none(record.get("max_loss_per_lot_inr"))
    pop = _dec_or_none(record.get("prob_of_profit_pct"))

    def _pts(key: str) -> float:
        try:
            return float(breakdown.get(key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    components = [
        _pts("regime_compatibility_pts") >= 20.0,
        _pts("liquidity_spread_pts") >= 12.0,
        _pts("reward_to_risk_pts") >= 10.0,
        _pts("volatility_fit_pts") >= 11.0,
        _pts("historical_expectancy_pts") >= 10.0,
        _pts("quant_edge_pts") > 0.0,
    ]
    agreement = round(sum(1 for c in components if c) / len(components), 4)

    ev_ratio = (
        float((ev / max_loss).quantize(Decimal("0.0001")))
        if (ev is not None and max_loss is not None and max_loss > Decimal("0"))
        else None
    )
    cost_ratio: float | None = None
    legs = record.get("legs") or []
    if legs and max_loss is not None and max_loss > Decimal("0"):
        try:
            round_trip = Decimal("0.00")
            for leg in legs:
                qty = int(leg.get("lot_size") or 0) * max(1, int(leg.get("lots") or 1))
                px = _dec_or_none(leg.get("entry_price")) or Decimal("0")
                if qty > 0 and px > Decimal("0"):
                    round_trip += calculate_option_trade_charges(
                        side=str(leg.get("side") or "BUY").upper(), price=px, quantity=qty
                    ).total_charges_inr
                    round_trip += calculate_option_trade_charges(
                        side="SELL" if str(leg.get("side") or "BUY").upper() == "BUY" else "BUY",
                        price=px,
                        quantity=qty,
                    ).total_charges_inr
            cost_ratio = float((round_trip / max_loss).quantize(Decimal("0.0001")))
        except Exception:
            cost_ratio = None

    return {
        "weighted_score": float(quality) if quality is not None else None,
        "agreement": agreement,
        "quality_score": float(quality) if quality is not None else None,
        "pop_pct": float(pop) if pop is not None else None,
        "ev_ratio": ev_ratio,
        "cost_ratio": cost_ratio,
        "reward_to_risk": float(_dec_or_none(record.get("reward_to_risk")) or Decimal("0")),
        "min_leg_liquidity_score": _pts("min_leg_liquidity_score"),
    }


async def record_candidate_dict(
    db: AsyncSession,
    record: dict[str, Any],
    *,
    source: str,
    user_id: uuid.UUID | None = None,
    market_regime: str | None = None,
    spot_price: Decimal | None = None,
    capital_inr: Decimal | None = None,
    risk_pct: Decimal | None = None,
    entry_ts: datetime | None = None,
) -> ShadowCandidate | None:
    """Persist one generated candidate. Never raises; returns None on failure."""
    if not shadow_ledger_enabled():
        return None
    try:
        candidate_ref = str(record.get("candidate_id") or "")
        async with db.begin_nested():
            if candidate_ref:
                existing = await db.scalar(
                    select(ShadowCandidate).where(
                        ShadowCandidate.candidate_ref == candidate_ref,
                        ShadowCandidate.source == source,
                    )
                )
                if existing is not None:
                    return existing
            row = ShadowCandidate(
                user_id=user_id,
                candidate_ref=candidate_ref,
                source=source,
                underlying_name=str(record.get("underlying_name") or "NIFTY").upper(),
                strategy_code=str(record.get("strategy_code") or "UNKNOWN").upper(),
                market_regime=str(market_regime or record.get("market_regime") or "UNKNOWN").upper(),
                direction=str(record.get("direction") or "NEUTRAL").upper(),
                decision=decision_for_record(record),
                executed=False,
                veto_reasons=list(record.get("veto_reasons") or []),
                entry_rule_failures=list(record.get("entry_rule_failures") or []),
                quality_score=_dec_or_none(record.get("quality_score")),
                expected_value_inr=_dec_or_none(record.get("expected_value_inr")),
                prob_of_profit_pct=_dec_or_none(record.get("prob_of_profit_pct")),
                max_loss_per_lot_inr=_dec_or_none(record.get("max_loss_per_lot_inr")),
                max_profit_per_lot_inr=_dec_or_none(record.get("max_profit_per_lot_inr")),
                reward_to_risk=_dec_or_none(record.get("reward_to_risk")),
                suggested_lots=int(record.get("suggested_lots") or 0),
                capital_inr=capital_inr,
                risk_pct=risk_pct,
                spot_price=spot_price,
                features=extract_features(record),
                legs=list(record.get("legs") or []),
                stop_loss_price=_dec_or_none(record.get("stop_loss_price")),
                target_price=_dec_or_none(record.get("target_price")),
                holding_mode=str(record.get("holding_mode") or "INTRADAY").upper(),
                entry_ts=entry_ts or utc_now(),
                status="OPEN",
                settlement_marks={},
                mark_path=[],
            )
            db.add(row)
            await db.flush()
            return row
    except Exception:
        logger.warning("shadow_record_failed", source=source, exc_info=True)
        return None


async def record_generated_candidates(
    db: AsyncSession,
    result: dict[str, Any] | list[dict[str, Any]],
    *,
    source: str,
    user_id: uuid.UUID | None = None,
    capital_inr: Decimal | None = None,
    risk_pct: Decimal | None = None,
    regime_by_symbol: dict[str, str] | None = None,
    spot_by_symbol: dict[str, Decimal] | None = None,
) -> int:
    """Record every candidate from a generate_candidates result (or record list).

    Never raises; returns the number of rows recorded.
    """
    recorded = 0
    try:
        if isinstance(result, dict):
            records = list(result.get("candidates") or [])
            regime = str(result.get("market_regime") or "") or None
            spot = _dec_or_none(result.get("spot_price"))
            for record in records:
                row = await record_candidate_dict(
                    db,
                    record,
                    source=source,
                    user_id=user_id,
                    market_regime=regime,
                    spot_price=spot,
                    capital_inr=capital_inr,
                    risk_pct=risk_pct,
                )
                if row is not None:
                    recorded += 1
        else:
            for record in result:
                sym = str(record.get("underlying_name") or "").upper()
                row = await record_candidate_dict(
                    db,
                    record,
                    source=source,
                    user_id=user_id,
                    market_regime=(regime_by_symbol or {}).get(sym),
                    spot_price=(spot_by_symbol or {}).get(sym),
                    capital_inr=capital_inr,
                    risk_pct=risk_pct,
                )
                if row is not None:
                    recorded += 1
    except Exception:
        logger.warning("shadow_record_generated_failed", source=source, exc_info=True)
    return recorded


async def mark_executed(db: AsyncSession, candidate_refs: list[str]) -> int:
    """Flag ledger rows whose candidates were actually executed. Never raises."""
    refs = [r for r in candidate_refs if r]
    if not refs:
        return 0
    try:
        async with db.begin_nested():
            res = await db.execute(
                update(ShadowCandidate)
                .where(ShadowCandidate.candidate_ref.in_(refs), ShadowCandidate.executed.is_(False))
                .values(executed=True)
            )
            return int(res.rowcount or 0)
    except Exception:
        logger.warning("shadow_mark_executed_failed", exc_info=True)
        return 0


def _parse_mark_path(raw_path: list[Any]) -> list[dict[str, Any]]:
    path: list[dict[str, Any]] = []
    for snap in raw_path or []:
        if not isinstance(snap, dict):
            continue
        try:
            ts = datetime.fromisoformat(str(snap.get("ts")))
        except (TypeError, ValueError):
            continue
        marks: dict[str, tuple[Decimal, Decimal]] = {}
        for sym, pair in (snap.get("marks") or {}).items():
            try:
                marks[str(sym)] = (Decimal(str(pair[0])), Decimal(str(pair[1])))
            except Exception:
                logger.debug("shadow_mark_parse_failed")
                continue
        spot = _dec_or_none(snap.get("spot"))
        path.append({"ts": ts, "spot": spot, "marks": marks})
    return path


async def settle_due_candidates(
    db: AsyncSession,
    *,
    marks_by_symbol: dict[str, tuple[Decimal, Decimal]],
    spot_by_underlying: dict[str, Decimal],
    now_utc: datetime | None = None,
    slippage_bps: Decimal = DEFAULT_SLIPPAGE_BPS,
    limit: int = 500,
) -> dict[str, int]:
    """Append the latest marks to open candidates and settle any that trigger.

    Never raises per-candidate; returns settled/expired/open counts.
    """
    now = now_utc or utc_now()
    counts = {"settled": 0, "expired_no_data": 0, "open": 0}
    if not shadow_ledger_enabled():
        return counts
    try:
        rows = list(
            (
                await db.scalars(
                    select(ShadowCandidate)
                    .where(ShadowCandidate.status == "OPEN")
                    .order_by(ShadowCandidate.entry_ts.asc())
                    .limit(limit)
                )
            ).all()
        )
    except Exception:
        logger.warning("shadow_settle_load_failed", exc_info=True)
        return counts
    for row in rows:
        row_id = row.id
        try:
            async with db.begin_nested():
                legs = list(row.legs or [])
                symbols = [str(leg.get("trading_symbol") or "") for leg in legs]
                snap_marks = {s: marks_by_symbol[s] for s in symbols if s in marks_by_symbol}
                spot = spot_by_underlying.get(row.underlying_name)
                if snap_marks or spot is not None:
                    path = list(row.mark_path or [])
                    path.append(
                        {
                            "ts": now.isoformat(),
                            "spot": str(spot) if spot is not None else None,
                            "marks": {s: [str(b), str(a)] for s, (b, a) in snap_marks.items()},
                        }
                    )
                    row.mark_path = path[-MAX_MARK_PATH:]
                spec = STRATEGY_BY_CODE.get(row.strategy_code)
                result = settle_candidate(
                    legs=legs,
                    entry_ts=row.entry_ts,
                    price_path=_parse_mark_path(list(row.mark_path or [])),
                    strategy_code=row.strategy_code,
                    holding_mode=row.holding_mode,
                    stop_loss_price=row.stop_loss_price,
                    target_price=row.target_price,
                    max_loss_per_lot_inr=row.max_loss_per_lot_inr,
                    suggested_lots=row.suggested_lots,
                    max_holding_minutes=int(spec.max_holding_minutes) if spec is not None else None,
                    slippage_bps=slippage_bps,
                )
                if result is not None:
                    row.status = "SETTLED"
                    row.exit_reason = result.exit_reason
                    row.exit_ts = result.exit_ts
                    row.gross_pnl_inr = result.gross_pnl_inr
                    row.charges_inr = result.charges_inr
                    row.slippage_inr = result.slippage_inr
                    row.net_pnl_inr = result.net_pnl_inr
                    row.r_multiple = result.r_multiple
                    row.settled_at = now
                    row.settlement_marks = {"lots_settled": result.lots_settled, **result.exit_marks}
                    counts["settled"] += 1
                else:
                    expiries = [
                        str(leg.get("expiry_date") or "")[:10] for leg in legs if leg.get("expiry_date")
                    ]
                    nearest = min(expiries) if expiries else None
                    stale_cutoff = now - timedelta(days=1)
                    last_mark_ts = None
                    if row.mark_path:
                        try:
                            last_mark_ts = datetime.fromisoformat(str(row.mark_path[-1].get("ts")))
                        except (TypeError, ValueError):
                            last_mark_ts = None
                    entry_ts = row.entry_ts
                    if entry_ts is not None and entry_ts.tzinfo is None:
                        entry_ts = entry_ts.replace(tzinfo=UTC)
                    if (
                        nearest is not None
                        and to_ist(now).date().isoformat() > nearest
                        and (last_mark_ts is None or last_mark_ts < stale_cutoff)
                        and entry_ts is not None
                        and entry_ts < stale_cutoff
                    ):
                        row.status = "EXPIRED_NO_DATA"
                        row.settled_at = now
                        counts["expired_no_data"] += 1
                    else:
                        counts["open"] += 1
                await db.flush()
        except Exception:
            logger.warning("shadow_settle_candidate_failed", candidate_id=str(row_id), exc_info=True)
    return counts


async def _settled_rows(db: AsyncSession) -> list[ShadowCandidate]:
    return list(
        (
            await db.scalars(
                select(ShadowCandidate)
                .where(ShadowCandidate.status == "SETTLED")
                .order_by(ShadowCandidate.entry_ts.asc())
            )
        ).all()
    )


def _group_stats(rows: list[ShadowCandidate]) -> dict[str, Any]:
    rs = [float(r.r_multiple) for r in rows if r.r_multiple is not None]
    nets = [float(r.net_pnl_inr) for r in rows if r.net_pnl_inr is not None]
    wins_r = sum(x for x in rs if x > 0)
    losses_r = abs(sum(x for x in rs if x < 0))
    return {
        "n_settled": len(rows),
        "expectancy_r": round(sum(rs) / len(rs), 4) if rs else None,
        "expectancy_inr": round(sum(nets) / len(nets), 2) if nets else None,
        "win_rate": round(sum(1 for x in rs if x > 0) / len(rs), 4) if rs else None,
        "profit_factor_r": round(wins_r / losses_r, 4) if losses_r > 0 else None,
    }


async def expectancy_by_strategy_regime(db: AsyncSession) -> list[dict[str, Any]]:
    """Settled counterfactual expectancy grouped by strategy and regime."""
    rows = await _settled_rows(db)
    groups: dict[tuple[str, str], list[ShadowCandidate]] = {}
    for row in rows:
        groups.setdefault((row.strategy_code, row.market_regime), []).append(row)
    out = []
    for (code, regime), grp in sorted(groups.items()):
        out.append({"strategy_code": code, "market_regime": regime, **_group_stats(grp)})
    return out


async def veto_precision(db: AsyncSession) -> dict[str, Any]:
    """Veto quality: how often vetoed candidates would have lost, and veto value.

    ``veto_precision`` = P(R < 0 | vetoed); ``veto_value_r`` = −mean R of
    vetoed candidates (positive means the vetoes saved money).
    """
    rows = await _settled_rows(db)
    by_decision: dict[str, list[ShadowCandidate]] = {}
    for row in rows:
        by_decision.setdefault(row.decision, []).append(row)
    vetoed = by_decision.get("VETOED", [])
    vetoed_rs = [float(r.r_multiple) for r in vetoed if r.r_multiple is not None]
    precision = (
        round(sum(1 for x in vetoed_rs if x < 0) / len(vetoed_rs), 4) if vetoed_rs else None
    )
    veto_value = round(-(sum(vetoed_rs) / len(vetoed_rs)), 4) if vetoed_rs else None
    return {
        "vetoed_n": len(vetoed),
        "veto_precision": precision,
        "veto_value_r": veto_value,
        "vetoed_expectancy_r": round(sum(vetoed_rs) / len(vetoed_rs), 4) if vetoed_rs else None,
        "by_decision": {d: _group_stats(grp) for d, grp in sorted(by_decision.items())},
    }


async def compute_veto_precision(
    db: AsyncSession,
    *,
    agent_key: str | None = None,
    veto_events: list[dict[str, Any]] | None = None,
    lookback_days: int = 90,
) -> dict[str, Any]:
    """Per-agent veto precision from settled shadow counterfactuals.

    Adapter for the AI scoreboard: a veto "save" is a vetoed candidate whose
    counterfactual R < 0. When ``agent_key`` is given, only vetoed rows whose
    recorded veto reasons reference that agent are counted (best available
    attribution — the ledger stores veto reasons, not per-agent veto votes).
    """
    rows = await _settled_rows(db)
    cutoff = utc_now() - timedelta(days=max(lookback_days, 1))
    vetoed = [
        r
        for r in rows
        if r.decision == "VETOED" and r.r_multiple is not None and r.entry_ts >= cutoff
    ]
    if agent_key:
        needle = agent_key.lower()
        vetoed = [
            r
            for r in vetoed
            if any(needle in str(reason).lower() for reason in (r.veto_reasons or []))
        ]
    evaluated = len(vetoed)
    saves = sum(1 for r in vetoed if float(r.r_multiple) < 0)
    precision_pct = round((saves / evaluated) * 100.0, 1) if evaluated else None
    return {
        "evaluated": evaluated,
        "veto_saves": saves,
        "veto_precision_pct": precision_pct,
        "agent_key": agent_key,
    }


async def calibration_dataset(db: AsyncSession) -> list[dict[str, Any]]:
    """Settled rows as calibration/meta-label training data (label: R > 0)."""
    rows = await _settled_rows(db)
    out: list[dict[str, Any]] = []
    for row in rows:
        if row.r_multiple is None:
            continue
        out.append(
            {
                "features": dict(row.features or {}),
                "label": 1 if row.r_multiple > Decimal("0") else 0,
                "r_multiple": float(row.r_multiple),
                "day": to_ist(row.entry_ts).date().isoformat(),
                "decision": row.decision,
                "strategy_code": row.strategy_code,
                "market_regime": row.market_regime,
            }
        )
    return out


async def shadow_summary(db: AsyncSession) -> dict[str, Any]:
    """Ledger overview for the API: counts, expectancy, veto quality, calibration."""
    from app.shadow.calibration import MIN_SETTLED_OUTCOMES, active_calibrator_state

    all_rows = list((await db.scalars(select(ShadowCandidate))).all())
    by_status: dict[str, int] = {}
    by_decision: dict[str, int] = {}
    for row in all_rows:
        by_status[row.status] = by_status.get(row.status, 0) + 1
        by_decision[row.decision] = by_decision.get(row.decision, 0) + 1
    settled_n = by_status.get("SETTLED", 0)
    state = active_calibrator_state()
    return {
        "total_candidates": len(all_rows),
        "by_status": by_status,
        "by_decision": by_decision,
        "expectancy_by_strategy_regime": await expectancy_by_strategy_regime(db),
        "veto_precision": await veto_precision(db),
        "calibration": {
            "settled_outcomes": settled_n,
            "min_required": MIN_SETTLED_OUTCOMES,
            "active": state is not None,
            "method": (state or {}).get("method"),
            "brier_skill": (state or {}).get("brier_skill"),
            "trained_at": (state or {}).get("trained_at"),
        },
    }
