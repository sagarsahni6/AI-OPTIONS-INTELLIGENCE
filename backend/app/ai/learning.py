from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.definitions import AGENT_BY_KEY
from app.ai.schemas.analysis import canonical_strategy_code
from app.core.config import get_settings
from app.core.time_utils import to_utc, utc_now
from app.models.ai import AIAgentOutput, AIAnalysis
from app.models.market import Instrument, MarketCandle
from app.models.trading import TradeJournal

MIN_AGENT_OBSERVATIONS = 100
KILL_WINDOW_OBSERVATIONS = 200
SCORECARD_HORIZON_MINUTES = 30
ANALYSES_LOAD_CAP = 5000
CANDLES_LOAD_CAP = 50000
# Realized moves inside this band are noise, not a directional outcome.
REALIZED_DEADBAND_PCT = 0.02
# Neutral-setup verdict correctness band for validator verdict scoring.
NEUTRAL_VERDICT_BAND_PCT = 0.30
VETO_PRECISION_UNAVAILABLE_NOTE = (
    "Agent vetoes are not yet recorded in the shadow ledger, so per-agent veto "
    "precision cannot be measured honestly. It stays UNAVAILABLE until veto "
    "annotations (agent, code, candidate_ref) join settled counterfactuals; "
    "substring-matching deterministic veto reasons is not a substitute."
)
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
    """Per-agent veto precision: honestly UNAVAILABLE until shadow records agent vetoes.

    The shadow ledger currently records deterministic candidates before agents
    run and carries no per-agent veto annotations, so there is nothing honest
    to join settled counterfactuals against. The previous implementation
    substring-matched the agent key inside deterministic veto reasons
    (crediting the risk agent with deterministic vetoes it never issued);
    that fabricated statistic is removed. Veto events keep being collected
    so precision can be computed once veto annotations land in the shadow
    ledger (deferred integration with shadow/service.py).
    """
    if not veto_events:
        return "NO_VETOES", None, 0, 0
    return "UNAVAILABLE", None, 0, 0


def _thin_observations(
    observations: list[dict[str, Any]],
    *,
    horizon_minutes: int = SCORECARD_HORIZON_MINUTES,
) -> list[dict[str, Any]]:
    """Thin to non-overlapping horizon windows per instrument.

    Observations recur on scan cadence (~60s) while each is scored on the
    +30m move, so neighbouring windows overlap almost completely and cannot
    count as independent evidence. Keep an observation only when its window
    starts at or after the previous kept window's end (same instrument).
    """
    horizon = timedelta(minutes=horizon_minutes)
    kept: list[dict[str, Any]] = []
    last_kept_ts: dict[str, datetime] = {}
    for obs in sorted(observations, key=lambda o: o["ts"]):
        instrument = str(obs.get("instrument") or "")
        prev = last_kept_ts.get(instrument)
        if prev is not None and obs["ts"] < prev + horizon:
            continue
        kept.append(obs)
        last_kept_ts[instrument] = obs["ts"]
    return kept


