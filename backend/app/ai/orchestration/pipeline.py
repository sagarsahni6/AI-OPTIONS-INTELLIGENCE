from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.definitions import AGENT_BY_KEY, NINE_AGENTS, AgentDefinition, ModelProfile
from app.ai.models.router import resolve_model_for_profile
from app.ai.nim.client import NIMCompletionResult, NIMUnavailableError, NvidiaNIMClient
from app.ai.schemas.analysis import (
    AgentOutputEnvelope,
    AIAnalysisResponse,
    AIBias,
    AIDataQuality,
    AIDecision,
    AIMarketRegime,
    AIStrategyCandidate,
    ValidationVerdict,
)
from app.analytics.service import AnalyticsService
from app.brokers.base import BrokerAdapter
from app.core.config import Settings, get_settings
from app.core.logging import correlation_id_ctx, get_logger
from app.core.time_utils import utc_now
from app.models.ai import (
    AIAgent,
    AIAgentOutput,
    AIAnalysis,
    AICostRecord,
    AIModelRegistry,
    AIModelRun,
    AIPromptVersion,
)

logger = get_logger(__name__)

_ANALYSIS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

_AGENT_SCHEMA_INSTRUCTIONS = (
    "Output ONLY a strict JSON object with NO markdown fences and NO extra keys. Allowed keys ONLY: "
    "agent_key (string), summary (5-800 chars), bias (BULLISH|BEARISH|NEUTRAL), "
    "confidence (integer 0-100), observations (array of <=10 short strings), "
    "warnings (array of <=10 short strings), invalidating_conditions (array of <=10 short strings), "
    "validation_verdict (null, or APPROVE_FOR_RISK_CHECK|REJECT|INSUFFICIENT_DATA for independent_validation)."
)


def should_trigger_ai_analysis(quant_snapshot: dict[str, Any]) -> tuple[bool, str]:
    """Deterministic event trigger gate so AI never runs on every raw tick."""
    indicators = quant_snapshot.get("indicators") or {}
    regime = quant_snapshot.get("regime") or {}
    chain = quant_snapshot.get("option_chain") or {}

    candle_count = int(indicators.get("candle_count") or 0)
    if candle_count < 20:
        return False, "INSUFFICIENT_CANDLES"

    if chain.get("provenance") == "STALE":
        return False, "STALE_MARKET_DATA"

    breakout = str(indicators.get("breakout_signal") or "NONE")
    if breakout != "NONE":
        return True, f"BREAKOUT_EVENT:{breakout}"

    if regime.get("regime") in {"BULLISH_TREND", "BEARISH_TREND", "HIGH_VOLATILITY"}:
        return True, f"REGIME_ACTIVE:{regime.get('regime')}"

    vol_ratio = float(indicators.get("volume_ratio") or 1.0)
    if vol_ratio >= 1.5:
        return True, "VOLUME_EXPANSION"

    return True, "SCHEDULED_SCAN_BAR_CLOSE"


