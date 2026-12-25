"""Shadow-ledger service: recording, settlement ticks and analytics queries.

Recording is strictly best-effort: every public write path swallows and logs
failures (inside a savepoint, so the caller's transaction is never poisoned)
— the ledger must never break paper or live trading.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.backtesting.charges import calculate_option_trade_charges
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import to_ist, utc_now
from app.models.shadow import ShadowCandidate
from app.shadow.settlement import DEFAULT_SLIPPAGE_BPS, EXPIRED_NO_DATA_REASON, settle_candidate
from app.strategies.registry import STRATEGY_BY_CODE

logger = get_logger(__name__)

_SYMBOL_EXPIRY_RE = re.compile(r"(\d{2})([A-Z]{3})(\d{2})\d+(?:CE|PE)$")
_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


def _infer_leg_expiries(legs: list[Any]) -> list[str]:
    """Return ISO YYYY-MM-DD expiries from leg expiry_date or option trading_symbol."""
    out: list[str] = []
    for leg in legs:
        if not isinstance(leg, dict):
            continue
        raw = str(leg.get("expiry_date") or "")[:10]
        if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
            out.append(raw)
            continue
        sym = str(leg.get("trading_symbol") or "").upper()
        match = _SYMBOL_EXPIRY_RE.search(sym)
        if match:
            day_s, mon_s, yr_s = match.groups()
            month = _MONTH_MAP.get(mon_s)
            if month:
                try:
                    out.append(date(2000 + int(yr_s), month, int(day_s)).isoformat())
                except ValueError:
                    pass
    return out

# H8: ~20k snapshots at the 3-minute tick cadence ≈ 62 trading days of marks.
# A candidate whose path would exceed the cap is expired as EXPIRED_NO_DATA
# rather than settled on a silently truncated replay window.
MAX_MARK_PATH = 20000

# M10: OPEN rows older than this (calendar days ≈ 5 trading days) without a
# settlement are expired as EXPIRED_NO_DATA so stuck rows cannot starve the
# settlement queue.
MAX_OPEN_AGE_DAYS = 7

_CALIBRATOR_LOAD_ATTEMPTED = False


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

    intel_tags = record.get("intel_tags") or {}
    # L2: weighted_score is the rank score (quality minus small-account leg
    # penalty), not a duplicate of quality_score.
    rank = _dec_or_none(record.get("rank_score"))
    weighted = rank if rank is not None else quality
    _sb = record.get("score_breakdown") if isinstance(record.get("score_breakdown"), dict) else {}
    features: dict[str, Any] = {
        "weighted_score": float(weighted) if weighted is not None else None,
        "agreement": agreement,
        "quality_score": float(quality) if quality is not None else None,
        "pop_pct": float(pop) if pop is not None else None,
        "ev_ratio": ev_ratio,
        "cost_ratio": cost_ratio,
        "reward_to_risk": float(_dec_or_none(record.get("reward_to_risk")) or Decimal("0")),
        "min_leg_liquidity_score": _pts("min_leg_liquidity_score"),
        # Institutional conditioner tags (E1/E5): recorded for ledger
        # measurement; not part of the calibration FEATURE_NAMES until
        # settled evidence justifies promotion.
        "intel_fii_flow_score": intel_tags.get("fii_flow_score"),
        "intel_fii_positioning_bucket": intel_tags.get("fii_positioning_bucket"),
        "intel_fii_age_trading_days": intel_tags.get("fii_age_trading_days"),
        "intel_intraday_oi_buildup": intel_tags.get("intraday_oi_buildup"),
        "intel_futures_basis_pts": intel_tags.get("futures_basis_pts"),
        "intel_max_pain_dist_pct": intel_tags.get("max_pain_dist_pct"),
        "intel_event_risk_active": intel_tags.get("event_risk_active"),
        # Calibration in force when the candidate was generated (paper
        # EV>0 vs live 15%/20%), so settled shadow evidence can be split
        # by the gate that admitted it. JSON features: no migration.
        "ev_hurdle_ratio": record.get("ev_hurdle_ratio", _sb.get("ev_hurdle_ratio")),
        "ev_calibration_mode": record.get("ev_calibration_mode", _sb.get("ev_calibration_mode")),
        "execution_mode": record.get("execution_mode"),
    }
    # Additive: generator-supplied extra features (POP components, density
    # method, run linkage) merge into the snapshot so settled POP outcomes
    # can train calibration.
    extra_features = record.get("extra_features")
    if isinstance(extra_features, dict):
        features.update(extra_features)
    return features


def _leg_signature_parts(legs: list[Any]) -> list[str]:
    parts: list[str] = []
    for leg in legs or []:
        if not isinstance(leg, dict):
            continue
        parts.append(
            "|".join(
                [
                    str(leg.get("trading_symbol") or "").upper(),
                    str(leg.get("option_type") or "").upper(),
                    str(leg.get("strike_price") or ""),
                    str(leg.get("side") or "").upper(),
                    str(leg.get("expiry_date") or "")[:10],
                ]
            )
        )
    return sorted(parts)


def setup_signature(
    *,
    strategy_code: str,
    underlying_name: str,
    legs: list[Any],
    entry_day_ist: date,
    decision: str,
    direction: str,
    holding_mode: str,
    veto_reasons: list[Any] | None = None,
) -> str:
    """C4: identity of one independent evidence unit.

    Same strategy + same legs + same IST day + same decision-relevant state
    (decision, direction, holding mode, veto set) = the same setup scanned
    again, not a new independent trade.
    """
    payload = "|".join(
        [
            strategy_code.strip().upper(),
            underlying_name.strip().upper(),
            entry_day_ist.isoformat(),
            decision.strip().upper(),
            direction.strip().upper(),
            holding_mode.strip().upper(),
            ",".join(sorted(str(v) for v in (veto_reasons or []))),
            ";".join(_leg_signature_parts(legs)),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def row_setup_signature(row: ShadowCandidate) -> str:
    """Setup signature for a persisted row (stored value wins; else recompute)."""
    stored = (row.features or {}).get("setup_signature")
    if stored:
        return str(stored)
    entry_day = to_ist(row.entry_ts).date() if row.entry_ts is not None else date.min
    return setup_signature(
        strategy_code=row.strategy_code,
        underlying_name=row.underlying_name,
        legs=list(row.legs or []),
        entry_day_ist=entry_day,
        decision=row.decision,
        direction=row.direction,
        holding_mode=row.holding_mode,
        veto_reasons=list(row.veto_reasons or []),
    )


def _is_options_record(record: dict[str, Any]) -> bool:
    """C2: only option baskets belong in the shadow ledger."""
    asset_class = str(record.get("asset_class") or "").upper()
    if asset_class and asset_class != "OPTIONS":
        return False
    legs = record.get("legs") or []
    if legs and any(
        str(leg.get("option_type") or "").upper() not in {"CE", "PE"}
        for leg in legs
        if isinstance(leg, dict)
    ):
        return False
    return True


async def _find_setup_duplicate(
    db: AsyncSession,
    *,
    signature: str,
    source: str,
    strategy_code: str,
    underlying_name: str,
    entry_day_ist: date,
    user_id: uuid.UUID | None = None,
) -> ShadowCandidate | None:
    day_start_ist = datetime.combine(entry_day_ist, time.min, tzinfo=to_ist(utc_now()).tzinfo)
    day_start_utc = day_start_ist.astimezone(UTC)
    day_end_utc = day_start_utc + timedelta(days=1)
    rows = list(
        (
            await db.scalars(
                select(ShadowCandidate)
                .where(
                    ShadowCandidate.source == source,
                    ShadowCandidate.strategy_code == strategy_code,
                    ShadowCandidate.underlying_name == underlying_name,
                    ShadowCandidate.entry_ts >= day_start_utc,
                    ShadowCandidate.entry_ts < day_end_utc,
                )
                .order_by(ShadowCandidate.entry_ts.asc())
            )
        ).all()
    )
    for row in rows:
        # Per-user isolation (H-17): another user's identical setup is a
        # distinct ledger fact, never this user's duplicate.
        if user_id is not None and row.user_id is not None and row.user_id != user_id:
            continue
        if row_setup_signature(row) == signature:
            return row
    return None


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
    """Persist one generated candidate. Never raises; returns None on failure.

    C2: non-OPTIONS candidates are not recorded. C4: a repeat scan of the
    same setup on the same IST day updates the existing row (latest
    decision/features/candidate_ref) instead of creating independent
    evidence; the first scan's entry_ts and legs are kept.
    """
    if not shadow_ledger_enabled():
        return None
    try:
        if not _is_options_record(record):
            return None
        candidate_ref = str(record.get("candidate_id") or "")
        eff_entry_ts = entry_ts or utc_now()
        if eff_entry_ts.tzinfo is None:
            eff_entry_ts = eff_entry_ts.replace(tzinfo=UTC)
        decision = decision_for_record(record)
        strategy_code = str(record.get("strategy_code") or "UNKNOWN").upper()
        underlying_name = str(record.get("underlying_name") or "NIFTY").upper()
        holding_mode = str(record.get("holding_mode") or "INTRADAY").upper()
        signature = setup_signature(
            strategy_code=strategy_code,
            underlying_name=underlying_name,
            legs=list(record.get("legs") or []),
            entry_day_ist=to_ist(eff_entry_ts).date(),
            decision=decision,
            direction=str(record.get("direction") or "NEUTRAL").upper(),
            holding_mode=holding_mode,
            veto_reasons=list(record.get("veto_reasons") or []),
        )
        features = extract_features(record)
        features["setup_signature"] = signature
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
            # C4/H-17: repeated scans of the same setup on the same IST
            # day are one shadow sample. Dedupe on the setup signature
            # (scoped to this user), updating the OPEN row with the
            # latest scan state instead of inserting a duplicate.
            duplicate = await _find_setup_duplicate(
                db,
                signature=signature,
                source=source,
                strategy_code=strategy_code,
                underlying_name=underlying_name,
                entry_day_ist=to_ist(eff_entry_ts).date(),
                user_id=user_id,
            )
            if duplicate is not None:
                if duplicate.status == "OPEN":
                    seen_refs = list((duplicate.features or {}).get("candidate_refs_seen") or [])
                    if candidate_ref and candidate_ref not in seen_refs:
                        seen_refs.append(candidate_ref)
                    features["candidate_refs_seen"] = seen_refs
                    duplicate.candidate_ref = candidate_ref or duplicate.candidate_ref
                    duplicate.decision = decision
                    duplicate.veto_reasons = list(record.get("veto_reasons") or [])
                    duplicate.entry_rule_failures = list(record.get("entry_rule_failures") or [])
                    duplicate.quality_score = _dec_or_none(record.get("quality_score"))
                    duplicate.expected_value_inr = _dec_or_none(record.get("expected_value_inr"))
                    duplicate.prob_of_profit_pct = _dec_or_none(record.get("prob_of_profit_pct"))
                    duplicate.max_loss_per_lot_inr = _dec_or_none(record.get("max_loss_per_lot_inr"))
                    duplicate.max_profit_per_lot_inr = _dec_or_none(record.get("max_profit_per_lot_inr"))
                    duplicate.reward_to_risk = _dec_or_none(record.get("reward_to_risk"))
                    duplicate.suggested_lots = int(record.get("suggested_lots") or 0)
                    duplicate.stop_loss_price = _dec_or_none(record.get("stop_loss_price"))
                    duplicate.target_price = _dec_or_none(record.get("target_price"))
                    duplicate.features = features
                    await db.flush()
                return duplicate
            row = ShadowCandidate(
                user_id=user_id,
                candidate_ref=candidate_ref,
                source=source,
                underlying_name=underlying_name,
                strategy_code=strategy_code,
                market_regime=str(market_regime or record.get("market_regime") or "UNKNOWN").upper(),
                direction=str(record.get("direction") or "NEUTRAL").upper(),
                decision=decision,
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
                features=features,
                legs=list(record.get("legs") or []),
                stop_loss_price=_dec_or_none(record.get("stop_loss_price")),
                target_price=_dec_or_none(record.get("target_price")),
                holding_mode=holding_mode,
                entry_ts=eff_entry_ts,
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


async def mark_executed(
    db: AsyncSession,
    candidate_refs: list[str],
    *,
    journal_linkage: dict[str, str] | None = None,
) -> int:
    """Flag ledger rows whose candidates were actually executed. Never raises.

    ``journal_linkage`` maps candidate_ref -> paper basket_id (or order id)
    so validation can join TradeJournal realized PnL to the executed
    candidate (H4). Stored in ``settlement_marks["journal_basket_id"]``.
    """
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
            updated = int(cast("CursorResult[Any]", res).rowcount or 0)
            if journal_linkage:
                rows = list(
                    (
                        await db.scalars(
                            select(ShadowCandidate).where(
                                ShadowCandidate.candidate_ref.in_(list(journal_linkage))
                            )
                        )
                    ).all()
                )
                for row in rows:
                    basket_id = journal_linkage.get(row.candidate_ref)
                    if basket_id:
                        marks = dict(row.settlement_marks or {})
                        marks["journal_basket_id"] = str(basket_id)
                        row.settlement_marks = marks
                await db.flush()
            return updated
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
    # M6: load the persisted calibrator once per process so a restart does
    # not silently disable the calibrated gate until a manual retrain.
    global _CALIBRATOR_LOAD_ATTEMPTED
    if not _CALIBRATOR_LOAD_ATTEMPTED:
        _CALIBRATOR_LOAD_ATTEMPTED = True
        try:
            from app.shadow.calibration import active_calibrator_state, load_active_calibrator

            if active_calibrator_state() is None:
                await load_active_calibrator(db)
        except Exception:
            logger.warning("shadow_calibrator_lazy_load_failed", exc_info=True)
    # M10: age-expire stuck OPEN rows first, in their own pass, so they can
    # never starve the limited settlement queue. A row is stuck when it is
    # older than MAX_OPEN_AGE_DAYS, has received no mark in the last 2 days,
    # and can no longer settle: its legs carry no expiry, or its nearest
    # expiry is already past. Rows with a future expiry stay settleable
    # (expiry settlement needs only an expiry-day spot).
    try:
        age_cutoff = now - timedelta(days=MAX_OPEN_AGE_DAYS)
        stale_mark_cutoff = now - timedelta(days=2)
        today_ist = to_ist(now).date()
        async with db.begin_nested():
            aged_rows = list(
                (
                    await db.scalars(
                        select(ShadowCandidate).where(
                            ShadowCandidate.status == "OPEN",
                            ShadowCandidate.entry_ts < age_cutoff,
                        )
                    )
                ).all()
            )
            for aged in aged_rows:
                expiries = _infer_leg_expiries(list(aged.legs or []))
                nearest_expiry = min(expiries) if expiries else None
                if nearest_expiry is not None and nearest_expiry >= today_ist.isoformat():
                    continue
                last_mark_ts: datetime | None = None
                if aged.mark_path:
                    try:
                        last_mark_ts = datetime.fromisoformat(str(aged.mark_path[-1].get("ts")))
                        if last_mark_ts.tzinfo is None:
                            last_mark_ts = last_mark_ts.replace(tzinfo=UTC)
                    except (TypeError, ValueError):
                        last_mark_ts = None
                if last_mark_ts is None or last_mark_ts < stale_mark_cutoff:
                    aged.status = "EXPIRED_NO_DATA"
                    aged.settled_at = now
                    counts["expired_no_data"] += 1
            await db.flush()
    except Exception:
        logger.warning("shadow_age_expiry_failed", exc_info=True)
    try:
        # Reserve up to half the settlement batch for POP_GENERATOR so large
        # PAPER backlogs cannot permanently starve POP calibration evidence.
        pop_cap = min(200, max(1, limit // 2))
        pop_rows = list(
            (
                await db.scalars(
                    select(ShadowCandidate)
                    .where(
                        ShadowCandidate.status == "OPEN",
                        ShadowCandidate.source == "POP_GENERATOR",
                    )
                    .order_by(ShadowCandidate.entry_ts.asc())
                    .limit(pop_cap)
                )
            ).all()
        )
        pop_ids = {r.id for r in pop_rows}
        other_rows = list(
            (
                await db.scalars(
                    select(ShadowCandidate)
                    .where(ShadowCandidate.status == "OPEN")
                    .order_by(ShadowCandidate.entry_ts.asc())
                    .limit(max(1, limit - len(pop_rows)))
                )
            ).all()
        )
        rows = pop_rows + [r for r in other_rows if r.id not in pop_ids]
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
                truncated = bool((row.settlement_marks or {}).get("mark_path_truncated"))
                if snap_marks or spot is not None:
                    path = list(row.mark_path or [])
                    path.append(
                        {
                            "ts": now.isoformat(),
                            "spot": str(spot) if spot is not None else None,
                            "marks": {s: [str(b), str(a)] for s, (b, a) in snap_marks.items()},
                        }
                    )
                    if len(path) > MAX_MARK_PATH:
                        truncated = True
                        path = path[-MAX_MARK_PATH:]
                        marks_meta = dict(row.settlement_marks or {})
                        marks_meta["mark_path_truncated"] = True
                        row.settlement_marks = marks_meta
                    row.mark_path = path
                if truncated:
                    # H8: never settle on a truncated replay window.
                    row.status = "EXPIRED_NO_DATA"
                    row.settled_at = now
                    counts["expired_no_data"] += 1
                    await db.flush()
                    continue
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
                if result is not None and result.exit_reason == EXPIRED_NO_DATA_REASON:
                    row.status = "EXPIRED_NO_DATA"
                    row.settled_at = now
                    counts["expired_no_data"] += 1
                elif result is not None:
                    row.status = "SETTLED"
                    row.exit_reason = result.exit_reason
                    row.exit_ts = result.exit_ts
                    row.gross_pnl_inr = result.gross_pnl_inr
                    row.charges_inr = result.charges_inr
                    row.slippage_inr = result.slippage_inr
                    row.net_pnl_inr = result.net_pnl_inr
                    row.r_multiple = result.r_multiple
                    row.settled_at = now
                    prior_marks = dict(row.settlement_marks or {})
                    row.settlement_marks = {
                        **prior_marks,
                        "lots_settled": result.lots_settled,
                        **result.exit_marks,
                        "entry_fills": result.entry_marks or {},
                    }
                    counts["settled"] += 1
                else:
                    expiries = _infer_leg_expiries(legs)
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
    """Group expectancy with explicit denominators (M7).

    ``expectancy_r``/``profit_factor_r`` divide by ``n_with_r``;
    ``expectancy_inr``/``win_rate`` divide by ``n_with_pnl`` (a win is
    net PnL > 0, which coincides with R > 0 whenever R exists).
    ``n_without_r`` surfaces settled rows excluded from R statistics.
    """
    rs = [float(r.r_multiple) for r in rows if r.r_multiple is not None]
    nets = [float(r.net_pnl_inr) for r in rows if r.net_pnl_inr is not None]
    wins_r = sum(x for x in rs if x > 0)
    losses_r = abs(sum(x for x in rs if x < 0))
    return {
        "n_settled": len(rows),
        "n_with_r": len(rs),
        "n_with_pnl": len(nets),
        "n_without_r": len(rows) - len(rs),
        "expectancy_r": round(sum(rs) / len(rs), 4) if rs else None,
        "expectancy_inr": round(sum(nets) / len(nets), 2) if nets else None,
        "win_rate": round(sum(1 for x in nets if x > 0) / len(nets), 4) if nets else None,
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
    saves = sum(1 for r in vetoed if r.r_multiple is not None and float(r.r_multiple) < 0)
    precision_pct = round((saves / evaluated) * 100.0, 1) if evaluated else None
    return {
        "evaluated": evaluated,
        "veto_saves": saves,
        "veto_precision_pct": precision_pct,
        "agent_key": agent_key,
    }


async def calibration_dataset(db: AsyncSession) -> list[dict[str, Any]]:
    """Settled rows as calibration/meta-label training data (label: R > 0).

    C4: rows are deduped by setup signature (earliest entry kept) so legacy
    scan duplicates cannot inflate the evidence count. H6: ``exit_day``
    (IST) is carried so meta-label CV can purge by label interval.
    """
    rows = await _settled_rows(db)
    out: list[dict[str, Any]] = []
    seen_signatures: set[str] = set()
    for row in rows:
        if row.r_multiple is None:
            continue
        signature = row_setup_signature(row)
        if signature in seen_signatures:
            continue
        seen_signatures.add(signature)
        exit_ref = row.exit_ts or row.settled_at or row.entry_ts
        out.append(
            {
                "features": dict(row.features or {}),
                "label": 1 if row.r_multiple > Decimal("0") else 0,
                "r_multiple": float(row.r_multiple),
                "day": to_ist(row.entry_ts).date().isoformat(),
                "exit_day": to_ist(exit_ref).date().isoformat() if exit_ref is not None else "",
                "setup_signature": signature,
                "decision": row.decision,
                "strategy_code": row.strategy_code,
                "market_regime": row.market_regime,
            }
        )
    return out


def _dec_str(val: Decimal | None) -> str | None:
    return format(val.normalize(), "f") if val is not None else None


def _money_str(val: Decimal | None) -> str | None:
    return str(val.quantize(Decimal("0.01"))) if val is not None else None


def serialize_shadow_candidate(row: ShadowCandidate) -> dict[str, Any]:
    """API serialization for one ledger row (Decimals as strings, never fabricated)."""
    return {
        "id": str(row.id),
        "candidate_ref": row.candidate_ref,
        "source": row.source,
        "underlying_name": row.underlying_name,
        "strategy_code": row.strategy_code,
        "market_regime": row.market_regime,
        "direction": row.direction,
        "decision": row.decision,
        "status": row.status,
        "executed": bool(row.executed),
        "veto_reasons": list(row.veto_reasons or []),
        "entry_rule_failures": list(row.entry_rule_failures or []),
        "quality_score": _dec_str(row.quality_score),
        "expected_value_inr": _money_str(row.expected_value_inr),
        "prob_of_profit_pct": _dec_str(row.prob_of_profit_pct),
        "max_loss_per_lot_inr": _money_str(row.max_loss_per_lot_inr),
        "max_profit_per_lot_inr": _money_str(row.max_profit_per_lot_inr),
        "reward_to_risk": _dec_str(row.reward_to_risk),
        "suggested_lots": int(row.suggested_lots or 0),
        "capital_inr": _money_str(row.capital_inr),
        "spot_price": _money_str(row.spot_price),
        "holding_mode": row.holding_mode,
        "entry_ts": row.entry_ts.isoformat() if row.entry_ts else None,
        "exit_reason": row.exit_reason,
        "exit_ts": row.exit_ts.isoformat() if row.exit_ts else None,
        "gross_pnl_inr": _money_str(row.gross_pnl_inr),
        "charges_inr": _money_str(row.charges_inr),
        "slippage_inr": _money_str(row.slippage_inr),
        "net_pnl_inr": _money_str(row.net_pnl_inr),
        "r_multiple": _dec_str(row.r_multiple),
        "settled_at": row.settled_at.isoformat() if row.settled_at else None,
    }


async def list_shadow_candidates(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    decision: str | None = None,
    status: str | None = None,
    strategy_code: str | None = None,
    underlying: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Paginated ledger drill-down scoped to the caller's rows plus unowned rows.

    Scope is ``user_id == caller OR user_id IS NULL`` (system/backtest rows are
    shared evidence); another user's rows are never returned.
    """
    from sqlalchemy import func, or_

    scope = or_(ShadowCandidate.user_id == user_id, ShadowCandidate.user_id.is_(None))
    filters = [scope]
    if decision:
        filters.append(ShadowCandidate.decision == decision.strip().upper())
    if status:
        filters.append(ShadowCandidate.status == status.strip().upper())
    if strategy_code:
        filters.append(ShadowCandidate.strategy_code == strategy_code.strip().upper())
    if underlying:
        filters.append(ShadowCandidate.underlying_name == underlying.strip().upper())

    total = int(
        (
            await db.scalar(select(func.count(ShadowCandidate.id)).where(*filters))
        )
        or 0
    )
    rows = list(
        (
            await db.scalars(
                select(ShadowCandidate)
                .where(*filters)
                .order_by(ShadowCandidate.entry_ts.desc(), ShadowCandidate.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        ).all()
    )
    return {
        "items": [serialize_shadow_candidate(r) for r in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def compute_validation_block(
    settled_rows: list[ShadowCandidate],
    *,
    journal_pnl_by_candidate_ref: dict[str, tuple[Decimal, datetime | None]] | None = None,
    current_capital_inr: Decimal | None = None,
) -> dict[str, Any]:
    """Shadow-validation gates (>=42 days, >=50 trades, positive expectancy, DD < 8%).

    Definitions (documented, fail-closed; H4):
    - Paper trades = SETTLED rows with ``executed=true`` only.
    - ``shadow_days`` = distinct IST entry dates of paper trades only
      (vetoed-only days never count).
    - Expectancy/drawdown use TradeJournal realized PnL joined on
      ``candidate_ref`` (``journal_pnl_by_candidate_ref`` maps candidate_ref
      -> (net_pnl_inr, journal exit_ts)). Executed rows without journal
      linkage are excluded from PnL statistics and reported in
      ``journal_unlinked_trades``; the trades gate counts journal-linked
      paper trades. Shadow-settlement PnL is never substituted.
    - R per trade = journal PnL / (max_loss_per_lot_inr x suggested_lots)
      when the denominator is known (``r_denominator_basis``).
    - ``base_capital`` = ``current_capital_inr`` when supplied, else the
      capital recorded on the most recent paper trade. Without a capital
      base the drawdown % is null and the gate fails closed.
    - Drawdown basis is closed-trade realized PnL ordered by journal exit
      time; concurrent open-position mark-to-market drawdown is NOT
      included (``drawdown_basis`` states this limitation explicitly).
    """
    settled = [r for r in settled_rows if r.status == "SETTLED"]
    paper_trades = [r for r in settled if r.executed]
    shadow_days = len({to_ist(r.entry_ts).date() for r in paper_trades if r.entry_ts is not None})

    journal_map = journal_pnl_by_candidate_ref or {}

    def _aware(ts: datetime | None) -> datetime:
        if ts is None:
            return datetime.min.replace(tzinfo=UTC)
        return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)

    linked: list[tuple[ShadowCandidate, Decimal, datetime]] = []
    unlinked = 0
    for r in paper_trades:
        entry = journal_map.get(r.candidate_ref) if r.candidate_ref else None
        if entry is None:
            unlinked += 1
            continue
        pnl, journal_exit_ts = entry
        linked.append((r, pnl, _aware(journal_exit_ts or r.exit_ts or r.entry_ts)))
    linked.sort(key=lambda item: item[2])

    net_values = [float(pnl) for _r, pnl, _ts in linked]
    r_values: list[float] = []
    for r, pnl, _ts in linked:
        lots = max(1, int(r.suggested_lots or 1))
        if r.max_loss_per_lot_inr is not None and r.max_loss_per_lot_inr > Decimal("0"):
            r_values.append(float(pnl / (r.max_loss_per_lot_inr * Decimal(lots))))
    net_expectancy_r = round(sum(r_values) / len(r_values), 4) if r_values else None
    net_expectancy_inr = round(sum(net_values) / len(net_values), 2) if net_values else None

    max_drawdown_r: float | None = None
    if r_values:
        cum_r = 0.0
        peak_r = 0.0
        worst_r = 0.0
        for value in r_values:
            cum_r += value
            peak_r = max(peak_r, cum_r)
            worst_r = max(worst_r, peak_r - cum_r)
        max_drawdown_r = round(worst_r, 4)

    base_capital: float | None = None
    base_capital_source: str | None = None
    if current_capital_inr is not None and current_capital_inr > Decimal("0"):
        base_capital = float(current_capital_inr)
        base_capital_source = "current_capital"
    else:
        by_entry = sorted(paper_trades, key=lambda r: _aware(r.entry_ts), reverse=True)
        for r in by_entry:
            if r.capital_inr is not None and r.capital_inr > Decimal("0"):
                base_capital = float(r.capital_inr)
                base_capital_source = "latest_paper_trade_capital"
                break

    max_drawdown_pct: float | None = None
    drawdown_note: str | None = None
    if net_values and base_capital is not None:
        equity = base_capital
        peak_equity = base_capital
        worst_pct = 0.0
        for value in net_values:
            equity += value
            peak_equity = max(peak_equity, equity)
            if peak_equity > 0:
                worst_pct = max(worst_pct, (peak_equity - equity) / peak_equity * 100.0)
        max_drawdown_pct = round(worst_pct, 4)
    elif net_values:
        drawdown_note = "capital base unavailable; drawdown % not computed"
    elif paper_trades:
        drawdown_note = "no journal-linked paper trades yet; shadow PnL is not substituted"
    else:
        drawdown_note = "no settled paper trades yet"

    expectancy_positive = bool(net_expectancy_inr is not None and net_expectancy_inr > 0)
    drawdown_ok = bool(max_drawdown_pct is not None and max_drawdown_pct < 8.0)
    days_met = shadow_days >= 42
    trades_met = len(linked) >= 50
    gates: dict[str, Any] = {
        "days": {"current": shadow_days, "required": 42, "met": days_met},
        "trades": {"current": len(linked), "required": 50, "met": trades_met},
        "expectancy_positive": expectancy_positive,
        "drawdown_ok": drawdown_ok,
    }
    return {
        "shadow_days": shadow_days,
        "settled_trades": len(paper_trades),
        "journal_linked_trades": len(linked),
        "journal_unlinked_trades": unlinked,
        "settled_total": len(settled),
        "net_expectancy_r": net_expectancy_r,
        "net_expectancy_inr": net_expectancy_inr,
        "expectancy_source": "TRADE_JOURNAL",
        "r_denominator_basis": "max_loss_per_lot_x_suggested_lots",
        "max_drawdown_r": max_drawdown_r,
        "max_drawdown_pct": max_drawdown_pct,
        "drawdown_basis": "closed_trade_realized_only_concurrent_mtm_excluded",
        "base_capital_inr": base_capital,
        "base_capital_source": base_capital_source,
        "drawdown_note": drawdown_note,
        "gates": gates,
        "all_gates_met": bool(days_met and trades_met and expectancy_positive and drawdown_ok),
    }


async def _journal_pnl_by_candidate_ref(
    db: AsyncSession, paper_rows: list[ShadowCandidate]
) -> dict[str, tuple[Decimal, datetime | None]]:
    """Join TradeJournal realized PnL to executed shadow rows (H4).

    Linkage keys, in order: journal ``decision_snapshot`` candidate_id /
    candidate_ref; else the basket_id recorded on the shadow row at
    execution time (``settlement_marks.journal_basket_id``) matched against
    the journal snapshot's basket_id. Multi-leg journal rows are collapsed
    into logical trades first.
    """
    from app.models.trading import TradeJournal
    from app.risk.profit_gates import group_logical_journal_trades

    if not paper_rows:
        return {}
    j_rows = list(
        (
            await db.scalars(
                select(TradeJournal).where(
                    TradeJournal.outcome_status != "REJECTED",
                    TradeJournal.exit_ts.is_not(None),
                )
            )
        ).all()
    )
    if not j_rows:
        return {}
    by_candidate: dict[str, tuple[Decimal, datetime | None]] = {}
    by_basket: dict[str, tuple[Decimal, datetime | None]] = {}
    for trade in group_logical_journal_trades(j_rows):
        pnl = trade["net_pnl_inr"]
        exit_ts = trade["exit_ts"]
        for leg_row in trade["legs"]:
            snap = leg_row.decision_snapshot or {}
            cand_key = str(snap.get("candidate_id") or snap.get("candidate_ref") or "").strip()
            if cand_key:
                by_candidate[cand_key] = (pnl, exit_ts)
            basket_key = str(snap.get("basket_id") or "").strip()
            if basket_key:
                by_basket[basket_key] = (pnl, exit_ts)
    out: dict[str, tuple[Decimal, datetime | None]] = {}
    for row in paper_rows:
        if not row.candidate_ref:
            continue
        if row.candidate_ref in by_candidate:
            out[row.candidate_ref] = by_candidate[row.candidate_ref]
            continue
        basket_key = str((row.settlement_marks or {}).get("journal_basket_id") or "").strip()
        if basket_key and basket_key in by_basket:
            out[row.candidate_ref] = by_basket[basket_key]
    return out


async def shadow_summary(db: AsyncSession) -> dict[str, Any]:
    """Ledger overview for the API: counts, expectancy, veto quality, calibration."""
    from app.risk.profit_gates import (
        SCALP_SHADOW_REQUIRED_SAMPLES,
        SMALL_ACCOUNT_SCALP_CODES,
        ledger_expectancy_from_rows,
    )
    from app.shadow.calibration import MIN_SETTLED_OUTCOMES, active_calibrator_state

    all_rows = list((await db.scalars(select(ShadowCandidate))).all())
    by_status: dict[str, int] = {}
    by_decision: dict[str, int] = {}
    for row in all_rows:
        by_status[row.status] = by_status.get(row.status, 0) + 1
        by_decision[row.decision] = by_decision.get(row.decision, 0) + 1
    settled_n = by_status.get("SETTLED", 0)
    state = active_calibrator_state()

    # Small-account scalp/0DTE unlock progress: settled ledger evidence per
    # gated strategy (30 settled samples with positive per-lot expectancy).
    gated_codes = sorted(
        set(SMALL_ACCOUNT_SCALP_CODES)
        | {"EXPIRY_ZERO_DTE_DECAY"}
        | {
            code
            for code, spec in STRATEGY_BY_CODE.items()
            if (getattr(spec, "category", "") or "").upper() == "SCALPING"
        }
    )
    # M8: the summary uses the same evidence window as the gate decision
    # (90-day exit_ts lookback, latest 500) so display and decision agree.
    scalp_gate = []
    for code in gated_codes:
        stats = ledger_expectancy_from_rows(
            [r for r in all_rows if r.strategy_code == code],
            strategy_code=code,
            now_utc=utc_now(),
            lookback_days=90,
        )
        scalp_gate.append(
            {
                "strategy_code": code,
                "settled_samples": stats.sample_count,
                "required_samples": SCALP_SHADOW_REQUIRED_SAMPLES,
                "distinct_days": stats.distinct_days,
                "distinct_setups": stats.distinct_setups,
                "net_expectancy_per_lot_inr": (
                    str(stats.net_expectancy_per_lot_inr)
                    if stats.net_expectancy_per_lot_inr is not None
                    else None
                ),
                "expectancy_ci_lower_per_lot_inr": (
                    str(stats.expectancy_ci_lower_per_lot_inr)
                    if stats.expectancy_ci_lower_per_lot_inr is not None
                    else None
                ),
                "proven": stats.shadow_proven,
            }
        )

    settled_rows = [r for r in all_rows if r.status == "SETTLED"]
    journal_map = await _journal_pnl_by_candidate_ref(
        db, [r for r in settled_rows if r.executed]
    )

    return {
        "total_candidates": len(all_rows),
        "by_status": by_status,
        "by_decision": by_decision,
        "expectancy_by_strategy_regime": await expectancy_by_strategy_regime(db),
        "veto_precision": await veto_precision(db),
        "scalp_gate": scalp_gate,
        "calibration": {
            "settled_outcomes": settled_n,
            "min_required": MIN_SETTLED_OUTCOMES,
            "active": state is not None,
            "method": (state or {}).get("method"),
            "brier_skill": (state or {}).get("brier_skill"),
            "trained_at": (state or {}).get("trained_at"),
        },
        "validation": compute_validation_block(
            settled_rows, journal_pnl_by_candidate_ref=journal_map
        ),
    }
