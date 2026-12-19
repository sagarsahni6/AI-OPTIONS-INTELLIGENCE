from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.time_utils import to_utc, utc_now
from app.models.ai import AIAgentOutput, AIAnalysis
from app.models.market import Instrument, MarketCandle
from app.models.trading import TradeJournal

MIN_AGENT_OBSERVATIONS = 100
KILL_WINDOW_OBSERVATIONS = 200
SCORECARD_HORIZON_MINUTES = 30
_GROUNDING_WARNING_RE = re.compile(r"UNGROUNDED_NUMERIC_CLAIMS:(\d+)")


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return to_utc(value) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _float_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _reference_price(analysis: AIAnalysis) -> float | None:
    payload = analysis.structured_payload or {}
    ref = payload.get("scorecard_reference") if isinstance(payload, dict) else None
    if isinstance(ref, dict):
        for key in ("spot_price", "latest_close", "close_price"):
            price = _float_or_none(ref.get(key))
            if price is not None and price > 0:
                return price
    for key in ("spot_price", "latest_close", "close_price"):
        price = _float_or_none(payload.get(key)) if isinstance(payload, dict) else None
        if price is not None and price > 0:
            return price
    return None


def _brier_skill(observations: list[dict[str, Any]]) -> tuple[float | None, float | None, float | None]:
    if not observations:
        return None, None, None
    ys = [float(o["y_up"]) for o in observations]
    ps = [float(o["p_up"]) for o in observations]
    brier = sum((p - y) ** 2 for p, y in zip(ps, ys, strict=True)) / len(ys)
    base_rate = sum(ys) / len(ys)
    base_brier = sum((base_rate - y) ** 2 for y in ys) / len(ys)
    skill = (1.0 - brier / base_brier) if base_brier > 0 else None
    return round(brier, 4), round(base_rate * 100.0, 1), (round(skill, 4) if skill is not None else None)