def _validator_verdict_stats(observations: list[dict[str, Any]]) -> tuple[int, float | None]:
    """Validator verdict accuracy vs realized direction (proxy, labelled as such).

    APPROVE is correct when the realized 30m move aligns with the analysis
    bias (neutral setups: move stays inside the neutral band). REJECT is
    correct when approving would have been wrong. INSUFFICIENT_DATA and
    deadband moves are not evaluated. This scores the validator's actual
    product (its verdict), which bias-Brier alone never measures.
    """
    evaluated = 0
    correct = 0
    for obs in observations:
        verdict = str(obs.get("validation_verdict") or "").upper()
        if verdict not in {"APPROVE_FOR_RISK_CHECK", "REJECT"}:
            continue
        realized = float(obs.get("realized_return_pct") or 0.0)
        bias = str(obs.get("analysis_bias") or "NEUTRAL").upper()
        if bias == "BULLISH":
            if abs(realized) <= REALIZED_DEADBAND_PCT:
                continue
            approve_correct = realized > 0
        elif bias == "BEARISH":
            if abs(realized) <= REALIZED_DEADBAND_PCT:
                continue
            approve_correct = realized < 0
        else:
            approve_correct = abs(realized) <= NEUTRAL_VERDICT_BAND_PCT
        evaluated += 1
        if (verdict == "APPROVE_FOR_RISK_CHECK") == approve_correct:
            correct += 1
    if evaluated == 0:
        return 0, None
    return evaluated, round((correct / evaluated) * 100.0, 1)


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
    # Load newest-first with explicit caps: beyond the cap the OLDEST rows
    # drop (recent regime wins), and truncation is surfaced in the payload
    # instead of silently biasing scorecards toward the oldest data.
    analyses = list(
        (
            await db.scalars(
                select(AIAnalysis)
                .where(AIAnalysis.created_at >= cutoff)
                .order_by(desc(AIAnalysis.created_at))
                .limit(ANALYSES_LOAD_CAP)
            )
        ).all()
    )
    analyses_truncated = len(analyses) >= ANALYSES_LOAD_CAP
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
    candles_loaded = 0
    candles_truncated = False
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
                .order_by(desc(MarketCandle.candle_ts))
                .limit(CANDLES_LOAD_CAP)
            )
        ).all()
        candles_loaded = len(candle_rows)
        candles_truncated = candles_loaded >= CANDLES_LOAD_CAP
        for underlying, candle_ts, close_price in candle_rows:
            ts_utc = _as_utc(candle_ts)
            price = _float_or_none(close_price)
            if ts_utc is not None and price is not None and price > 0:
                candle_series.setdefault(str(underlying).upper(), []).append((ts_utc, price))
        for series in candle_series.values():
            series.sort(key=lambda item: item[0])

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

    # Scorecards are keyed by (agent_key, prompt_version, model_id, fallback):
    # pooling across prompt versions or model substitutions would let a
    # superseded prompt or a fallback model drive kill/advisory decisions.
    # VALID_FALLBACK outputs attribute to the fallback model key, never to
    # the primary agent's scorecard.
    buckets: dict[tuple[str, str, str, bool], dict[str, Any]] = {}
    seen_outputs: set[tuple[str, str]] = set()
    seen_minute: set[tuple[str, str, str]] = set()
    for ao in agent_outs:
        if ao.validation_status in {"DEGRADED_WAIT", "UNCONFIGURED_PLACEHOLDER"}:
            continue
        matched_analysis = analysis_by_run.get(ao.run_id)
        if matched_analysis is None:
            continue
        run_key = (ao.agent_key, str(ao.run_id))
        if run_key in seen_outputs:
            continue
        start_ts = _as_utc(matched_analysis.input_data_ts or matched_analysis.created_at)
        minute_key = (
            ao.agent_key,
            matched_analysis.instrument.upper(),
            start_ts.strftime("%Y-%m-%dT%H:%M") if start_ts is not None else "",
        )
        if minute_key in seen_minute:
            continue
        seen_outputs.add(run_key)
        seen_minute.add(minute_key)

        payload = ao.output_payload or {}
        bucket_key = (
            ao.agent_key,
            str(ao.prompt_version or "unknown"),
            str(ao.model_id or "unknown"),
            ao.validation_status == "VALID_FALLBACK",
        )
        bucket = buckets.setdefault(
            bucket_key,
            {
                "agent_key": ao.agent_key,
                "prompt_version": bucket_key[1],
                "model_id": bucket_key[2],
                "is_fallback_model": bucket_key[3],
                "calls": 0,
                "observations": [],
                "veto_events": [],
                "numeric_claims": 0,
                "ungrounded_numbers": 0,
                "latest_ts": None,
            },
        )
        bucket["calls"] += 1
        if start_ts is not None and (bucket["latest_ts"] is None or start_ts > bucket["latest_ts"]):
            bucket["latest_ts"] = start_ts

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

        vetoed_codes = sorted(
            {
                canonical_strategy_code(c)
                for c in (payload.get("vetoed_strategy_codes") or [])
                if canonical_strategy_code(c)
            }
        )
        verdict = str(payload.get("validation_verdict") or "").upper()
        if vetoed_codes or verdict == "REJECT":
            bucket["veto_events"].append(
                {
                    "run_id": str(ao.run_id),
                    "instrument": matched_analysis.instrument.upper(),
                    "input_data_ts_utc": start_ts.isoformat() if start_ts is not None else None,
                    "vetoed_strategy_codes": vetoed_codes,
                    "validation_verdict": verdict or None,
                }
            )

        realized = _realized_30m_return_pct(matched_analysis)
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
        if abs(realized) <= REALIZED_DEADBAND_PCT:
            y_up = 0.5
            hit = None
        else:
            y_up = 1.0 if realized > 0 else 0.0
            hit = (realized > 0) if bias == "BULLISH" else ((realized < 0) if bias == "BEARISH" else None)
        bucket["observations"].append(
            {
                "ts": start_ts,
                "run_id": str(ao.run_id),
                "instrument": analysis.instrument.upper(),
                "bias": bias,
                "analysis_bias": str(analysis.bias or "NEUTRAL").upper(),
                "validation_verdict": verdict or None,
                "confidence": confidence,
                "p_up": round(max(0.01, min(0.99, p_up)), 4),
                "y_up": y_up,
                "hit": hit,
                "realized_return_pct": round(realized, 4),
            }
        )

    agent_rows: list[dict[str, Any]] = []
    variant_rows: list[dict[str, Any]] = []
    adaptive_agent_weights: dict[str, float] = {}
    advisory_only_agents: list[str] = []
    killed_agents: list[str] = []
    # Strategy-side adaptation (pair quarantine / strategy weights) is ready
    # once enough logical trades exist; agent adaptation additionally requires
    # >=100 settled (thinned, non-overlapping) observations per agent.
    adaptive_ready = len(logical_trades) >= 8

    def _bucket_stats(bucket: dict[str, Any]) -> dict[str, Any]:
        raw_observations = sorted(bucket["observations"], key=lambda o: o["ts"])
        observations = _thin_observations(raw_observations)
        directional = [o for o in observations if o.get("hit") is not None]
        hits = sum(1 for o in directional if o.get("hit"))
        brier, base_rate_pct, skill = _brier_skill(observations)
        rolling = observations[-KILL_WINDOW_OBSERVATIONS:]
        rolling_skill = _brier_skill(rolling)[2] if len(rolling) >= KILL_WINDOW_OBSERVATIONS else None
        return {
            "observations": observations,
            "observations_before_thinning": len(raw_observations),
            "settled": len(observations),
            "directional": directional,
            "hits": hits,
            "hit_rate": round((hits / len(directional)) * 100.0, 1) if directional else None,
            "brier": brier,
            "base_rate_pct": base_rate_pct,
            "skill": skill,
            "rolling_skill": rolling_skill,
            "grounding_rate": (
                round(bucket["ungrounded_numbers"] / bucket["numeric_claims"], 4)
                if bucket["numeric_claims"] > 0
                else 0.0
            ),
        }

    buckets_by_agent: dict[str, list[dict[str, Any]]] = {}
    for bucket in buckets.values():
        buckets_by_agent.setdefault(bucket["agent_key"], []).append(bucket)

    for agent_key in sorted(buckets_by_agent):
        agent_buckets = buckets_by_agent[agent_key]
        # Primary bucket: non-fallback outputs on the agent's CURRENT prompt
        # version when such data exists (latest activity wins across models);
        # otherwise the latest non-fallback bucket. Fallback-model buckets
        # never drive kill/advisory/weights for the primary agent.
        current_version = AGENT_BY_KEY[agent_key].prompt_version if agent_key in AGENT_BY_KEY else None
        non_fallback = [b for b in agent_buckets if not b["is_fallback_model"]]
        current_version_buckets = [b for b in non_fallback if b["prompt_version"] == current_version]
        primary_candidates = current_version_buckets or non_fallback
        primary = (
            max(
                primary_candidates,
                key=lambda b: (b["latest_ts"] is not None, b["latest_ts"], b["calls"]),
            )
            if primary_candidates
            else None
        )

        for bucket in agent_buckets:
            stats = _bucket_stats(bucket)
            is_primary = bucket is primary
            if bucket["is_fallback_model"]:
                variant_tier = "FALLBACK_MODEL"
            elif is_primary:
                variant_tier = "PRIMARY"
            elif current_version is not None and bucket["prompt_version"] != current_version:
                variant_tier = "SUPERSEDED_PROMPT_VERSION"
            else:
                variant_tier = "NON_PRIMARY_MODEL"
            variant_rows.append(
                {
                    "agent_key": agent_key,
                    "prompt_version": bucket["prompt_version"],
                    "model_id": bucket["model_id"],
                    "is_fallback_model": bucket["is_fallback_model"],
                    "is_primary": is_primary,
                    "status_tier": variant_tier,
                    "calls": bucket["calls"],
                    "settled_observations": stats["settled"],
                    "observations_before_thinning": stats["observations_before_thinning"],
                    "hit_rate_pct": stats["hit_rate"],
                    "brier_skill": stats["skill"],
                    "vetoes_issued": len(bucket["veto_events"]),
                }
            )

        if primary is None:
            # Only fallback-model outputs exist: no primary evidence yet.
            adaptive_agent_weights[agent_key] = 1.0
            agent_rows.append(
                {
                    "agent_key": agent_key,
                    "prompt_version": current_version,
                    "model_id": None,
                    "calls": sum(b["calls"] for b in agent_buckets),
                    "settled_observations": 0,
                    "observations_before_thinning": 0,
                    "thinned_observations": 0,
                    "directional_calls": 0,
                    "winning_calls": 0,
                    "hit_rate_pct": None,
                    "brier_score": None,
                    "base_rate_pct": None,
                    "brier_skill": None,
                    "rolling_200_brier_skill": None,
                    "reliability_bins": _reliability_bins([]),
                    "vetoes_issued": sum(len(b["veto_events"]) for b in agent_buckets),
                    "veto_saves": 0,
                    "veto_evaluated": 0,
                    "veto_precision_pct": None,
                    "veto_precision_status": "UNAVAILABLE",
                    "veto_precision_note": VETO_PRECISION_UNAVAILABLE_NOTE,
                    "verdict_evaluated": 0,
                    "verdict_accuracy_pct": None,
                    "numeric_claims": 0,
                    "ungrounded_numbers": 0,
                    "grounding_failure_rate": 0.0,
                    "adaptive_weight_multiplier": 1.0,
                    "advisory_only": False,
                    "killed": False,
                    "status_tier": "CALIBRATING",
                    "baseline_hit_rate_pct": min_hit_rate,
                    "min_observations_required": min_observations,
                }
            )
            continue

        stats = _bucket_stats(primary)
        observations = stats["observations"]
        settled = stats["settled"]
        directional = stats["directional"]
        hits = stats["hits"]
        hit_rate = stats["hit_rate"]
        brier = stats["brier"]
        base_rate_pct = stats["base_rate_pct"]
        skill = stats["skill"]
        rolling_skill = stats["rolling_skill"]
        grounding_rate = stats["grounding_rate"]
        killed = bool(
            settled >= KILL_WINDOW_OBSERVATIONS and rolling_skill is not None and rolling_skill <= 0.0
        )
        veto_status, veto_prec, veto_saves, veto_evaluated = await _shadow_veto_precision(
            db,
            agent_key=agent_key,
            veto_events=primary["veto_events"],
            lookback_days=lookback_days,
        )
        verdict_evaluated, verdict_accuracy = (
            _validator_verdict_stats(observations) if agent_key == "independent_validation" else (0, None)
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
                "prompt_version": primary["prompt_version"],
                "model_id": primary["model_id"],
                "calls": primary["calls"],
                "settled_observations": settled,
                "observations_before_thinning": stats["observations_before_thinning"],
                "thinned_observations": stats["observations_before_thinning"] - settled,
                "directional_calls": len(directional),
                "winning_calls": hits,
                "hit_rate_pct": hit_rate,
                "brier_score": brier,
                "base_rate_pct": base_rate_pct,
                "brier_skill": skill,
                "rolling_200_brier_skill": rolling_skill,
                "reliability_bins": _reliability_bins(observations),
                "vetoes_issued": len(primary["veto_events"]),
                "veto_saves": veto_saves,
                "veto_evaluated": veto_evaluated,
                "veto_precision_pct": veto_prec,
                "veto_precision_status": veto_status,
                "veto_precision_note": VETO_PRECISION_UNAVAILABLE_NOTE,
                "verdict_evaluated": verdict_evaluated,
                "verdict_accuracy_pct": verdict_accuracy,
                "numeric_claims": primary["numeric_claims"],
                "ungrounded_numbers": primary["ungrounded_numbers"],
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
        "agent_scorecard_variants": variant_rows,
        "advisory_only_agents": advisory_only_agents,
        "killed_agents": killed_agents,
        "calibration_by_strategy": calibration_by_strategy,
        "adaptive_agent_weights": adaptive_agent_weights,
        "scorecard_truncation": {
            "analyses_cap": ANALYSES_LOAD_CAP,
            "analyses_loaded": len(analyses),
            "analyses_truncated": analyses_truncated,
            "candles_cap": CANDLES_LOAD_CAP,
            "candles_loaded": candles_loaded,
            "candles_truncated": candles_truncated,
        },
        "scorecard_limitations": {
            "veto_precision": VETO_PRECISION_UNAVAILABLE_NOTE,
            "guardian": (
                "Position-guardian exits are not scored: guardian runs produce no AIAnalysis "
                "record to settle against (deferred)."
            ),
            "validator_verdict": (
                "Validator verdict accuracy is a directional proxy vs the realized 30m move, "
                "not a settled-trade outcome."
            ),
        },
    }