class MultiAgentOrchestrator:
    """Coordinates all 9 specialized agents with strict schema validation and zero math delegation."""

    def __init__(
        self,
        broker: BrokerAdapter,
        nim_client: NvidiaNIMClient | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.analytics = AnalyticsService(broker)
        self.nim_client = nim_client or NvidiaNIMClient(self.settings)

    async def ensure_agent_metadata(self, db: AsyncSession) -> None:
        existing_agents = {a.agent_key for a in (await db.scalars(select(AIAgent))).all()}
        existing_prompts = {(p.agent_key, p.version) for p in (await db.scalars(select(AIPromptVersion))).all()}
        for agent in NINE_AGENTS:
            if agent.agent_key not in existing_agents:
                db.add(
                    AIAgent(
                        agent_key=agent.agent_key,
                        name=agent.name,
                        role_description=agent.role_description,
                        model_profile=agent.model_profile.value,
                        is_enabled=True,
                    )
                )
            if (agent.agent_key, agent.prompt_version) not in existing_prompts:
                db.add(
                    AIPromptVersion(
                        agent_key=agent.agent_key,
                        version=agent.prompt_version,
                        system_prompt=agent.system_prompt,
                        output_schema_version="v1",
                        is_active=True,
                    )
                )
        await db.commit()

    async def build_quant_snapshot(
        self,
        db: AsyncSession,
        underlying: str,
        timeframe: str = "5m",
    ) -> dict[str, Any]:
        u_name = underlying.strip().upper()
        _, ind = await self.analytics.get_indicators(db, u_name, timeframe=timeframe, limit=100)
        regime, _ = await self.analytics.get_market_regime(db, u_name, timeframe=timeframe)
        chain = await self.analytics.get_enriched_option_chain(db, u_name)
        vol = await self.analytics.get_volatility(db, u_name)

        return {
            "instrument": u_name,
            "timeframe": timeframe,
            "snapshot_ts_utc": utc_now().isoformat(),
            "indicators": {
                "candle_count": ind.candle_count,
                "latest_close": str(ind.latest_close) if ind.latest_close else None,
                "ema_9": str(ind.ema_9) if ind.ema_9 else None,
                "ema_20": str(ind.ema_20) if ind.ema_20 else None,
                "ema_50": str(ind.ema_50) if ind.ema_50 else None,
                "vwap": str(ind.vwap) if ind.vwap else None,
                "rsi_14": str(ind.rsi_14) if ind.rsi_14 else None,
                "macd": str(ind.macd) if ind.macd else None,
                "atr_14": str(ind.atr_14) if ind.atr_14 else None,
                "adx_14": str(ind.adx_14) if ind.adx_14 else None,
                "volume_ratio": str(ind.volume_ratio) if ind.volume_ratio else None,
                "breakout_signal": ind.breakout_signal,
                "support_levels": [str(x) for x in ind.support_levels[-3:]],
                "resistance_levels": [str(x) for x in ind.resistance_levels[-3:]],
            },
            "regime": {
                "regime": regime.regime,
                "bias": regime.bias,
                "trend_strength": str(regime.trend_strength),
                "volatility_regime": regime.volatility_regime,
                "supporting_evidence": regime.supporting_evidence,
                "invalidating_conditions": regime.invalidating_conditions,
            },
            "volatility": {
                "atm_iv_pct": vol.get("atm_iv_pct"),
                "hv_20_pct": vol.get("hv_20_pct"),
                "expected_move_points": vol.get("expected_move_points"),
                "iv_history_status": vol.get("iv_history_status"),
            },
            "option_chain": {
                "expiry_date": chain.get("expiry_date"),
                "spot_price": chain.get("spot_price"),
                "atm_strike": chain.get("atm_strike"),
                "pcr_oi": chain.get("pcr_oi"),
                "pcr_volume": chain.get("pcr_volume"),
                "max_pain_strike": chain.get("max_pain_strike"),
                "oi_resistance_strike": chain.get("oi_resistance_strike"),
                "oi_support_strike": chain.get("oi_support_strike"),
                "provenance": chain.get("provenance"),
            },
        }

    async def _invoke_agent_resolved(
        self,
        agent: AgentDefinition,
        context_payload: dict[str, Any],
        *,
        model_id: str,
        temp: float,
        max_tok: int,
        fb_model: str,
    ) -> tuple[AgentOutputEnvelope, str, int, int, int, Decimal, str]:
        """Execute a single agent NIM inference using pre-resolved profile settings (DB-free for gather safety)."""

        async def _call_nim(profile: ModelProfile, m_id: str) -> NIMCompletionResult:
            return await self.nim_client.chat_completion(
                profile=profile,
                model_id=m_id,
                system_prompt=f"{agent.system_prompt}\n\n{_AGENT_SCHEMA_INSTRUCTIONS}",
                user_payload={"agent_key": agent.agent_key, "snapshot": context_payload},
                temperature=temp,
                max_tokens=max_tok,
            )

        if self.nim_client.is_configured() and model_id:
            try:
                res = await _call_nim(agent.model_profile, model_id)
                env = AgentOutputEnvelope.model_validate({**res.parsed_json, "agent_key": agent.agent_key})
                return (
                    env,
                    res.model_id,
                    res.latency_ms,
                    res.prompt_tokens,
                    res.completion_tokens,
                    res.estimated_cost_usd,
                    "VALID",
                )
            except (NIMUnavailableError, ValueError) as primary_exc:
                if fb_model and fb_model != model_id:
                    try:
                        res = await _call_nim(ModelProfile.FALLBACK, fb_model)
                        env = AgentOutputEnvelope.model_validate({**res.parsed_json, "agent_key": agent.agent_key})
                        return (
                            env,
                            res.model_id,
                            res.latency_ms,
                            res.prompt_tokens,
                            res.completion_tokens,
                            res.estimated_cost_usd,
                            "VALID_FALLBACK",
                        )
                    except Exception:
                        pass
                logger.warning("agent_nim_failed", agent=agent.agent_key, error=str(primary_exc))
                env = self._deterministic_offline_agent_output(
                    agent,
                    context_payload,
                    warning=f"NIM_FALLBACK_DEGRADED:{type(primary_exc).__name__}",
                )
                return env, model_id or "UNAVAILABLE", 0, 0, 0, Decimal("0.0000"), "DEGRADED_WAIT"

        # NIM unconfigured -> safe non-live deterministic placeholder flagged clearly
        env = self._deterministic_offline_agent_output(
            agent,
            context_payload,
            warning="NVIDIA_NIM_UNCONFIGURED_WAIT_MODE",
        )
        return env, "offline-deterministic-placeholder", 0, 0, 0, Decimal("0.0000"), "UNCONFIGURED_PLACEHOLDER"

    async def _invoke_single_agent(
        self,
        db: AsyncSession,
        agent: AgentDefinition,
        context_payload: dict[str, Any],
    ) -> tuple[AgentOutputEnvelope, str, int, int, int, Decimal, str]:
        """Run one agent via NIM (with fallback profile on failure) or structured degraded fallback."""
        model_id, temp, max_tok = await resolve_model_for_profile(db, agent.model_profile, self.settings)
        fb_model, _, _ = await resolve_model_for_profile(db, ModelProfile.FALLBACK, self.settings)
        return await self._invoke_agent_resolved(
            agent,
            context_payload,
            model_id=model_id,
            temp=temp,
            max_tok=max_tok,
            fb_model=fb_model,
        )

    @staticmethod
    def _deterministic_offline_agent_output(
        agent: AgentDefinition,
        snapshot: dict[str, Any],
        warning: str,
    ) -> AgentOutputEnvelope:
        regime = snapshot.get("regime") or {}
        indicators = snapshot.get("indicators") or {}
        chain = snapshot.get("option_chain") or {}
        bias_str = str(regime.get("bias") or "NEUTRAL")
        bias = AIBias(bias_str) if bias_str in {"BULLISH", "BEARISH", "NEUTRAL"} else AIBias.NEUTRAL
        regime_name = str(regime.get("regime") or "INSUFFICIENT_DATA")
        is_stale = chain.get("provenance") == "STALE"

        verdict: ValidationVerdict | None = None
        if agent.agent_key == "independent_validation":
            if is_stale or regime_name == "INSUFFICIENT_DATA":
                verdict = ValidationVerdict.INSUFFICIENT_DATA
            elif bias == AIBias.NEUTRAL and regime_name == "HIGH_VOLATILITY":
                verdict = ValidationVerdict.REJECT
            else:
                verdict = ValidationVerdict.APPROVE_FOR_RISK_CHECK

        return AgentOutputEnvelope(
            agent_key=agent.agent_key,
            summary=(
                f"{agent.name} reviewed {snapshot.get('instrument')} ({regime_name}, "
                f"close={indicators.get('latest_close')}, PCR={chain.get('pcr_oi')})."
            ),
            bias=bias,
            confidence=55 if bias != AIBias.NEUTRAL else 35,
            observations=[
                f"Regime={regime_name}",
                f"VWAP={indicators.get('vwap')}",
                f"RSI14={indicators.get('rsi_14')}",
            ],
            warnings=[warning],
            invalidating_conditions=list(regime.get("invalidating_conditions") or ["Data becomes stale"]),
            validation_verdict=verdict,
        )

    @staticmethod
    def _build_strategy_candidates(snapshot: dict[str, Any], bias: AIBias) -> list[AIStrategyCandidate]:
        regime = str((snapshot.get("regime") or {}).get("regime") or "SIDEWAYS_RANGE")
        if regime == "INSUFFICIENT_DATA":
            return []
        if regime == "BULLISH_TREND" and bias == AIBias.BULLISH:
            return [
                AIStrategyCandidate(
                    strategy_code="BULL_CALL_SPREAD",
                    direction=AIBias.BULLISH,
                    trading_style="INTRADAY",
                    rationale="Defined-risk debit call spread aligned with bullish EMA/VWAP trend.",
                    invalidation_rule="Exit if spot closes below session VWAP or EMA20.",
                    ttl_seconds=180,
                ),
                AIStrategyCandidate(
                    strategy_code="LONG_CALL_MOMENTUM",
                    direction=AIBias.BULLISH,
                    trading_style="SCALPING",
                    rationale="Short-duration ATM/ITM call scalp on trend continuation.",
                    invalidation_rule="Exit immediately on VWAP breakdown or 20s stall.",
                    ttl_seconds=60,
                ),
            ]
        if regime == "BEARISH_TREND" and bias == AIBias.BEARISH:
            return [
                AIStrategyCandidate(
                    strategy_code="BEAR_PUT_SPREAD",
                    direction=AIBias.BEARISH,
                    trading_style="INTRADAY",
                    rationale="Defined-risk debit put spread aligned with bearish EMA/VWAP structure.",
                    invalidation_rule="Exit if spot reclaims VWAP and EMA20.",
                    ttl_seconds=180,
                )
            ]
        if regime == "SIDEWAYS_RANGE":
            return [
                AIStrategyCandidate(
                    strategy_code="IRON_CONDOR",
                    direction=AIBias.NEUTRAL,
                    trading_style="INTRADAY",
                    rationale="Defined-risk range-bound credit spread outside expected move wings.",
                    invalidation_rule="Exit if spot breaks OTM short strike or ATR expands sharply.",
                    ttl_seconds=300,
                )
            ]
        return []

    async def analyze_instrument(
        self,
        db: AsyncSession,
        *,
        underlying: str,
        timeframe: str = "5m",
        force: bool = False,
    ) -> dict[str, Any]:
        await self.ensure_agent_metadata(db)
        snapshot = await self.build_quant_snapshot(db, underlying, timeframe=timeframe)
        triggered, trigger_reason = should_trigger_ai_analysis(snapshot)

        snapshot_hash = hashlib.sha256(json.dumps(snapshot, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        now_mono = utc_now().timestamp()
        if not force and snapshot_hash in _ANALYSIS_CACHE:
            cached_ts, cached_res = _ANALYSIS_CACHE[snapshot_hash]
            if now_mono - cached_ts < 60.0:
                return {**cached_res, "cached": True}

        run = AIModelRun(
            correlation_id=correlation_id_ctx.get() or str(uuid.uuid4()),
            underlying_name=snapshot["instrument"],
            trigger_reason=trigger_reason,
            status="RUNNING",
        )
        db.add(run)
        await db.flush()

        if not triggered and not force:
            run.status = "SKIPPED_WAIT"
            run.completed_at = utc_now()
            await db.commit()
            return {
                "run_id": str(run.id),
                "decision": AIDecision.WAIT.value,
                "trigger_reason": trigger_reason,
                "snapshot": snapshot,
            }

        agent_outputs: dict[str, AgentOutputEnvelope] = {}
        primary_agents = [a for a in NINE_AGENTS if a.agent_key not in {"independent_validation", "performance"}]

        # Resolve DB model configs sequentially before running HTTP inference concurrently
        fb_model, _, _ = await resolve_model_for_profile(db, ModelProfile.FALLBACK, self.settings)
        resolved_profiles = [
            await resolve_model_for_profile(db, agent.model_profile, self.settings) for agent in primary_agents
        ]
        primary_results = await asyncio.gather(
            *(
                self._invoke_agent_resolved(
                    agent,
                    snapshot,
                    model_id=m_id,
                    temp=temp,
                    max_tok=max_tok,
                    fb_model=fb_model,
                )
                for agent, (m_id, temp, max_tok) in zip(primary_agents, resolved_profiles, strict=True)
            )
        )

        for agent, (env, m_id, latency_ms, p_tok, c_tok, cost, val_status) in zip(
            primary_agents, primary_results, strict=True
        ):
            agent_outputs[agent.agent_key] = env
            db.add(
                AIAgentOutput(
                    run_id=run.id,
                    agent_key=agent.agent_key,
                    model_id=m_id,
                    prompt_version=agent.prompt_version,
                    status="COMPLETED",
                    latency_ms=latency_ms,
                    validation_status=val_status,
                    output_payload=env.model_dump(mode="json"),
                )
            )
            if p_tok or c_tok:
                db.add(
                    AICostRecord(
                        run_id=run.id,
                        agent_key=agent.agent_key,
                        model_id=m_id,
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        total_tokens=p_tok + c_tok,
                        estimated_cost_usd=cost,
                    )
                )

        # Agent 8: Independent Trade Validation challenges all outputs
        validator_agent = AGENT_BY_KEY["independent_validation"]
        val_context = {
            **snapshot,
            "primary_agent_summaries": {k: v.model_dump(mode="json") for k, v in agent_outputs.items()},
        }
        val_env, v_model, v_lat, vp_tok, vc_tok, v_cost, v_status = await self._invoke_single_agent(
            db, validator_agent, val_context
        )
        agent_outputs[validator_agent.agent_key] = val_env
        db.add(
            AIAgentOutput(
                run_id=run.id,
                agent_key=validator_agent.agent_key,
                model_id=v_model,
                prompt_version=validator_agent.prompt_version,
                status="COMPLETED",
                latency_ms=v_lat,
                validation_status=v_status,
                output_payload=val_env.model_dump(mode="json"),
            )
        )
        if vp_tok or vc_tok:
            db.add(
                AICostRecord(
                    run_id=run.id,
                    agent_key=validator_agent.agent_key,
                    model_id=v_model,
                    prompt_tokens=vp_tok,
                    completion_tokens=vc_tok,
                    total_tokens=vp_tok + vc_tok,
                    estimated_cost_usd=v_cost,
                )
            )

        # Synthesize validated AIAnalysisResponse
        regime_str = str(snapshot["regime"]["regime"])
        bias_str = str(snapshot["regime"]["bias"])
        regime_enum = (
            AIMarketRegime(regime_str) if regime_str in AIMarketRegime.__members__ else AIMarketRegime.INSUFFICIENT_DATA
        )
        bias_enum = AIBias(bias_str) if bias_str in AIBias.__members__ else AIBias.NEUTRAL
        is_stale = snapshot["option_chain"].get("provenance") == "STALE"
        data_quality = (
            AIDataQuality.STALE
            if is_stale
            else (
                AIDataQuality.INSUFFICIENT if regime_enum == AIMarketRegime.INSUFFICIENT_DATA else AIDataQuality.VALID
            )
        )

        candidates = self._build_strategy_candidates(snapshot, bias_enum)
        supporting = list(snapshot["regime"].get("supporting_evidence") or [])[:6]
        contradictory = list(val_env.warnings)[:6]
        risk_flags = [
            w
            for env in agent_outputs.values()
            for w in env.warnings
            if "WAIT" in w or "SPREAD" in w or "UNCONFIGURED" in w
        ]

        verdict = val_env.validation_verdict or ValidationVerdict.INSUFFICIENT_DATA
        if data_quality != AIDataQuality.VALID:
            decision = AIDecision.WAIT
        elif verdict == ValidationVerdict.REJECT:
            decision = AIDecision.REJECT
        elif verdict == ValidationVerdict.INSUFFICIENT_DATA or not candidates:
            decision = AIDecision.WAIT
        else:
            decision = AIDecision.CANDIDATE

        avg_conf = int(sum(e.confidence for e in agent_outputs.values()) / max(1, len(agent_outputs)))
        analysis = AIAnalysisResponse(
            analysis_id=uuid.uuid4(),
            timestamp=utc_now(),
            instrument=snapshot["instrument"],
            market_regime=regime_enum,
            bias=bias_enum,
            confidence=max(0, min(100, avg_conf)),
            supporting_evidence=supporting,
            contradictory_evidence=contradictory,
            strategy_candidates=candidates if decision == AIDecision.CANDIDATE else [],
            data_quality=data_quality,
            missing_data=["iv_percentile_history"]
            if snapshot["volatility"].get("iv_history_status") != "VALID"
            else [],
            risk_flags=list(dict.fromkeys(risk_flags))[:10],
            decision=decision,
            explanation=(
                f"{snapshot['instrument']} regime={regime_enum.value}, bias={bias_enum.value}, "
                f"independent_validation={verdict.value}, decision={decision.value}."
            ),
        )

        db_analysis = AIAnalysis(
            id=analysis.analysis_id,
            run_id=run.id,
            instrument=analysis.instrument,
            market_regime=analysis.market_regime.value,
            bias=analysis.bias.value,
            confidence=analysis.confidence,
            data_quality=analysis.data_quality.value,
            decision=analysis.decision.value,
            explanation=analysis.explanation,
            structured_payload=analysis.model_dump(mode="json"),
            input_data_ts=datetime.fromisoformat(snapshot["snapshot_ts_utc"]),
        )
        run.status = "COMPLETED"
        run.completed_at = utc_now()
        db.add(db_analysis)
        await db.commit()

        result_payload = {
            "run_id": str(run.id),
            "trigger_reason": trigger_reason,
            "validation_verdict": verdict.value,
            "analysis": analysis.model_dump(mode="json"),
            "agent_outputs": {k: v.model_dump(mode="json") for k, v in agent_outputs.items()},
            "nim_configured": self.nim_client.is_configured(),
            "cached": False,
        }
        _ANALYSIS_CACHE[snapshot_hash] = (now_mono, result_payload)
        return result_payload

    async def sync_nim_models(self, db: AsyncSession) -> list[dict[str, Any]]:
        models = await self.nim_client.list_models()
        now = utc_now()
        existing = {
            m.model_id: m
            for m in (await db.scalars(select(AIModelRegistry).where(AIModelRegistry.provider == "nvidia_nim"))).all()
        }
        for item in models:
            m_id = str(item["id"])
            row = existing.get(m_id)
            if row is None:
                db.add(
                    AIModelRegistry(
                        provider="nvidia_nim",
                        model_id=m_id,
                        display_name=m_id,
                        capabilities=item,
                        is_available=True,
                        last_verified_at=now,
                    )
                )
            else:
                row.is_available = True
                row.last_verified_at = now
                row.capabilities = item
        await db.commit()
        rows = (
            await db.scalars(
                select(AIModelRegistry).order_by(desc(AIModelRegistry.is_available), AIModelRegistry.model_id)
            )
        ).all()
        return [
            {
                "id": str(r.id),
                "provider": r.provider,
                "model_id": r.model_id,
                "is_available": r.is_available,
                "last_verified_at": r.last_verified_at.isoformat() if r.last_verified_at else None,
            }
            for r in rows
        ]