def _reliability_bins(observations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    bins: list[dict[str, Any]] = []
    edges = [(0, 49), (50, 59), (60, 69), (70, 79), (80, 89), (90, 100)]
    for lo, hi in edges:
        rows = [
            o
            for o in observations
            if o.get("hit") is not None and lo <= int(o.get("confidence") or 50) <= hi
        ]
        if not rows:
            bins.append(
                {
                    "bin": f"{lo}-{hi}",
                    "count": 0,
                    "avg_confidence_pct": None,
                    "hit_rate_pct": None,
                    "brier_score": None,
                }
            )
            continue
        hits = sum(1 for o in rows if o.get("hit"))
        brier, _base, _skill = _brier_skill(rows)
        bins.append(
            {
                "bin": f"{lo}-{hi}",
                "count": len(rows),
                "avg_confidence_pct": round(sum(float(o["confidence"]) for o in rows) / len(rows), 1),
                "hit_rate_pct": round((hits / len(rows)) * 100.0, 1),
                "brier_score": brier,
            }
        )
    return bins


async def _shadow_veto_precision(
    db: AsyncSession,
    *,
    agent_key: str,
    veto_events: list[dict[str, Any]],
    lookback_days: int,
) -> tuple[str, float | None, int, int]:
    """Veto precision from shadow counterfactuals only (never proceeded trades)."""
    if not veto_events:
        return "NO_VETOES", None, 0, 0
    try:
        from app import shadow as shadow_module  # type: ignore[attr-defined]
    except Exception:
        return "UNAVAILABLE", None, 0, 0

    result: Any = None
    for fn_name in ("compute_veto_precision", "veto_precision_for_agent", "get_veto_counterfactuals"):
        fn = getattr(shadow_module, fn_name, None)
        if fn is None:
            continue
        try:
            result = fn(
                db,
                agent_key=agent_key,
                veto_events=veto_events,
                lookback_days=lookback_days,
            )
            if hasattr(result, "__await__"):
                result = await result
            break
        except TypeError:
            try:
                result = fn(db, agent_key, veto_events)
                if hasattr(result, "__await__"):
                    result = await result
                break
            except Exception:
                result = None
        except Exception:
            result = None
    if result is None:
        return "UNAVAILABLE", None, 0, 0
    if isinstance(result, dict):
        evaluated = int(result.get("evaluated") or result.get("evaluated_predictions") or 0)
        saves = int(result.get("veto_saves") or result.get("saves") or 0)
        precision = _float_or_none(result.get("veto_precision_pct") or result.get("precision_pct"))
        if precision is None and evaluated > 0:
            precision = round((saves / evaluated) * 100.0, 1)
        return ("AVAILABLE" if evaluated > 0 else "UNAVAILABLE"), precision, saves, evaluated
    if isinstance(result, (list, tuple)):
        evaluated = len(result)
        saves = 0
        for item in result:
            if not isinstance(item, dict):
                continue
            net_r = _float_or_none(item.get("net_r") or item.get("realized_r"))
            pnl = _float_or_none(item.get("net_pnl_inr") or item.get("pnl_inr"))
            lost = item.get("would_have_lost") is True or (net_r is not None and net_r < 0)
            if lost or (pnl is not None and pnl < 0):
                saves += 1
        precision = round((saves / evaluated) * 100.0, 1) if evaluated > 0 else None
        return ("AVAILABLE" if evaluated > 0 else "UNAVAILABLE"), precision, saves, evaluated
    return "UNAVAILABLE", None, 0, 0


async def compute_learning_scoreboard(
    db: AsyncSession,
    *,
    lookback_days: int = 45,
) -> dict[str, Any]:
    """Build closed-loop attribution across resolved trades & calibrated agent scorecards."""
    cutoff = utc_now() - timedelta(days=max(1, lookback_days))
    journals = list(
        (
            await db.scalars(
                select(TradeJournal)
                .where(TradeJournal.exit_ts >= cutoff)
                .order_by(desc(TradeJournal.exit_ts))
                .limit(500)
            )
        ).all()
    )

    by_strat: dict[str, dict[str, Any]] = {}
    by_pair: dict[tuple[str, str], dict[str, Any]] = {}

    # Aggregate multi-leg basket journal rows into single logical trades
    grouped_trades: dict[str, list[TradeJournal]] = {}
    for j in journals:
        snap = j.decision_snapshot or {}
        b_key = str(snap.get("basket_id") or "").strip()
        if b_key:
            group_id = f"basket:{b_key}"
        elif j.entry_ts is not None and any(
            tag in (j.strategy_code or "").upper()
            for tag in ("SPREAD", "CONDOR", "BUTTERFLY", "STRANGLE", "STRADDLE", "IRON_FLY", "DECAY")
        ):
            bucket_ts = int(j.entry_ts.timestamp() // 5)
            group_id = f"legacy:{j.user_id}:{j.underlying_name}:{(j.strategy_code or '').upper()}:{bucket_ts}"
        else:
            group_id = f"single:{j.id}"
        grouped_trades.setdefault(group_id, []).append(j)

    logical_trades: list[dict[str, Any]] = []
    for _gid, legs in grouped_trades.items():
        head = legs[0]
        code = (head.strategy_code or "UNKNOWN").upper()
        reg = (head.market_regime or "UNKNOWN").upper()
        pnl = sum(float(row.net_pnl_inr) for row in legs)
        entry_candidates = [row.entry_ts for row in legs if row.entry_ts is not None]
        exit_candidates = [row.exit_ts for row in legs if row.exit_ts is not None]
        entry_ts = min(entry_candidates) if entry_candidates else None
        exit_ts = max(exit_candidates) if exit_candidates else None
        hold_m = (
            max(0.0, (exit_ts - entry_ts).total_seconds() / 60.0)
            if (exit_ts is not None and entry_ts is not None)
            else 0.0
        )
        is_win = pnl > 0 or (pnl == 0 and head.outcome_status == "WIN")
        logical_trades.append(
            {
                "underlying": head.underlying_name.upper(),
                "strategy_code": code,
                "market_regime": reg,
                "net_pnl": pnl,
                "hold_m": hold_m,
                "is_win": is_win,
                "entry_ts": entry_ts,
                "legs": legs,
            }
        )

    for tr in logical_trades:
        code = tr["strategy_code"]
        reg = tr["market_regime"]
        pnl = tr["net_pnl"]
        hold_m = tr["hold_m"]
        is_win = tr["is_win"]

        for key, store in ((code, by_strat), ((code, reg), by_pair)):
            bucket = store.setdefault(
                key,  # type: ignore[arg-type]
                {
                    "trades": 0,
                    "wins": 0,
                    "losses": 0,
                    "gross_profit": 0.0,
                    "gross_loss": 0.0,
                    "net_pnl": 0.0,
                    "hold_mins_sum": 0.0,
                },
            )
            bucket["trades"] += 1
            if is_win:
                bucket["wins"] += 1
                bucket["gross_profit"] += max(0.0, pnl)
            elif pnl < 0:
                bucket["losses"] += 1
                bucket["gross_loss"] += abs(pnl)
            bucket["net_pnl"] += pnl
            bucket["hold_mins_sum"] += hold_m

    strategy_rows: list[dict[str, Any]] = []
    calibration_by_strategy: dict[str, float] = {}
    for code, b in by_strat.items():
        n = b["trades"]
        wr = round((b["wins"] / n) * 100.0, 1) if n > 0 else 0.0
        pf = (
            round(b["gross_profit"] / b["gross_loss"], 2)
            if b["gross_loss"] > 0
            else (2.0 if b["gross_profit"] > 0 else 0.0)
        )
        exp = round(b["net_pnl"] / n, 2) if n > 0 else 0.0
        avg_hold = round(b["hold_mins_sum"] / n, 1) if n > 0 else 0.0

        post_wr = (b["wins"] + 4.0) / (n + 8.0)
        post_std = math.sqrt((post_wr * (1.0 - post_wr)) / (n + 9.0))
        lcb_wr = max(0.0, post_wr - 1.28 * post_std)

        cal_pts = 0.0
        if n >= 4:
            if pf >= 1.45 and lcb_wr >= 0.45:
                cal_pts = min(6.0, round((pf - 1.15) * 4.5, 2))
            elif pf < 0.85 or (n >= 8 and wr < 35.0):
                cal_pts = max(-7.0, round((pf - 1.0) * 7.0, 2))
        calibration_by_strategy[code] = cal_pts
        strategy_rows.append(
            {
                "strategy_code": code,
                "trades": n,
                "wins": b["wins"],
                "losses": b["losses"],
                "win_rate_pct": wr,
                "posterior_win_rate_pct": round(post_wr * 100.0, 1),
                "bayesian_lcb_win_rate_pct": round(lcb_wr * 100.0, 1),
                "profit_factor": pf,
                "expectancy_inr": str(Decimal(f"{exp:.2f}")),
                "net_pnl_inr": str(Decimal(f"{b['net_pnl']:.2f}")),
                "avg_hold_minutes": avg_hold,
                "calibration_pts": cal_pts,
            }
        )
    strategy_rows.sort(key=lambda r: float(r["net_pnl_inr"]), reverse=True)

    pair_rows = []
    quarantined_pairs: list[dict[str, Any]] = []
    for (code, reg), b in by_pair.items():
        n = b["trades"]
        wr = round((b["wins"] / n) * 100.0, 1) if n > 0 else 0.0
        pf = (
            round(b["gross_profit"] / b["gross_loss"], 2)
            if b["gross_loss"] > 0
            else (2.0 if b["gross_profit"] > 0 else 0.0)
        )
        # Strategy-regime quarantine is a deterministic safety brake on realized
        # losses; agent adaptive weights below are gated separately at n>=100.
        is_quarantined = (n >= 10 and (pf < 0.85 or b["net_pnl"] < 0)) or (
            n >= 5 and pf < 0.65 and b["net_pnl"] < -1000.0
        )
        post_pair_wr = round(((b["wins"] + 4.0) / (n + 8.0)) * 100.0, 1)
        row_obj = {
            "strategy_code": code,
            "market_regime": reg,
            "trades": n,
            "win_rate_pct": wr,
            "posterior_win_rate_pct": post_pair_wr,
            "profit_factor": pf,
            "net_pnl_inr": str(Decimal(f"{b['net_pnl']:.2f}")),
            "quarantined": is_quarantined,
        }
        pair_rows.append(row_obj)
        if is_quarantined:
            quarantined_pairs.append(row_obj)
    pair_rows.sort(key=lambda r: (r["trades"], float(r["net_pnl_inr"])), reverse=True)

    # --- Calibrated agent scorecards -------------------------------------
    # Directional quality is scored against the realized 30-minute underlying
    # move (Brier score + reliability), never against proceeded-trade P&L, so
    # an agent gets no credit for opposing a trade that happened to lose.
    analyses = list(
        (
            await db.scalars(
                select(AIAnalysis)
                .where(AIAnalysis.created_at >= cutoff)
                .order_by(AIAnalysis.created_at.asc())
                .limit(5000)
            )
        ).all()
    )
    analysis_by_run = {a.run_id: a for a in analyses}
    run_ids = [a.run_id for a in analyses]
    agent_outs = (
        list(
            (
                await db.scalars(
                    select(AIAgentOutput)
                    .where(
                        AIAgentOutput.run_id.in_(run_ids),
                        AIAgentOutput.status != "DEGRADED",
                    )
                    .order_by(AIAgentOutput.created_at.asc())
                )
            ).all()
        )
        if run_ids
        else []
    )

    instruments = sorted({a.instrument.upper() for a in analyses if a.instrument})
    candle_series: dict[str, list[tuple[datetime, float]]] = {}
    if instruments:
        candle_rows = (
            await db.execute(
                select(Instrument.underlying_name, MarketCandle.candle_ts, MarketCandle.close_price)
                .join(Instrument, MarketCandle.instrument_id == Instrument.id)
                .where(
                    Instrument.underlying_name.in_(instruments),
                    MarketCandle.timeframe.in_(["1m", "3m", "5m", "15m", "30m"]),
                    MarketCandle.candle_ts >= cutoff - timedelta(hours=2),
                )
                .order_by(MarketCandle.candle_ts.asc())
                .limit(50000)
            )
        ).all()
        for underlying, candle_ts, close_price in candle_rows:
            ts_utc = _as_utc(candle_ts)
            price = _float_or_none(close_price)
            if ts_utc is not None and price is not None and price > 0:
                candle_series.setdefault(str(underlying).upper(), []).append((ts_utc, price))

    reference_series: dict[str, list[tuple[datetime, float]]] = {}
    for analysis in analyses:
        ts_utc = _as_utc(analysis.input_data_ts or analysis.created_at)
        price = _reference_price(analysis)
        if ts_utc is not None and price is not None:
            reference_series.setdefault(analysis.instrument.upper(), []).append((ts_utc, price))
    for series in reference_series.values():
        series.sort(key=lambda item: item[0])

    def _price_at_or_before(series: list[tuple[datetime, float]], target: datetime, max_age_min: float) -> float | None:
        best: float | None = None
        for ts_utc, price in series:
            if ts_utc <= target:
                best = price
            else:
                break
        if best is None:
            return None
        # Age check against the last point at or before target.
        last_ts = max(ts for ts, _p in series if ts <= target)
        if (target - last_ts).total_seconds() > max_age_min * 60.0:
            return None
        return best

    def _price_near(series: list[tuple[datetime, float]], target: datetime, window_min: float) -> float | None:
        candidates = [
            (abs((ts_utc - target).total_seconds()), price)
            for ts_utc, price in series
            if abs((ts_utc - target).total_seconds()) <= window_min * 60.0
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1]

    def _realized_30m_return_pct(analysis: AIAnalysis) -> float | None:
        start_ts = _as_utc(analysis.input_data_ts or analysis.created_at)
        if start_ts is None:
            return None
        target_ts = start_ts + timedelta(minutes=SCORECARD_HORIZON_MINUTES)
        symbol = analysis.instrument.upper()
        for series in (candle_series.get(symbol) or [], reference_series.get(symbol) or []):
            if not series:
                continue
            baseline = _reference_price(analysis) or _price_at_or_before(series, start_ts, 15.0)
            future = _price_near(series, target_ts, 10.0)
            if baseline is not None and baseline > 0 and future is not None and future > 0:
                return ((future - baseline) / baseline) * 100.0
        return None

    settings = get_settings()
    min_observations = max(MIN_AGENT_OBSERVATIONS, int(settings.agent_advisory_min_calls))
    min_hit_rate = float(settings.agent_advisory_min_hit_rate_pct)

    per_agent: dict[str, dict[str, Any]] = {}
    seen_outputs: set[tuple[str, str]] = set()
    seen_minute: set[tuple[str, str, str]] = set()
    for ao in agent_outs:
        if ao.validation_status in {"DEGRADED_WAIT", "UNCONFIGURED_PLACEHOLDER"}:
            continue
        analysis = analysis_by_run.get(ao.run_id)
        if analysis is None:
            continue
        run_key = (ao.agent_key, str(ao.run_id))
        if run_key in seen_outputs:
            continue
        start_ts = _as_utc(analysis.input_data_ts or analysis.created_at)
        minute_key = (
            ao.agent_key,
            analysis.instrument.upper(),
            start_ts.strftime("%Y-%m-%dT%H:%M") if start_ts is not None else "",
        )
        if minute_key in seen_minute:
            continue
        seen_outputs.add(run_key)
        seen_minute.add(minute_key)

        payload = ao.output_payload or {}
        bucket = per_agent.setdefault(
            ao.agent_key,
            {
                "calls": 0,
                "observations": [],
                "veto_events": [],
                "numeric_claims": 0,
                "ungrounded_numbers": 0,
            },
        )
        bucket["calls"] += 1

        claims = int(payload.get("numeric_claim_count") or 0)
        ungrounded_list = payload.get("ungrounded_numbers") or []
        ungrounded = len(ungrounded_list) if isinstance(ungrounded_list, list) else 0
        if ungrounded == 0:
            for warning in payload.get("warnings") or []:
                match = _GROUNDING_WARNING_RE.search(str(warning))
                if match:
                    ungrounded += int(match.group(1))
        bucket["numeric_claims"] += max(claims, ungrounded)
        bucket["ungrounded_numbers"] += ungrounded

        vetoed_codes = sorted({str(c).upper() for c in (payload.get("vetoed_strategy_codes") or []) if c})
        verdict = str(payload.get("validation_verdict") or "").upper()
        if vetoed_codes or verdict == "REJECT":
            bucket["veto_events"].append(
                {
                    "run_id": str(ao.run_id),
                    "instrument": analysis.instrument.upper(),
                    "input_data_ts_utc": start_ts.isoformat() if start_ts is not None else None,
                    "vetoed_strategy_codes": vetoed_codes,
                    "validation_verdict": verdict or None,
                }
            )

        realized = _realized_30m_return_pct(analysis)
        if realized is None or start_ts is None:
            continue
        bias = str(payload.get("bias") or "NEUTRAL").upper()
        confidence = int(_float_or_none(payload.get("confidence")) or 50)
        confidence = max(0, min(100, confidence))
        if bias == "BULLISH":
            p_up = confidence / 100.0
        elif bias == "BEARISH":
            p_up = 1.0 - confidence / 100.0
        else:
            p_up = 0.5
        y_up = 1.0 if realized > 0 else (0.0 if realized < 0 else 0.5)
        hit: bool | None = None
        if bias == "BULLISH":
            hit = realized > 0
        elif bias == "BEARISH":
            hit = realized < 0
        bucket["observations"].append(
            {
                "ts": start_ts,
                "run_id": str(ao.run_id),
                "bias": bias,
                "confidence": confidence,
                "p_up": round(max(0.01, min(0.99, p_up)), 4),
                "y_up": y_up,
                "hit": hit,
                "realized_return_pct": round(realized, 4),
            }
        )

    agent_rows: list[dict[str, Any]] = []
    adaptive_agent_weights: dict[str, float] = {}
    advisory_only_agents: list[str] = []
    killed_agents: list[str] = []
    # Strategy-side adaptation (pair quarantine / strategy weights) is ready
    # once enough logical trades exist; agent adaptation additionally requires
    # >=100 settled observations per agent (enforced per row below).
    adaptive_ready = len(logical_trades) >= 8
    for agent_key, bucket in sorted(per_agent.items()):
        observations = sorted(bucket["observations"], key=lambda o: o["ts"])
        settled = len(observations)
        directional = [o for o in observations if o.get("hit") is not None]
        hits = sum(1 for o in directional if o.get("hit"))
        hit_rate = round((hits / len(directional)) * 100.0, 1) if directional else None
        brier, base_rate_pct, skill = _brier_skill(observations)
        rolling = observations[-KILL_WINDOW_OBSERVATIONS:]
        if len(rolling) >= KILL_WINDOW_OBSERVATIONS:
            _rb, _rbase, rolling_skill = _brier_skill(rolling)
        else:
            rolling_skill = None
        killed = bool(
            len(rolling) >= KILL_WINDOW_OBSERVATIONS and rolling_skill is not None and rolling_skill <= 0.0
        )
        grounding_rate = (
            round(bucket["ungrounded_numbers"] / bucket["numeric_claims"], 4)
            if bucket["numeric_claims"] > 0
            else 0.0
        )
        veto_status, veto_prec, veto_saves, veto_evaluated = await _shadow_veto_precision(
            db,
            agent_key=agent_key,
            veto_events=bucket["veto_events"],
            lookback_days=lookback_days,
        )

        if settled >= min_observations:
            adaptive_ready = True
        advisory_only = False
        if killed:
            mult = 0.0
            advisory_only = True
            status_tier = "KILLED"
            killed_agents.append(agent_key)
        elif settled >= min_observations:
            below_skill = skill is not None and skill <= 0.0
            below_hit = hit_rate is not None and hit_rate < min_hit_rate
            poor_grounding = grounding_rate > 0.25
            advisory_only = bool(below_skill or below_hit or poor_grounding)
            if advisory_only:
                mult = 0.25
                status_tier = "ADVISORY_ONLY"
            else:
                mult = round(max(0.60, min(1.40, 1.0 + float(skill or 0.0))), 2)
                status_tier = "ACTIVE"
        else:
            mult = 1.0
            status_tier = "INSUFFICIENT_SAMPLE" if settled > 0 else "CALIBRATING"
        if advisory_only:
            advisory_only_agents.append(agent_key)
        adaptive_agent_weights[agent_key] = mult
        agent_rows.append(
            {
                "agent_key": agent_key,
                "calls": bucket["calls"],
                "settled_observations": settled,
                "directional_calls": len(directional),
                "winning_calls": hits,
                "hit_rate_pct": hit_rate,
                "brier_score": brier,
                "base_rate_pct": base_rate_pct,
                "brier_skill": skill,
                "rolling_200_brier_skill": rolling_skill,
                "reliability_bins": _reliability_bins(observations),
                "vetoes_issued": len(bucket["veto_events"]),
                "veto_saves": veto_saves,
                "veto_evaluated": veto_evaluated,
                "veto_precision_pct": veto_prec,
                "veto_precision_status": veto_status,
                "numeric_claims": bucket["numeric_claims"],
                "ungrounded_numbers": bucket["ungrounded_numbers"],
                "grounding_failure_rate": grounding_rate,
                "adaptive_weight_multiplier": mult,
                "advisory_only": advisory_only,
                "killed": killed,
                "status_tier": status_tier,
                "baseline_hit_rate_pct": min_hit_rate,
                "min_observations_required": min_observations,
            }
        )

    return {
        "lookback_days": lookback_days,
        "sample_trades": len(logical_trades),
        "adaptive_ready": adaptive_ready,
        "strategies": strategy_rows,
        "by_strategy_regime": pair_rows[:25],
        "quarantined_pairs": quarantined_pairs,
        "agents": agent_rows,
        "advisory_only_agents": advisory_only_agents,
        "killed_agents": killed_agents,
        "calibration_by_strategy": calibration_by_strategy,
        "adaptive_agent_weights": adaptive_agent_weights,
    }
