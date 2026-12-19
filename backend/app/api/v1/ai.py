from __future__ import annotations

import contextlib
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.definitions import CORE_LOCKED_AGENT_KEYS, ModelProfile
from app.ai.learning import compute_learning_scoreboard
from app.ai.models.router import upsert_model_profile_config
from app.ai.nim.client import NvidiaNIMClient, get_model_health_snapshot
from app.ai.orchestration.pipeline import MultiAgentOrchestrator, _round_to_tick
from app.ai.schemas.analysis import AgentOutputEnvelope, canonical_strategy_code
from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_roles
from app.brokers.factory import get_broker_adapter
from app.core.config import TradingMode, UserRole, get_settings
from app.core.exceptions import NotFoundError, SafetyViolationError
from app.core.time_utils import to_utc, utc_now
from app.database.session import get_db_session
from app.execution.approval_service import ProposalApprovalService
from app.intel.market_pulse import get_market_pulse
from app.intel.service import get_intel_context
from app.ml.trainer import (
    get_ml_shadow_report,
    get_ml_status_summary,
    train_and_validate_meta_models,
    train_options_model_from_recorded_chains,
)
from app.models.ai import AIAgent, AIAgentOutput, AIAnalysis, AICostRecord, AIModelRegistry, AIModelRun, AIPromptVersion
from app.models.market import OptionChainSnapshot
from app.models.paper import PaperAccount, PaperPosition
from app.models.risk import RiskProfile
from app.models.trading import Position, TradeSignal
from app.models.user import AIModelConfig, User
from app.notifications.scanner import notify_from_analysis
from app.paper_trading.auto_trader import maybe_auto_trade_for_user
from app.risk.kill_switch import get_or_create_risk_profile
from app.strategies.engine import StrategyEngine, evaluate_budget_fit
from app.strategies.registry import sync_strategy_catalog
from app.websocket.hub import ws_hub

router = APIRouter(prefix="/ai", tags=["AI"])


class AnalyzeRequest(BaseModel):
    instrument: str = Field(default="NIFTY", min_length=1, max_length=64)
    timeframe: str = Field(default="5m")
    force: bool = True


class ScanRequest(BaseModel):
    instruments: list[str] = Field(default_factory=lambda: ["NIFTY", "BANKNIFTY", "FINNIFTY"], max_length=10)
    timeframe: str = Field(default="5m")
    force: bool = False


class ModelConfigUpdateRequest(BaseModel):
    profile_name: ModelProfile
    provider: str = Field(default="nvidia_nim", pattern=r"^(nvidia_nim|gemini|openai|anthropic|openrouter)$")
    model_id: str = Field(min_length=2, max_length=255)
    temperature: str = Field(default="0.10")
    max_tokens: int = Field(default=1200, ge=128, le=8192)
    timeout_seconds: int = Field(default=30, ge=5, le=120)


class AgentToggleRequest(BaseModel):
    is_enabled: bool


class GuardianCheckRequest(BaseModel):
    underlying: str | None = Field(default=None, max_length=64)


def _orchestrator() -> MultiAgentOrchestrator:
    return MultiAgentOrchestrator(broker=get_broker_adapter())


@router.get("/learning-scoreboard")
async def get_ai_learning_scoreboard(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    lookback_days: int = Query(default=45, ge=1, le=365),
) -> dict[str, Any]:
    return await compute_learning_scoreboard(db, lookback_days=lookback_days)


@router.post("/analyze")
async def analyze_instrument(
    payload: AnalyzeRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    broker = get_broker_adapter()
    profile = await get_or_create_risk_profile(db, current_user.id)
    eff_risk_pct = min(profile.risk_per_trade_pct, profile.max_risk_per_trade_pct)
    strat_res = await StrategyEngine(broker).generate_candidates(
        db,
        underlying=payload.instrument,
        timeframe=payload.timeframe,
        capital_inr=profile.capital_inr,
        risk_pct=eff_risk_pct,
        user_id=current_user.id,
    )
    res = await MultiAgentOrchestrator(broker=broker).analyze_instrument(
        db,
        underlying=payload.instrument,
        timeframe=payload.timeframe,
        force=payload.force,
        capital_inr=profile.capital_inr,
        risk_pct=eff_risk_pct,
        user_id=current_user.id,
        precomputed_strategy_out=strat_res,
    )
    await notify_from_analysis(
        db,
        result=res,
        user_ids=[current_user.id],
        dedup_bucket=utc_now().strftime("%Y%m%d%H%M"),
    )
    if get_settings().trading_mode == TradingMode.PAPER:
        await maybe_auto_trade_for_user(
            db,
            broker=broker,
            user=current_user,
            candidates_by_symbol={payload.instrument.upper(): list(strat_res.get("candidates") or [])},
            ai_results=[res],
            trigger_source="AI_ANALYZE",
        )
    await db.commit()
    return res


@router.post("/scan")
async def scan_instruments(
    payload: ScanRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    broker = get_broker_adapter()
    orch = MultiAgentOrchestrator(broker=broker)
    strat_engine = StrategyEngine(broker)
    profile = await get_or_create_risk_profile(db, current_user.id)
    eff_risk_pct = min(profile.risk_per_trade_pct, profile.max_risk_per_trade_pct)
    bucket = utc_now().strftime("%Y%m%d%H%M%S")
    versions_by_code = await sync_strategy_catalog(db)
    shared_intel = await get_intel_context(db)
    try:
        shared_pulse = await get_market_pulse(db, broker)
    except Exception:
        shared_pulse = {}

    strat_map: dict[str, dict[str, Any]] = {}
    cands_map: dict[str, list[dict[str, Any]]] = {}
    for inst in payload.instruments:
        strat_res = await strat_engine.generate_candidates(
            db,
            underlying=inst,
            timeframe=payload.timeframe,
            capital_inr=profile.capital_inr,
            risk_pct=eff_risk_pct,
            user_id=current_user.id,
            versions_by_code=versions_by_code,
            preloaded_pulse=shared_pulse,
            preloaded_intel=shared_intel,
        )
        strat_map[inst.upper()] = strat_res
        cands_map[inst.upper()] = list(strat_res.get("candidates") or [])

    results = []
    for inst in payload.instruments:
        res = await orch.analyze_instrument(
            db,
            underlying=inst,
            timeframe=payload.timeframe,
            force=payload.force,
            skip_when_no_candidate=False,
            capital_inr=profile.capital_inr,
            risk_pct=eff_risk_pct,
            user_id=current_user.id,
            precomputed_strategy_out=strat_map.get(inst.upper()),
            preloaded_pulse=shared_pulse,
            preloaded_intel=shared_intel,
            versions_by_code=versions_by_code,
        )
        results.append(res)
        await notify_from_analysis(
            db,
            result=res,
            user_ids=[current_user.id],
            dedup_bucket=bucket,
        )
    if get_settings().trading_mode == TradingMode.PAPER:
        await maybe_auto_trade_for_user(
            db,
            broker=broker,
            user=current_user,
            candidates_by_symbol=cands_map,
            ai_results=results,
            trigger_source="AI_SCAN",
        )
    await db.commit()
    decision_rank = {"CANDIDATE": 2, "WAIT": 1, "REJECT": 0}
    results.sort(
        key=lambda item: (
            decision_rank.get((item.get("analysis") or {}).get("decision", "WAIT"), 0),
            float((item.get("opportunity") or {}).get("quality_score") or 0.0),
        ),
        reverse=True,
    )
    return {"count": len(results), "results": results}


def _resolve_scan_consensus(
    structured: dict[str, Any],
    agent_envelopes: dict[str, AgentOutputEnvelope],
    *,
    bias: str,
    adaptive_multipliers: dict[str, float] | None = None,
    excluded_agent_keys: set[str] | frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """Serve the consensus computed at analysis time; never recount panel votes as independent.

    Analyses persisted after the Track 2C fix carry ``consensus_summary``
    (bloc-capped) verbatim. Older rows reconstruct with the stored bloc
    keys/scale from gate_diagnostics so agreement stays bloc-faithful.
    """
    stored = structured.get("consensus_summary")
    if isinstance(stored, dict) and stored.get("agreement_pct") is not None:
        return stored
    if not agent_envelopes:
        return None
    gate = structured.get("gate_diagnostics") or {}
    bloc_keys = {str(k) for k in (gate.get("panel_bloc_keys") or [])}
    bloc_votes_raw = gate.get("panel_bloc_effective_votes")
    _, summary = MultiAgentOrchestrator._compute_agent_consensus(
        agent_envelopes,
        {"regime": {"bias": bias}},
        adaptive_multipliers=adaptive_multipliers,
        panel_bloc_keys=bloc_keys or None,
        panel_bloc_effective_votes=float(bloc_votes_raw) if bloc_votes_raw is not None else None,
        excluded_agent_keys=excluded_agent_keys,
    )
    return summary


async def _serialize_analysis_scan_item(
    db: AsyncSession,
    row: AIAnalysis,
    *,
    nim_configured: bool,
    profile: RiskProfile | None = None,
    adaptive_multipliers: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Reconstruct a ScanResultItem payload from persisted AIAnalysis, AIModelRun, and TradeSignal records."""
    run = await db.scalar(select(AIModelRun).where(AIModelRun.id == row.run_id))
    outputs = (await db.scalars(select(AIAgentOutput).where(AIAgentOutput.run_id == row.run_id))).all()
    structured = dict(row.structured_payload or {})
    cands = structured.get("strategy_candidates") or []
    preferred_code = str(cands[0].get("strategy_code")) if cands and isinstance(cands[0], dict) else None
    ttl_seconds = int(cands[0].get("ttl_seconds") or 120) if cands and isinstance(cands[0], dict) else 120

    agent_envelopes: dict[str, AgentOutputEnvelope] = {}
    excluded_keys: set[str] = set()
    val_verdict = (
        "APPROVE_FOR_RISK_CHECK"
        if row.decision == "CANDIDATE"
        else ("REJECT" if row.decision == "REJECT" else "INSUFFICIENT_DATA")
    )
    for out in outputs:
        if out.agent_key in {"independent_validation", "position_guardian"}:
            if out.agent_key == "independent_validation":
                v = (out.output_payload or {}).get("validation_verdict")
                if v:
                    val_verdict = str(v)
            continue
        with contextlib.suppress(Exception):
            agent_envelopes[out.agent_key] = AgentOutputEnvelope.model_validate(out.output_payload)
        if out.validation_status in {"DEGRADED_WAIT", "UNCONFIGURED_PLACEHOLDER"}:
            excluded_keys.add(out.agent_key)
    excluded_keys |= MultiAgentOrchestrator._grounding_blocked_agents(agent_envelopes)

    consensus_summary = _resolve_scan_consensus(
        structured,
        agent_envelopes,
        bias=row.bias,
        adaptive_multipliers=adaptive_multipliers,
        excluded_agent_keys=excluded_keys,
    )

    signals = (
        await db.scalars(
            select(TradeSignal)
            .where(
                TradeSignal.underlying_name == row.instrument,
                TradeSignal.created_at <= row.created_at + timedelta(seconds=10),
            )
            .order_by(desc(TradeSignal.created_at))
            .limit(12)
        )
    ).all()
    if preferred_code:
        matched_sig = next(
            (s for s in signals if (s.signal_payload or {}).get("strategy_code") == preferred_code),
            signals[0] if signals else None,
        )
    else:
        matched_sig = max(
            signals,
            key=lambda s: (
                1 if (s.signal_payload or {}).get("strategy_code") != "FUTURES_MOMENTUM" else 0,
                1 if s.status == "NEW" else 0,
                float(s.quality_score or 0),
            ),
            default=None,
        )
    sig_payload = dict(matched_sig.signal_payload or {}) if matched_sig is not None else {}
    entry_raw = sig_payload.get("proposed_entry_price")
    entry_range: str | None = None
    if entry_raw is not None:
        try:
            entry_dec = Decimal(str(entry_raw))
            entry_range = (
                f"₹{_round_to_tick(entry_dec * Decimal('0.99'))} – "
                f"₹{_round_to_tick(entry_dec * Decimal('1.01'))}"
            )
        except Exception:
            entry_range = str(entry_raw)

    chain_snap = await db.scalar(
        select(OptionChainSnapshot)
        .where(OptionChainSnapshot.underlying_name == row.instrument)
        .order_by(desc(OptionChainSnapshot.snapshot_ts))
        .limit(1)
    )

    max_loss_raw = sig_payload.get("max_loss_per_lot_inr")
    margin_raw = sig_payload.get("estimated_margin_per_lot_inr")
    cap_feasible = False
    sizing_note: str | None = None
    if profile is not None and (max_loss_raw is not None or margin_raw is not None):
        risk_pct = min(profile.risk_per_trade_pct, profile.max_risk_per_trade_pct)
        cap_feasible, sizing_note, _, _ = evaluate_budget_fit(
            capital_inr=profile.capital_inr,
            risk_pct=risk_pct,
            max_open_exposure_pct=profile.max_open_exposure_pct,
            max_loss_per_lot_inr=Decimal(str(max_loss_raw)) if max_loss_raw is not None else None,
            estimated_margin_per_lot_inr=Decimal(str(margin_raw)) if margin_raw is not None else None,
        )

    opportunity_meta = {
        "strategy_code": sig_payload.get("strategy_code") or preferred_code,
        "trading_style": sig_payload.get("trading_style"),
        "holding_mode": "SWING" if sig_payload.get("trading_style") == "SWING" else "INTRADAY",
        "capital_feasible": cap_feasible,
        "sizing_note": sizing_note,
        "direction": matched_sig.direction if matched_sig is not None else row.bias,
        "quality_score": float(matched_sig.quality_score) if matched_sig is not None else 0.0,
        "entry_range": entry_range,
        "stop_loss_price": sig_payload.get("stop_loss_price"),
        "target_price": sig_payload.get("target_price"),
        "max_loss_inr": max_loss_raw,
        "reward_to_risk": sig_payload.get("reward_to_risk"),
        "expiry_date": chain_snap.expiry_date.isoformat() if chain_snap is not None else None,
        "liquidity_score": None,
        "risk_validation": (
            "PASSED_PRE_SCREEN"
            if row.decision == "CANDIDATE" and matched_sig is not None
            else ("BLOCKED" if row.decision == "REJECT" else "WAIT")
        ),
        "data_freshness": row.data_quality,
        "data_timestamp_utc": row.input_data_ts.isoformat(),
        "proposal_ttl_seconds": ttl_seconds,
    }

    if "analysis_id" not in structured:
        structured["analysis_id"] = str(row.id)
    if "instrument" not in structured:
        structured["instrument"] = row.instrument

    # Effective votes come from the bloc-faithful consensus resolved above
    # (stored verbatim, or reconstructed with stored bloc keys).
    stored_gate = structured.get("gate_diagnostics") or {}
    effective_votes = (consensus_summary or {}).get("effective_independent_votes")
    if effective_votes is None:
        effective_votes = stored_gate.get("effective_independent_votes")
    bloc_keys = {
        str(k)
        for k in ((consensus_summary or {}).get("panel_bloc_keys") or stored_gate.get("panel_bloc_keys") or [])
    }

    return {
        "run_id": str(row.run_id),
        "trigger_reason": run.trigger_reason if run is not None else "SAVED_ANALYSIS",
        "validation_verdict": val_verdict,
        "nim_configured": nim_configured,
        "consensus": consensus_summary,
        "agent_votes": MultiAgentOrchestrator.build_agent_votes(
            agent_envelopes,
            excluded_agent_keys=excluded_keys,
            panel_bloc_keys=bloc_keys,
        ),
        "effective_independent_votes": effective_votes,
        "opportunity": {
            **opportunity_meta,
            "ml_win_prob_pct": (structured.get("ml_prediction") or {}).get("win_prob_pct")
            if isinstance(structured.get("ml_prediction"), dict)
            else None,
            "ml_quality_delta": (structured.get("ml_prediction") or {}).get("quality_delta")
            if isinstance(structured.get("ml_prediction"), dict)
            else None,
        },
        "ml_prediction": structured.get("ml_prediction"),
        "trade_memory": structured.get("trade_memory"),
        "analysis": structured,
        "cached": True,
    }


@router.get("/analyses/latest")
async def get_latest_analyses(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=10, ge=1, le=25),
    instrument: str | None = Query(default=None),
) -> dict[str, Any]:
    """Return latest persisted AI scanner analyses from DB without re-running live inference."""
    stmt = select(AIAnalysis).order_by(desc(AIAnalysis.created_at))
    if instrument:
        stmt = stmt.where(AIAnalysis.instrument == instrument.strip().upper())
    rows = (await db.scalars(stmt.limit(60))).all()
    latest_by_inst: dict[str, AIAnalysis] = {}
    for r in rows:
        if r.instrument not in latest_by_inst:
            latest_by_inst[r.instrument] = r
            if len(latest_by_inst) >= limit:
                break

    profile = await get_or_create_risk_profile(db, current_user.id)
    nim_configured = NvidiaNIMClient(get_settings()).is_configured()
    adaptive_mults: dict[str, float] = {}
    if get_settings().adaptive_learning_enabled:
        with contextlib.suppress(Exception):
            sb = await compute_learning_scoreboard(db, lookback_days=45)
            if sb.get("adaptive_ready"):
                adaptive_mults = dict(sb.get("adaptive_agent_weights") or {})
    items = [
        await _serialize_analysis_scan_item(
            db,
            r,
            nim_configured=nim_configured,
            profile=profile,
            adaptive_multipliers=adaptive_mults,
        )
        for r in latest_by_inst.values()
    ]
    decision_rank = {"CANDIDATE": 2, "WAIT": 1, "REJECT": 0}
    items.sort(
        key=lambda item: (
            decision_rank.get((item.get("analysis") or {}).get("decision", "WAIT"), 0),
            float((item.get("opportunity") or {}).get("quality_score") or 0.0),
        ),
        reverse=True,
    )
    return {"count": len(items), "results": items}


@router.get("/analyses/{analysis_id}")
async def get_analysis_by_id(
    analysis_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Retrieve a single persisted AI analysis card for notification deep-linking."""
    row = await db.scalar(select(AIAnalysis).where(AIAnalysis.id == analysis_id))
    if row is None:
        raise NotFoundError("AIAnalysis", str(analysis_id))
    profile = await get_or_create_risk_profile(db, current_user.id)
    nim_configured = NvidiaNIMClient(get_settings()).is_configured()
    adaptive_mults: dict[str, float] = {}
    if get_settings().adaptive_learning_enabled:
        with contextlib.suppress(Exception):
            sb = await compute_learning_scoreboard(db, lookback_days=45)
            if sb.get("adaptive_ready"):
                adaptive_mults = dict(sb.get("adaptive_agent_weights") or {})
    return await _serialize_analysis_scan_item(
        db,
        row,
        nim_configured=nim_configured,
        profile=profile,
        adaptive_multipliers=adaptive_mults,
    )


@router.get("/agents")
async def list_agents(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> list[dict[str, Any]]:
    orch = _orchestrator()
    await orch.ensure_agent_metadata(db)
    agents = (await db.scalars(select(AIAgent).order_by(AIAgent.agent_key))).all()
    agent_stats: dict[str, dict[str, Any]] = {}
    with contextlib.suppress(Exception):
        scoreboard = await compute_learning_scoreboard(db, lookback_days=45)
        for item in scoreboard.get("agents") or []:
            if isinstance(item, dict) and item.get("agent_key"):
                agent_stats[str(item["agent_key"])] = item
    active_prompts = {
        p.agent_key: p.version
        for p in (await db.scalars(select(AIPromptVersion).where(AIPromptVersion.is_active.is_(True)))).all()
    }
    out: list[dict[str, Any]] = []
    for a in agents:
        latest = await db.scalar(
            select(AIAgentOutput).where(AIAgentOutput.agent_key == a.agent_key).order_by(desc(AIAgentOutput.created_at))
        )
        cost = None
        analysis_ts = None
        if latest is not None:
            cost = await db.scalar(
                select(AICostRecord).where(
                    AICostRecord.run_id == latest.run_id,
                    AICostRecord.agent_key == a.agent_key,
                )
            )
            analysis_ts = await db.scalar(select(AIAnalysis.input_data_ts).where(AIAnalysis.run_id == latest.run_id))
        stats = agent_stats.get(a.agent_key) or {}
        out.append(
            {
                "id": str(a.id),
                "agent_key": a.agent_key,
                "name": a.name,
                "role_description": a.role_description,
                "model_profile": a.model_profile,
                "is_enabled": a.is_enabled,
                "is_core_locked": a.agent_key in CORE_LOCKED_AGENT_KEYS,
                "prompt_version": active_prompts.get(a.agent_key, "v1"),
                "hit_rate_pct": stats.get("hit_rate_pct"),
                "directional_calls": stats.get("directional_calls", 0),
                "winning_calls": stats.get("winning_calls", 0),
                "settled_observations": stats.get("settled_observations", 0),
                "brier_score": stats.get("brier_score"),
                "brier_skill": stats.get("brier_skill"),
                "grounding_failure_rate": stats.get("grounding_failure_rate", 0.0),
                "vetoes_issued": stats.get("vetoes_issued", 0),
                "veto_saves": stats.get("veto_saves", 0),
                "veto_precision_pct": stats.get("veto_precision_pct"),
                "veto_precision_status": stats.get("veto_precision_status", "UNAVAILABLE"),
                "adaptive_weight_multiplier": stats.get("adaptive_weight_multiplier", 1.0),
                "advisory_only": bool(stats.get("advisory_only", False)),
                "killed": bool(stats.get("killed", False)),
                "status_tier": stats.get("status_tier", "CALIBRATING"),
                "latest_status": latest.status if latest else "IDLE",
                "latest_model_id": latest.model_id if latest else None,
                "latest_latency_ms": latest.latency_ms if latest else None,
                "latest_validation": latest.validation_status if latest else None,
                "latest_error": latest.error_detail if latest else None,
                "latest_tokens": cost.total_tokens if cost else 0,
                "latest_cost_usd": str(cost.estimated_cost_usd) if cost else "0.0000",
                "latest_input_data_ts": (
                    analysis_ts.isoformat() if analysis_ts else (latest.created_at.isoformat() if latest else None)
                ),
                "latest_output": latest.output_payload if latest else None,
                "latest_run_at": latest.created_at.isoformat() if latest else None,
            }
        )
    return out


@router.get("/agents/scorecards")
async def get_agent_scorecards(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    lookback_days: int = Query(default=45, ge=7, le=180),
) -> dict[str, Any]:
    """Return per-agent empirical hit rates, veto precision, advisory-only status & prompt manifests."""
    from app.ai.evals.prompt_eval import get_prompt_version_manifest

    scoreboard = await compute_learning_scoreboard(db, lookback_days=lookback_days)
    return {
        "lookback_days": scoreboard["lookback_days"],
        "sample_trades": scoreboard["sample_trades"],
        "agents": scoreboard["agents"],
        "advisory_only_agents": scoreboard.get("advisory_only_agents", []),
        "killed_agents": scoreboard.get("killed_agents", []),
        "adaptive_ready": scoreboard.get("adaptive_ready", False),
        "prompt_manifest": get_prompt_version_manifest(),
    }


@router.patch("/agents/{agent_key}")
async def toggle_agent_status(
    agent_key: str,
    payload: AgentToggleRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    orch = _orchestrator()
    await orch.ensure_agent_metadata(db)
    agent = await db.scalar(select(AIAgent).where(AIAgent.agent_key == agent_key))
    if agent is None:
        raise NotFoundError("AI Agent", agent_key)
    if not payload.is_enabled and agent.agent_key in CORE_LOCKED_AGENT_KEYS:
        raise SafetyViolationError(
            f"Core safety agent '{agent.agent_key}' is mandatory and cannot be disabled.",
            code="CORE_AGENT_LOCKED",
        )
    agent.is_enabled = payload.is_enabled
    await record_audit_log(
        db,
        action="AI_AGENT_TOGGLED",
        resource_type="ai_agent",
        actor_user_id=current_user.id,
        resource_id=str(agent.id),
        details={"agent_key": agent.agent_key, "is_enabled": agent.is_enabled},
    )
    await db.commit()
    with contextlib.suppress(Exception):
        await ws_hub.broadcast(
            "ai:status",
            "AGENT_UPDATED",
            {"agent_key": agent.agent_key, "is_enabled": agent.is_enabled},
        )
    return {
        "agent_key": agent.agent_key,
        "name": agent.name,
        "is_enabled": agent.is_enabled,
        "is_core_locked": agent.agent_key in CORE_LOCKED_AGENT_KEYS,
    }


def _group_open_positions(
    paper_rows: list[PaperPosition],
    live_rows: list[Position],
    *,
    underlying_filter: str | None = None,
) -> list[dict[str, Any]]:
    grouped: dict[str, list[tuple[str, Any]]] = {}
    for p in paper_rows:
        sym = str(p.underlying_name or p.trading_symbol[:6]).upper()
        if underlying_filter and sym != underlying_filter:
            continue
        key = f"PAPER:{p.basket_id or p.id}"
        grouped.setdefault(key, []).append(("PAPER", p))
    for lp in live_rows:
        sym = str(lp.underlying_name or lp.trading_symbol[:6]).upper()
        if underlying_filter and sym != underlying_filter:
            continue
        key = f"LIVE:{lp.basket_id or lp.id}"
        grouped.setdefault(key, []).append(("LIVE", lp))

    out: list[dict[str, Any]] = []
    now = utc_now()
    for key, entries in grouped.items():
        mode, head = entries[0]
        sym = str(head.underlying_name or head.trading_symbol[:6]).upper()
        net_mtm = sum((Decimal(str(item.unrealized_pnl_inr or 0)) for _, item in entries), Decimal("0.00"))
        age_mins = max(0.0, (to_utc(now) - to_utc(head.opened_at)).total_seconds() / 60.0) if head.opened_at else 0.0
        b_sl = getattr(head, "basket_stop_loss_inr", None)
        b_tgt = getattr(head, "basket_target_inr", None)
        out.append(
            {
                "group_key": key,
                "mode": mode,
                "underlying": sym,
                "strategy_code": str(head.strategy_code or "MANUAL"),
                "holding_mode": str(head.holding_mode or "INTRADAY"),
                "age_minutes": round(age_mins, 1),
                "net_mtm_inr": float(net_mtm),
                "basket_stop_loss_inr": float(b_sl) if b_sl is not None else None,
                "basket_target_inr": float(b_tgt) if b_tgt is not None else None,
                "legs": [
                    {
                        "symbol": item.trading_symbol,
                        "side": item.side,
                        "quantity": item.quantity,
                        "entry": float(item.average_entry_price),
                        "current": float(item.current_price),
                        "mtm_inr": float(item.unrealized_pnl_inr),
                    }
                    for _, item in entries
                ],
            }
        )
    return out


@router.get("/monitor/overview")
async def get_ai_monitor_overview(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Return aggregated live gate diagnostics, active position telemetry, and guardian status."""
    rows = (await db.scalars(select(AIAnalysis).order_by(desc(AIAnalysis.created_at)).limit(40))).all()
    latest_by_inst: dict[str, AIAnalysis] = {}
    for r in rows:
        if r.instrument not in latest_by_inst:
            latest_by_inst[r.instrument] = r
            if len(latest_by_inst) >= 10:
                break

    latest_guardian = await db.scalar(
        select(AIAgentOutput)
        .where(AIAgentOutput.agent_key == "position_guardian")
        .order_by(desc(AIAgentOutput.created_at))
        .limit(1)
    )
    paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == current_user.id))
    paper_open: list[PaperPosition] = []
    if paper_acc is not None:
        paper_open = list(
            (
                await db.scalars(
                    select(PaperPosition).where(
                        PaperPosition.paper_account_id == paper_acc.id,
                        PaperPosition.status == "OPEN",
                    )
                )
            ).all()
        )
    live_open = list(
        (
            await db.scalars(
                select(Position).where(Position.user_id == current_user.id, Position.status == "OPEN")
            )
        ).all()
    )
    baskets = _group_open_positions(paper_open, live_open)
    net_open_mtm = sum((Decimal(str(b["net_mtm_inr"])) for b in baskets), Decimal("0.00"))

    scoreboard: dict[str, Any] = {}
    with contextlib.suppress(Exception):
        scoreboard = await compute_learning_scoreboard(db, lookback_days=45)

    return {
        "latest_analyses": [
            {
                "id": str(r.id),
                "run_id": str(r.run_id),
                "instrument": r.instrument,
                "market_regime": r.market_regime,
                "bias": r.bias,
                "confidence": r.confidence,
                "data_quality": r.data_quality,
                "decision": r.decision,
                "explanation": r.explanation,
                "gate_diagnostics": dict((r.structured_payload or {}).get("gate_diagnostics") or {}),
                "risk_flags": list((r.structured_payload or {}).get("risk_flags") or []),
                "input_data_ts": r.input_data_ts.isoformat(),
                "created_at": r.created_at.isoformat(),
            }
            for r in latest_by_inst.values()
        ],
        "latest_guardian": (
            {
                "run_id": str(latest_guardian.run_id),
                "status": latest_guardian.status,
                "validation_status": latest_guardian.validation_status,
                "model_id": latest_guardian.model_id,
                "latency_ms": latest_guardian.latency_ms,
                "output_payload": latest_guardian.output_payload,
                "created_at": latest_guardian.created_at.isoformat(),
            }
            if latest_guardian is not None
            else None
        ),
        "open_positions_summary": {
            "open_paper_legs": len(paper_open),
            "open_live_legs": len(live_open),
            "open_baskets_count": len(baskets),
            "net_unrealized_pnl_inr": str(net_open_mtm.quantize(Decimal("0.01"))),
            "baskets": baskets,
        },
        "quarantined_pairs": list(scoreboard.get("quarantined_pairs") or []),
        "adaptive_ready": bool(scoreboard.get("adaptive_ready", False)),
        "nim_configured": NvidiaNIMClient(get_settings()).is_configured(),
    }


@router.post("/guardian/check")
async def run_guardian_check(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: GuardianCheckRequest | None = None,
) -> dict[str, Any]:
    """Manually invoke the Position Guardian agent against currently open positions."""
    sym_filter = payload.underlying.strip().upper() if (payload and payload.underlying) else None
    paper_acc = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == current_user.id))
    paper_open: list[PaperPosition] = []
    if paper_acc is not None:
        paper_open = list(
            (
                await db.scalars(
                    select(PaperPosition).where(
                        PaperPosition.paper_account_id == paper_acc.id,
                        PaperPosition.status == "OPEN",
                    )
                )
            ).all()
        )
    live_open = list(
        (
            await db.scalars(
                select(Position).where(Position.user_id == current_user.id, Position.status == "OPEN")
            )
        ).all()
    )
    baskets = _group_open_positions(paper_open, live_open, underlying_filter=sym_filter)
    if not baskets:
        return {
            "checked_positions": 0,
            "results": [],
            "message": "No open positions requiring Position Guardian evaluation.",
        }

    orch = _orchestrator()
    results: list[dict[str, Any]] = []
    for b in baskets[:4]:
        res = await orch.run_position_guardian(db, open_position_context=b)
        results.append({**res, "group_key": b["group_key"], "mode": b["mode"], "strategy_code": b["strategy_code"]})

    await record_audit_log(
        db,
        action="AI_POSITION_GUARDIAN_CHECK",
        resource_type="ai_agent",
        actor_user_id=current_user.id,
        details={"checked_positions": len(results), "underlying_filter": sym_filter},
    )
    await db.commit()
    with contextlib.suppress(Exception):
        await ws_hub.broadcast(
            "ai:status",
            "GUARDIAN_CHECK_COMPLETED",
            {"checked_positions": len(results), "results": results},
        )
    return {"checked_positions": len(results), "results": results}


@router.get("/agents/{agent_id}")
async def get_agent_detail(
    agent_id: str,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    orch = _orchestrator()
    await orch.ensure_agent_metadata(db)
    agent = await db.scalar(select(AIAgent).where(AIAgent.agent_key == agent_id))
    if agent is None:
        try:
            agent = await db.scalar(select(AIAgent).where(AIAgent.id == uuid.UUID(agent_id)))
        except ValueError:
            agent = None
    if agent is None:
        raise NotFoundError("AI Agent", agent_id)

    recent = (
        await db.scalars(
            select(AIAgentOutput)
            .where(AIAgentOutput.agent_key == agent.agent_key)
            .order_by(desc(AIAgentOutput.created_at))
            .limit(10)
        )
    ).all()
    return {
        "id": str(agent.id),
        "agent_key": agent.agent_key,
        "name": agent.name,
        "role_description": agent.role_description,
        "model_profile": agent.model_profile,
        "recent_outputs": [
            {
                "run_id": str(r.run_id),
                "model_id": r.model_id,
                "latency_ms": r.latency_ms,
                "validation_status": r.validation_status,
                "output_payload": r.output_payload,
                "created_at": r.created_at.isoformat(),
            }
            for r in recent
        ],
    }


@router.get("/runs")
async def list_ai_runs(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    limit: int = Query(default=25, ge=1, le=100),
) -> list[dict[str, Any]]:
    runs = (await db.scalars(select(AIModelRun).order_by(desc(AIModelRun.started_at)).limit(limit))).all()
    return [
        {
            "id": str(r.id),
            "correlation_id": r.correlation_id,
            "underlying_name": r.underlying_name,
            "trigger_reason": r.trigger_reason,
            "status": r.status,
            "started_at": r.started_at.isoformat(),
            "completed_at": r.completed_at.isoformat() if r.completed_at else None,
        }
        for r in runs
    ]


@router.get("/runs/{run_id}")
async def get_ai_run_detail(
    run_id: uuid.UUID,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    run = await db.scalar(select(AIModelRun).where(AIModelRun.id == run_id))
    if run is None:
        raise NotFoundError("AI Run", str(run_id))
    analysis = await db.scalar(select(AIAnalysis).where(AIAnalysis.run_id == run.id))
    outputs = (await db.scalars(select(AIAgentOutput).where(AIAgentOutput.run_id == run.id))).all()
    costs = (await db.scalars(select(AICostRecord).where(AICostRecord.run_id == run.id))).all()
    return {
        "id": str(run.id),
        "underlying_name": run.underlying_name,
        "trigger_reason": run.trigger_reason,
        "status": run.status,
        "analysis": analysis.structured_payload if analysis else None,
        "agent_outputs": [
            {
                "agent_key": o.agent_key,
                "model_id": o.model_id,
                "latency_ms": o.latency_ms,
                "validation_status": o.validation_status,
                "output_payload": o.output_payload,
            }
            for o in outputs
        ],
        "total_tokens": sum(c.total_tokens for c in costs),
        "estimated_cost_usd": str(sum(c.estimated_cost_usd for c in costs)),
    }


@router.get("/models")
async def list_models_and_profiles(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    configs = (await db.scalars(select(AIModelConfig))).all()
    registry = (await db.scalars(select(AIModelRegistry))).all()
    return {
        "profiles": [
            {
                "profile_name": c.profile_name,
                "provider": c.provider,
                "model_id": c.model_id,
                "temperature": c.temperature,
                "max_tokens": c.max_tokens,
                "is_active": c.is_active,
            }
            for c in configs
        ],
        "discovered_models": [
            {
                "model_id": r.model_id,
                "provider": r.provider,
                "is_available": r.is_available,
                "last_verified_at": r.last_verified_at.isoformat() if r.last_verified_at else None,
            }
            for r in registry
        ],
    }


@router.put("/models/config")
async def update_model_profile(
    payload: ModelConfigUpdateRequest,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    cfg = await upsert_model_profile_config(
        db,
        profile=payload.profile_name,
        model_id=payload.model_id,
        provider=payload.provider,
        temperature=payload.temperature,
        max_tokens=payload.max_tokens,
        timeout_seconds=payload.timeout_seconds,
    )
    await record_audit_log(
        db,
        action="AI_MODEL_PROFILE_UPDATED",
        resource_type="ai_model_config",
        actor_user_id=current_user.id,
        resource_id=str(cfg.id),
        details={"profile_name": cfg.profile_name, "provider": cfg.provider, "model_id": cfg.model_id},
    )
    await db.commit()
    return {
        "profile_name": cfg.profile_name,
        "provider": cfg.provider,
        "model_id": cfg.model_id,
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
    }


@router.post("/models/sync")
async def sync_models_from_nim(
    _user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    items = await _orchestrator().sync_nim_models(db)
    return {"synced_count": len(items), "models": items}


@router.get("/health")
async def get_ai_health(
    _user: Annotated[User, Depends(get_current_user)],
) -> dict[str, Any]:
    settings = get_settings()
    client = NvidiaNIMClient(settings)
    return {
        "provider": "nvidia_nim",
        "base_url": settings.nvidia_base_url,
        "api_key_configured": client.is_configured(),
        "providers": {
            "nvidia_nim": client.is_configured(),
            "gemini": bool((settings.gemini_api_key or "").strip()),
            "openai": bool((settings.openai_api_key or "").strip()),
            "anthropic": bool((settings.anthropic_api_key or "").strip()),
            "openrouter": bool((settings.openrouter_api_key or "").strip()),
        },
        "two_tier_fast_mode": bool(settings.ai_two_tier_fast_mode),
        "circuit_breaker_open": client.is_any_breaker_open(),
        "open_model_breakers": client.open_breaker_models(),
        "model_health": get_model_health_snapshot(),
        "ml_status": get_ml_status_summary(),
        "status": "CONFIGURED" if client.is_configured() else "UNCONFIGURED_SAFE_WAIT",
    }


@router.get("/ml/status")
async def get_ml_meta_status(
    _user: Annotated[User, Depends(get_current_user)],
) -> dict[str, Any]:
    """Inspect active calibrated LightGBM meta-model artifacts and walk-forward validation metrics."""
    return get_ml_status_summary()


@router.post("/ml/train")
async def trigger_ml_meta_training(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Train & walk-forward validate F&O + Equity Delivery LightGBM meta-models cleanly."""
    summary = await train_and_validate_meta_models(db)
    await record_audit_log(
        db,
        action="ML_META_MODELS_TRAINED",
        resource_type="ml_meta_models",
        actor_user_id=current_user.id,
        details=summary,
    )
    await db.commit()
    return summary


@router.get("/ml/shadow-summary")
async def get_ml_shadow_summary_endpoint(
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await get_ml_shadow_report(db)


@router.post("/ml/train-from-chains")
async def train_ml_from_recorded_chains_endpoint(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    res = await train_options_model_from_recorded_chains(db)
    await record_audit_log(
        db,
        action="ML_CHAIN_MODEL_TRAINED",
        resource_type="ml_meta_models",
        actor_user_id=current_user.id,
        details=res,
    )
    await db.commit()
    return res


@router.post("/performance-review")
async def trigger_performance_review(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Run Agent 9 (Performance Agent) over closed TradeJournal & BacktestMetric history."""
    return await _orchestrator().run_performance_review(db, user_id=current_user.id)


class StageProposalRequest(BaseModel):
    strategy_code: str | None = Field(default=None, max_length=64)
    holding_mode: str | None = Field(default=None, pattern=r"^(INTRADAY|SWING)$")
    trailing_sl_pct: Decimal | None = Field(default=Decimal("20.00"), gt=Decimal("0"), le=Decimal("50"))


@router.post("/analyses/{analysis_id}/stage-proposal")
def _validate_stageable_analysis(
    *,
    decision: str,
    structured: dict[str, Any],
    input_data_ts: Any,
    created_at: Any,
    requested_code: str | None,
    now: Any,
) -> tuple[list[str], set[str]]:
    """Gate staging on the referenced analysis itself (H-1).

    Returns (ai_codes, agent_vetoed_codes), both canonicalised. Raises
    SafetyViolationError when: the analysis is not CANDIDATE, carries no
    AI-approved candidates, is older than its candidate TTL, or the
    requested code was not AI-approved / was agent-vetoed in that analysis.
    A stale or vetoed AI approval must never become a staging token for a
    fresh trade the validator never cleared.
    """
    if decision != "CANDIDATE":
        raise SafetyViolationError(
            f"Only CANDIDATE analyses can be staged (current decision={decision})",
            code="AI_ANALYSIS_NOT_CANDIDATE",
        )
    ai_cands = [
        c
        for c in (structured.get("strategy_candidates") or [])
        if isinstance(c, dict) and canonical_strategy_code(c.get("strategy_code"))
    ]
    ai_codes = [canonical_strategy_code(c.get("strategy_code")) for c in ai_cands]
    if not ai_codes:
        raise SafetyViolationError(
            "AI analysis carries no approved strategy candidates to stage",
            code="AI_ANALYSIS_NO_CANDIDATES",
        )
    ttl_seconds = min(int(c.get("ttl_seconds") or 120) for c in ai_cands)
    ref_ts = input_data_ts or created_at
    if ref_ts is None:
        raise SafetyViolationError(
            "AI analysis has no timestamp; freshness cannot be verified",
            code="AI_ANALYSIS_STALE",
        )
    age_seconds = (to_utc(now) - to_utc(ref_ts)).total_seconds()
    if age_seconds > ttl_seconds:
        raise SafetyViolationError(
            f"AI analysis is stale (age {int(age_seconds)}s exceeds candidate TTL {ttl_seconds}s); re-run analysis",
            code="AI_ANALYSIS_STALE",
        )
    gate = structured.get("gate_diagnostics") or {}
    vetoed = {
        canonical_strategy_code(c) for c in (gate.get("agent_vetoed_codes") or []) if canonical_strategy_code(c)
    }
    if requested_code:
        req = canonical_strategy_code(requested_code)
        if req not in ai_codes:
            raise SafetyViolationError(
                f"Requested strategy '{requested_code}' was not approved by the referenced AI analysis",
                code="REQUESTED_STRATEGY_NOT_AI_APPROVED",
            )
        if req in vetoed:
            raise SafetyViolationError(
                f"Requested strategy '{requested_code}' was vetoed by an agent in the referenced AI analysis",
                code="REQUESTED_STRATEGY_AGENT_VETOED",
            )
    return ai_codes, vetoed


async def stage_proposal_from_ai_analysis(
    analysis_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: StageProposalRequest | None = Body(default=None),
) -> dict[str, Any]:
    """Convert an approved AI CANDIDATE analysis into a risk-checked, hash-bound TradeProposal."""
    analysis = await db.scalar(select(AIAnalysis).where(AIAnalysis.id == analysis_id))
    if analysis is None:
        raise NotFoundError("AIAnalysis", str(analysis_id))
    structured = analysis.structured_payload or {}
    requested_code = payload.strategy_code if (payload and payload.strategy_code) else None
    ai_codes, agent_vetoed = _validate_stageable_analysis(
        decision=analysis.decision,
        structured=structured,
        input_data_ts=analysis.input_data_ts,
        created_at=analysis.created_at,
        requested_code=requested_code,
        now=utc_now(),
    )

    broker = get_broker_adapter()
    profile = await get_or_create_risk_profile(db, current_user.id)
    eff_risk_pct = min(profile.risk_per_trade_pct, profile.max_risk_per_trade_pct)
    strat_res = await StrategyEngine(broker).generate_candidates(
        db,
        underlying=analysis.instrument,
        timeframe="5m",
        capital_inr=profile.capital_inr,
        user_id=current_user.id,
        risk_pct=eff_risk_pct,
    )
    candidates = strat_res.get("candidates") or []

    def _is_stageable(c: dict[str, Any]) -> bool:
        return (
            c.get("status") == "CANDIDATE"
            and not c.get("veto_reasons")
            and bool(c.get("capital_feasible", True))
            and canonical_strategy_code(c.get("strategy_code")) not in agent_vetoed
        )

    chosen = None
    if requested_code:
        req = canonical_strategy_code(requested_code)
        req_cand = next(
            (c for c in candidates if canonical_strategy_code(c.get("strategy_code")) == req), None
        )
        if req_cand is None or not _is_stageable(req_cand):
            raise SafetyViolationError(
                f"Requested strategy '{requested_code}' is not an eligible CANDIDATE",
                code="REQUESTED_STRATEGY_NOT_ELIGIBLE",
            )
        chosen = req_cand
    if chosen is None:
        # Only codes the referenced analysis actually approved may stage;
        # there is no any-stageable fallback.
        for ac in ai_codes:
            chosen = next(
                (
                    c
                    for c in candidates
                    if canonical_strategy_code(c.get("strategy_code")) == ac and _is_stageable(c)
                ),
                None,
            )
            if chosen is not None:
                break
    if chosen is None or not chosen.get("legs"):
        raise SafetyViolationError("No eligible defined-risk legs available to stage", code="NO_ELIGIBLE_LEGS")

    first_leg = chosen["legs"][0]
    chosen_style = str(chosen.get("trading_style") or "INTRADAY").upper()
    holding_mode = (
        payload.holding_mode
        if (payload and payload.holding_mode)
        else ("SWING" if chosen_style == "SWING" else "INTRADAY")
    )
    trailing_sl = payload.trailing_sl_pct if payload else Decimal("20.00")

    prop = await ProposalApprovalService(broker).create_proposal(
        db,
        user_id=current_user.id,
        trading_symbol=str(first_leg["trading_symbol"]),
        strategy_code=str(chosen["strategy_code"]),
        side=str(first_leg["side"]),
        order_type="LIMIT",
        stop_loss_price=Decimal(str(chosen["stop_loss_price"])),
        target_price=Decimal(str(chosen["target_price"])),
        ttl_seconds=900 if holding_mode == "SWING" else 120,
        holding_mode=holding_mode,
        trading_style=chosen_style,
        trailing_sl_pct=trailing_sl,
        analysis_snapshot={
            "analysis_id": str(analysis.id),
            "strategy_code": chosen["strategy_code"],
            "trading_style": chosen_style,
            "holding_mode": holding_mode,
            "market_regime": analysis.market_regime,
            "explanation": analysis.explanation,
            "supporting_evidence": structured.get("supporting_evidence", []),
            "contradictory_evidence": structured.get("contradictory_evidence", []),
            "validation_status": structured.get("decision", analysis.decision),
            "net_greeks": chosen.get("net_greeks"),
            "prob_of_profit_pct": chosen.get("prob_of_profit_pct"),
            "legs": chosen["legs"],
        },
        legs_override=chosen["legs"] if len(chosen["legs"]) > 1 else None,
        # M-05: no client/AI-supplied max-loss override (C11); the
        # server payoff computation is authoritative.
    )
    return {
        "proposal_id": str(prop.id),
        "trading_symbol": prop.trading_symbol,
        "strategy_code": chosen["strategy_code"],
        "holding_mode": prop.holding_mode,
        "product_type": prop.product_type,
        "reward_to_risk": str(prop.reward_to_risk),
        "is_multi_leg": prop.is_multi_leg,
        "binding_hash": prop.binding_hash,
        "expires_at": prop.expires_at.isoformat(),
    }
