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
from app.ai.learning import compute_learning_scoreboard
from app.ai.models.router import resolve_model_for_profile, upsert_model_profile_config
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
from app.core.cache import shared_cache
from app.core.config import Settings, get_settings
from app.core.logging import correlation_id_ctx, get_logger
from app.core.time_utils import utc_now
from app.intel.market_pulse import get_market_pulse
from app.intel.service import get_intel_context
from app.models.ai import (
    AIAgent,
    AIAgentOutput,
    AIAnalysis,
    AICostRecord,
    AIModelRegistry,
    AIModelRun,
    AIPromptVersion,
)
from app.models.backtest import BacktestMetric
from app.models.risk import RiskProfile
from app.models.trading import TradeJournal
from app.models.user import AIModelConfig
from app.strategies.engine import StrategyEngine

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
        self.broker = broker
        self.analytics = AnalyticsService(broker)
        self.strategy_engine = StrategyEngine(broker)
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
        *,
        capital_inr: Decimal | None = None,
        risk_pct: Decimal | None = None,
    ) -> dict[str, Any]:
        u_name = underlying.strip().upper()
        _, ind = await self.analytics.get_indicators(db, u_name, timeframe=timeframe, limit=100)
        regime, _ = await self.analytics.get_market_regime(db, u_name, timeframe=timeframe)
        chain = await self.analytics.get_enriched_option_chain(db, u_name)
        vol = await self.analytics.get_volatility(db, u_name)
        mtf = await self.analytics.get_mtf_confluence(db, u_name)
        intel = await get_intel_context(db)
        try:
            pulse = await get_market_pulse(db, self.analytics.market_svc.broker)
        except Exception:
            pulse = {}
        spot_inst = await self.analytics.market_svc.get_instrument(db, u_name)
        spot_quote = await self.analytics.market_svc.get_quote_for_symbol(db, spot_inst.trading_symbol)
        sector_summary: list[dict[str, Any]] = []
        try:
            sec_data = await self.analytics.get_sector_correlation(db)
            sector_summary = [
                {
                    "symbol": s["symbol"],
                    "change_pct": s["change_pct"],
                    "quadrant": s["quadrant"],
                }
                for s in (sec_data.get("sectors") or [])[:5]
            ]
        except Exception:
            sector_summary = []

        profile = await db.scalar(select(RiskProfile).limit(1))
        eff_capital = capital_inr or (profile.capital_inr if profile else Decimal("50000.00"))
        eff_risk_pct = risk_pct or (
            min(profile.risk_per_trade_pct, profile.max_risk_per_trade_pct) if profile else Decimal("0.50")
        )
        eff_max_exposure_pct = profile.max_open_exposure_pct if profile else Decimal("40.00")
        risk_budget_inr = (eff_capital * eff_risk_pct / Decimal("100")).quantize(Decimal("0.01"))
        max_exposure_inr = (eff_capital * eff_max_exposure_pct / Decimal("100")).quantize(Decimal("0.01"))

        strat_bundle = await self.strategy_engine.generate_candidates(
            db,
            underlying=u_name,
            timeframe=timeframe,
            capital_inr=eff_capital,
            risk_pct=eff_risk_pct,
        )
        raw_cands = sorted(
            strat_bundle.get("candidates") or [],
            key=lambda c: (
                1 if c.get("capital_feasible") else 0,
                1 if c.get("status") == "CANDIDATE" else 0,
                1 if c.get("asset_class") != "FUTURES" else 0,
                float(c.get("quality_score") or 0),
            ),
            reverse=True,
        )
        scored_candidates = [
            {
                "strategy_code": c["strategy_code"],
                "asset_class": c.get("asset_class", "OPTIONS"),
                "direction": c["direction"],
                "trading_style": c["trading_style"],
                "holding_mode": c.get("holding_mode", "INTRADAY"),
                "status": c["status"],
                "quality_score": c["quality_score"],
                "proposed_entry_price": c["proposed_entry_price"],
                "stop_loss_price": c["stop_loss_price"],
                "target_price": c["target_price"],
                "max_loss_per_lot_inr": c["max_loss_per_lot_inr"],
                "reward_to_risk": c["reward_to_risk"],
                "prob_of_profit_pct": c.get("prob_of_profit_pct"),
                "capital_feasible": c.get("capital_feasible", True),
                "suggested_lots": c.get("suggested_lots", 1),
                "sizing_note": c.get("sizing_note"),
                "min_liquidity_score": (c.get("score_breakdown") or {}).get("min_leg_liquidity_score"),
                "quant_edge_pts": (c.get("score_breakdown") or {}).get("quant_edge_pts"),
                "gex_regime": (c.get("score_breakdown") or {}).get("gex_regime"),
                "oi_flow_bias": (c.get("score_breakdown") or {}).get("oi_flow_bias"),
                "vrp_pct": (c.get("score_breakdown") or {}).get("vrp_pct"),
                "veto_reasons": c.get("veto_reasons")
                or (c.get("score_breakdown") or {}).get("veto_reasons")
                or [],
                "net_greeks": c.get("net_greeks"),
                "legs": [
                    {
                        "trading_symbol": leg["trading_symbol"],
                        "side": leg["side"],
                        "entry_price": leg["entry_price"],
                        "expiry_date": leg.get("expiry_date"),
                    }
                    for leg in (c.get("legs") or [])
                ],
            }
            for c in raw_cands[:8]
        ]

        atm_iv_raw = vol.get("atm_iv_pct")
        ref_hv_raw = vol.get("parkinson_hv_pct") or vol.get("hv_20_pct")
        vrp_proxy_str: str | None = None
        if atm_iv_raw is not None and ref_hv_raw is not None:
            try:
                vrp_proxy_str = str(
                    (Decimal(str(atm_iv_raw)) - Decimal(str(ref_hv_raw))).quantize(Decimal("0.01"))
                )
            except Exception:
                vrp_proxy_str = None

        return {
            "instrument": u_name,
            "timeframe": timeframe,
            "snapshot_ts_utc": utc_now().isoformat(),
            "account_context": {
                "capital_inr": str(eff_capital),
                "risk_pct": str(eff_risk_pct),
                "risk_budget_inr": str(risk_budget_inr),
                "max_exposure_inr": str(max_exposure_inr),
            },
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
                "supertrend": str(ind.supertrend) if ind.supertrend else None,
                "supertrend_direction": ind.supertrend_direction,
                "vwap_upper_1sd": str(ind.vwap_upper_1sd) if ind.vwap_upper_1sd else None,
                "vwap_lower_1sd": str(ind.vwap_lower_1sd) if ind.vwap_lower_1sd else None,
                "cpr": ind.cpr,
                "orb": ind.orb,
                "volume_profile": ind.volume_profile,
                "order_flow": spot_quote.get("order_flow"),
                "support_levels": [str(x) for x in ind.support_levels[-3:]],
                "resistance_levels": [str(x) for x in ind.resistance_levels[-3:]],
            },
            "mtf_confluence": {
                "alignment_score": mtf.get("alignment_score"),
                "bias": mtf.get("bias"),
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
                "parkinson_hv_pct": vol.get("parkinson_hv_pct"),
                "iv_hv_spread": vol.get("iv_hv_spread"),
                "vrp_proxy_pct": vrp_proxy_str,
                "iv_percentile": vol.get("iv_percentile"),
                "iv_rank": vol.get("iv_rank"),
                "expected_move_points": vol.get("expected_move_points"),
                "iv_history_status": vol.get("iv_history_status"),
            },
            "option_chain": {
                "expiry_date": chain.get("expiry_date"),
                "spot_price": chain.get("spot_price"),
                "synthetic_forward_price": chain.get("synthetic_forward_price"),
                "atm_strike": chain.get("atm_strike"),
                "pcr_oi": chain.get("pcr_oi"),
                "pcr_volume": chain.get("pcr_volume"),
                "iv_skew_25d": chain.get("iv_skew_25d"),
                "iv_term_spread": chain.get("iv_term_spread"),
                "total_net_gex": chain.get("total_net_gex"),
                "gamma_flip_strike": chain.get("gamma_flip_strike"),
                "max_pain_strike": chain.get("max_pain_strike"),
                "oi_resistance_strike": chain.get("oi_resistance_strike"),
                "oi_support_strike": chain.get("oi_support_strike"),
                "greeks_flow": chain.get("greeks_flow"),
                "provenance": chain.get("provenance"),
            },
            "market_intel": {
                **intel,
                "market_pulse": {
                    "vix_level": pulse.get("vix_level"),
                    "vix_change_pct": pulse.get("vix_change_pct"),
                    "vix_regime": pulse.get("vix_regime"),
                    "constituent_breadth_score": pulse.get("constituent_breadth_score"),
                    "constituent_bias": pulse.get("constituent_bias"),
                },
            },
            "sector_context": sector_summary,
            "scored_strategy_candidates": scored_candidates,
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
                f"NetGEX={chain.get('total_net_gex')}",
                f"MTF={(snapshot.get('mtf_confluence') or {}).get('alignment_score')}",
            ],
            warnings=[warning],
            invalidating_conditions=list(regime.get("invalidating_conditions") or ["Data becomes stale"]),
            validation_verdict=verdict,
        )

    @staticmethod
    def _compute_agent_consensus(
        agent_outputs: dict[str, AgentOutputEnvelope],
        snapshot: dict[str, Any],
        *,
        adaptive_multipliers: dict[str, float] | None = None,
    ) -> tuple[AIBias, dict[str, Any]]:
        base_weights = {
            "strategy": 0.22,
            "technical": 0.20,
            "options_chain": 0.18,
            "greeks_volatility": 0.15,
            "scalping": 0.10,
            "market_regime": 0.10,
            "risk": 0.05,
        }
        mults = adaptive_multipliers or {}
        weights = {k: round(v * float(mults.get(k, 1.0)), 4) for k, v in base_weights.items()}
        weighted_sum = 0.0
        total_weight = 0.0
        bull_weight = 0.0
        bear_weight = 0.0
        neut_weight = 0.0
        disagreements: list[str] = []

        for key, w in weights.items():
            env = agent_outputs.get(key)
            if env is None:
                continue
            total_weight += w
            conf = max(0, min(100, int(env.confidence)))
            if env.bias == AIBias.BULLISH:
                weighted_sum += w * conf
                bull_weight += w
            elif env.bias == AIBias.BEARISH:
                weighted_sum -= w * conf
                bear_weight += w
            else:
                neut_weight += w

        weighted_score = round(weighted_sum / total_weight, 2) if total_weight > 0 else 0.0
        max_side = max(bull_weight, bear_weight, neut_weight)
        agreement_pct = round((max_side / total_weight) * 100, 1) if total_weight > 0 else 0.0

        regime_bias_str = str((snapshot.get("regime") or {}).get("bias") or "NEUTRAL")
        regime_bias = AIBias(regime_bias_str) if regime_bias_str in AIBias.__members__ else AIBias.NEUTRAL

        if weighted_score >= 12.0:
            consensus_bias = AIBias.BULLISH
        elif weighted_score <= -12.0:
            consensus_bias = AIBias.BEARISH
        elif bull_weight == 0 and bear_weight == 0 and regime_bias != AIBias.NEUTRAL:
            consensus_bias = regime_bias
        else:
            consensus_bias = AIBias.NEUTRAL

        for key in weights:
            env = agent_outputs.get(key)
            if (
                env is not None
                and env.bias != AIBias.NEUTRAL
                and consensus_bias != AIBias.NEUTRAL
                and env.bias != consensus_bias
            ):
                disagreements.append(f"{key}:{env.bias.value}")

        return consensus_bias, {
            "consensus_bias": consensus_bias.value,
            "weighted_score": weighted_score,
            "agreement_pct": agreement_pct,
            "bullish_weight_pct": round((bull_weight / max(1e-9, total_weight)) * 100, 1),
            "bearish_weight_pct": round((bear_weight / max(1e-9, total_weight)) * 100, 1),
            "neutral_weight_pct": round((neut_weight / max(1e-9, total_weight)) * 100, 1),
            "disagreements": disagreements,
        }

    @staticmethod
    def _build_strategy_candidates(snapshot: dict[str, Any], bias: AIBias) -> list[AIStrategyCandidate]:
        regime = str((snapshot.get("regime") or {}).get("regime") or "SIDEWAYS_RANGE")
        if regime == "INSUFFICIENT_DATA":
            return []

        scored = snapshot.get("scored_strategy_candidates") or []
        matching: list[AIStrategyCandidate] = []
        prioritized = sorted(
            scored,
            key=lambda c: (
                1 if c.get("direction") == bias.value else 0,
                1 if c.get("capital_feasible", True) else 0,
                1 if c.get("status") == "CANDIDATE" else 0,
                float(c.get("quality_score") or 0),
            ),
            reverse=True,
        )
        for item in prioritized:
            if item.get("veto_reasons"):
                continue
            c_dir = str(item.get("direction") or "NEUTRAL")
            if bias != AIBias.NEUTRAL and c_dir not in {bias.value, "NEUTRAL"}:
                continue
            style = str(item.get("trading_style") or "INTRADAY").upper()
            if style not in {"SCALPING", "INTRADAY", "SWING"}:
                style = "INTRADAY"
            ttl = 60 if style == "SCALPING" else (900 if style == "SWING" else 180)
            matching.append(
                AIStrategyCandidate(
                    strategy_code=str(item["strategy_code"]),
                    direction=AIBias(c_dir) if c_dir in AIBias.__members__ else bias,
                    trading_style=style,
                    rationale=(
                        f"{item['strategy_code']} scored {item.get('quality_score')}/100 "
                        f"(quant_edge={item.get('quant_edge_pts')}, R:R={item.get('reward_to_risk')}, "
                        f"feasible={item.get('capital_feasible', True)})."
                    ),
                    invalidation_rule="Exit on regime flip, SL breach, or VWAP/EMA20 invalidation.",
                    ttl_seconds=ttl,
                )
            )
            if len(matching) >= 3:
                break

        if matching:
            return matching
        if scored and all(item.get("veto_reasons") for item in scored):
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
        capital_inr: Decimal | None = None,
        risk_pct: Decimal | None = None,
    ) -> dict[str, Any]:
        await self.ensure_agent_metadata(db)
        snapshot = await self.build_quant_snapshot(
            db,
            underlying,
            timeframe=timeframe,
            capital_inr=capital_inr,
            risk_pct=risk_pct,
        )
        triggered, trigger_reason = should_trigger_ai_analysis(snapshot)

        snapshot_hash = hashlib.sha256(json.dumps(snapshot, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        cache_key = f"ai:analysis:{snapshot_hash}"
        if not force:
            cached_res = await shared_cache.get_json(cache_key)
            if isinstance(cached_res, dict) and cached_res.get("analysis"):
                return {**cached_res, "cached": True}

        if not triggered and not force:
            run = AIModelRun(
                correlation_id=correlation_id_ctx.get() or str(uuid.uuid4()),
                underlying_name=snapshot["instrument"],
                trigger_reason=trigger_reason,
                status="SKIPPED_WAIT",
                completed_at=utc_now(),
            )
            db.add(run)
            await db.commit()
            return {
                "run_id": str(run.id),
                "decision": AIDecision.WAIT.value,
                "trigger_reason": trigger_reason,
                "snapshot": snapshot,
            }

        # Resolve DB model configs sequentially before running HTTP inference concurrently,
        # and commit AIModelRun before network calls so SQLite never holds a write lock during NIM latency.
        primary_agents = [a for a in NINE_AGENTS if a.agent_key not in {"independent_validation", "performance"}]
        validator_agent = AGENT_BY_KEY["independent_validation"]
        fb_model, _, _ = await resolve_model_for_profile(db, ModelProfile.FALLBACK, self.settings)
        resolved_profiles = [
            await resolve_model_for_profile(db, agent.model_profile, self.settings) for agent in primary_agents
        ]
        val_model_cfg = await resolve_model_for_profile(db, validator_agent.model_profile, self.settings)

        run = AIModelRun(
            correlation_id=correlation_id_ctx.get() or str(uuid.uuid4()),
            underlying_name=snapshot["instrument"],
            trigger_reason=trigger_reason,
            status="RUNNING",
        )
        db.add(run)
        await db.flush()
        run_id = run.id
        await db.commit()

        agent_outputs: dict[str, AgentOutputEnvelope] = {}
        pending_db_records: list[Any] = []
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
            err_msg = next((w for w in env.warnings if "DEGRADED" in w or "UNCONFIGURED" in w), None)
            pending_db_records.append(
                AIAgentOutput(
                    run_id=run_id,
                    agent_key=agent.agent_key,
                    model_id=m_id,
                    prompt_version=agent.prompt_version,
                    status="DEGRADED" if val_status == "DEGRADED_WAIT" else "COMPLETED",
                    latency_ms=latency_ms,
                    validation_status=val_status,
                    output_payload=env.model_dump(mode="json"),
                    error_detail=err_msg,
                )
            )
            if p_tok or c_tok:
                pending_db_records.append(
                    AICostRecord(
                        run_id=run_id,
                        agent_key=agent.agent_key,
                        model_id=m_id,
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        total_tokens=p_tok + c_tok,
                        estimated_cost_usd=cost,
                    )
                )

        # Agent 8: Independent Trade Validation challenges all outputs
        val_context = {
            **snapshot,
            "primary_agent_summaries": {k: v.model_dump(mode="json") for k, v in agent_outputs.items()},
        }
        val_m_id, val_temp, val_max_tok = val_model_cfg
        val_env, v_model, v_lat, vp_tok, vc_tok, v_cost, v_status = await self._invoke_agent_resolved(
            validator_agent,
            val_context,
            model_id=val_m_id,
            temp=val_temp,
            max_tok=val_max_tok,
            fb_model=fb_model,
        )
        agent_outputs[validator_agent.agent_key] = val_env
        pending_db_records.append(
            AIAgentOutput(
                run_id=run_id,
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
            pending_db_records.append(
                AICostRecord(
                    run_id=run_id,
                    agent_key=validator_agent.agent_key,
                    model_id=v_model,
                    prompt_tokens=vp_tok,
                    completion_tokens=vc_tok,
                    total_tokens=vp_tok + vc_tok,
                    estimated_cost_usd=v_cost,
                )
            )

        # Synthesize validated AIAnalysisResponse using weighted multi-agent consensus + adversarial veto
        regime_str = str(snapshot["regime"]["regime"])
        regime_enum = (
            AIMarketRegime(regime_str) if regime_str in AIMarketRegime.__members__ else AIMarketRegime.INSUFFICIENT_DATA
        )
        adaptive_mults: dict[str, float] = {}
        if self.settings.adaptive_learning_enabled:
            try:
                sb = await compute_learning_scoreboard(db, lookback_days=45)
                if sb.get("adaptive_ready"):
                    adaptive_mults = dict(sb.get("adaptive_agent_weights") or {})
            except Exception:
                adaptive_mults = {}
        bias_enum, consensus_summary = self._compute_agent_consensus(
            agent_outputs,
            snapshot,
            adaptive_multipliers=adaptive_mults,
        )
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
        intel_ctx = snapshot.get("market_intel") or {}
        event_blocked = bool(intel_ctx.get("event_risk_active"))
        if event_blocked:
            risk_flags.append("ACTIVE_BLOCKING_MARKET_EVENT")

        verdict = val_env.validation_verdict or ValidationVerdict.INSUFFICIENT_DATA
        agreement_pct = float(consensus_summary.get("agreement_pct") or 0.0)
        if data_quality != AIDataQuality.VALID or event_blocked:
            decision = AIDecision.WAIT
        elif verdict == ValidationVerdict.REJECT:
            decision = AIDecision.REJECT
        elif regime_enum == AIMarketRegime.HIGH_VOLATILITY and agreement_pct < 40.0:
            decision = AIDecision.WAIT
            risk_flags.append("LOW_AGENT_CONSENSUS_IN_HIGH_VOL")
        elif verdict == ValidationVerdict.INSUFFICIENT_DATA or not candidates:
            decision = AIDecision.WAIT
        else:
            decision = AIDecision.CANDIDATE

        avg_conf = int(sum(e.confidence for e in agent_outputs.values()) / max(1, len(agent_outputs)))
        if decision == AIDecision.CANDIDATE:
            non_vetoed_top = next(
                (c for c in snapshot.get("scored_strategy_candidates") or [] if not c.get("veto_reasons")),
                None,
            )
            mtf_score = int((snapshot.get("mtf_confluence") or {}).get("alignment_score") or 0)
            mtf_aligned = (bias_enum == AIBias.BULLISH and mtf_score >= 2) or (
                bias_enum == AIBias.BEARISH and mtf_score <= -2
            )
            if (
                non_vetoed_top
                and non_vetoed_top.get("capital_feasible")
                and float(non_vetoed_top.get("quality_score") or 0) >= 75.0
                and agreement_pct >= 75.0
                and mtf_aligned
            ):
                avg_conf = min(96, avg_conf + 5)
            elif any(c.get("veto_reasons") for c in (snapshot.get("scored_strategy_candidates") or [])[:2]):
                avg_conf = max(0, avg_conf - 6)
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
                f"{snapshot['instrument']} regime={regime_enum.value}, consensus_bias={bias_enum.value} "
                f"(agreement={consensus_summary['agreement_pct']}%), "
                f"independent_validation={verdict.value}, decision={decision.value}."
            ),
        )

        db_analysis = AIAnalysis(
            id=analysis.analysis_id,
            run_id=run_id,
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
        run_row = await db.get(AIModelRun, run_id)
        if run_row is not None:
            run_row.status = "COMPLETED"
            run_row.completed_at = utc_now()
        db.add_all(pending_db_records)
        db.add(db_analysis)
        await db.commit()

        preferred_code = (
            candidates[0].strategy_code
            if (decision == AIDecision.CANDIDATE and candidates)
            else None
        )
        scored_list = list(snapshot["scored_strategy_candidates"])
        scored_list.sort(
            key=lambda c: (
                1 if (preferred_code and c.get("strategy_code") == preferred_code) else 0,
                1 if c.get("capital_feasible") else 0,
                1 if c.get("status") == "CANDIDATE" else 0,
                1 if c.get("asset_class") != "FUTURES" else 0,
                float(c.get("quality_score") or 0),
            ),
            reverse=True,
        )
        top_scored = scored_list[0] if scored_list else None
        entry_val = Decimal(str(top_scored["proposed_entry_price"])) if top_scored else None
        opportunity_meta = {
            "strategy_code": top_scored["strategy_code"] if top_scored else None,
            "strategy_name": top_scored.get("strategy_name") if top_scored else None,
            "trading_style": top_scored.get("trading_style") if top_scored else None,
            "holding_mode": top_scored.get("holding_mode") if top_scored else "INTRADAY",
            "capital_feasible": top_scored.get("capital_feasible", True) if top_scored else False,
            "suggested_lots": top_scored.get("suggested_lots") if top_scored else None,
            "sizing_note": top_scored.get("sizing_note") if top_scored else None,
            "direction": top_scored["direction"] if top_scored else bias_enum.value,
            "quality_score": float(top_scored["quality_score"]) if top_scored else 0.0,
            "spot_price": snapshot["option_chain"].get("spot_price"),
            "entry_range": (
                f"₹{(entry_val * Decimal('0.99')).quantize(Decimal('0.05'))} – "
                f"₹{(entry_val * Decimal('1.01')).quantize(Decimal('0.05'))}"
                if entry_val is not None
                else None
            ),
            "proposed_entry_price": top_scored.get("proposed_entry_price") if top_scored else None,
            "stop_loss_price": top_scored["stop_loss_price"] if top_scored else None,
            "target_price": top_scored["target_price"] if top_scored else None,
            "max_loss_inr": top_scored["max_loss_per_lot_inr"] if top_scored else None,
            "estimated_margin_per_lot_inr": top_scored.get("estimated_margin_per_lot_inr") if top_scored else None,
            "prob_of_profit_pct": top_scored.get("prob_of_profit_pct") if top_scored else None,
            "breakevens": top_scored.get("breakevens") if top_scored else None,
            "legs": top_scored.get("legs") if top_scored else None,
            "reward_to_risk": top_scored["reward_to_risk"] if top_scored else None,
            "expiry_date": snapshot["option_chain"].get("expiry_date"),
            "liquidity_score": top_scored.get("min_liquidity_score") if top_scored else None,
            "risk_validation": (
                "PASSED_PRE_SCREEN"
                if decision == AIDecision.CANDIDATE and top_scored is not None
                else ("BLOCKED" if decision == AIDecision.REJECT else "WAIT")
            ),
            "data_freshness": data_quality.value,
            "data_timestamp_utc": snapshot["snapshot_ts_utc"],
            "proposal_ttl_seconds": candidates[0].ttl_seconds if candidates else 120,
        }

        result_payload = {
            "run_id": str(run.id),
            "trigger_reason": trigger_reason,
            "validation_verdict": verdict.value,
            "consensus": consensus_summary,
            "opportunity": opportunity_meta,
            "analysis": analysis.model_dump(mode="json"),
            "agent_outputs": {k: v.model_dump(mode="json") for k, v in agent_outputs.items()},
            "nim_configured": self.nim_client.is_configured(),
            "cached": False,
        }
        await shared_cache.set_json(cache_key, result_payload, ttl_seconds=60)
        return result_payload

    async def run_performance_review(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Execute Agent 9 (Performance Agent) over closed TradeJournal & BacktestMetric records."""
        await self.ensure_agent_metadata(db)
        j_stmt = select(TradeJournal).order_by(desc(TradeJournal.exit_ts)).limit(200)
        if user_id is not None:
            j_stmt = j_stmt.where(TradeJournal.user_id == user_id)
        journal_rows = (await db.scalars(j_stmt)).all()
        closed_rows = [r for r in journal_rows if r.outcome_status in {"WIN", "LOSS", "BREAKEVEN"}]
        rejected_rows = [r for r in journal_rows if r.outcome_status in {"REJECTED", "EXPIRED"}]

        total = len(closed_rows)
        wins = [r for r in closed_rows if r.net_pnl_inr > Decimal("0")]
        losses = [r for r in closed_rows if r.net_pnl_inr < Decimal("0")]
        net_pnl = sum((r.net_pnl_inr for r in closed_rows), Decimal("0.00"))
        charges = sum((r.charges_inr for r in closed_rows), Decimal("0.00"))
        slippage = sum((r.slippage_inr for r in closed_rows), Decimal("0.00"))
        win_rate = round((len(wins) / total) * 100.0, 2) if total > 0 else 0.0
        expectancy = (net_pnl / Decimal(total)).quantize(Decimal("0.01")) if total > 0 else Decimal("0.00")

        by_strategy: dict[str, dict[str, Any]] = {}
        for r in closed_rows:
            b = by_strategy.setdefault(r.strategy_code, {"trades": 0, "wins": 0, "net_pnl_inr": Decimal("0.00")})
            b["trades"] += 1
            if r.net_pnl_inr > Decimal("0"):
                b["wins"] += 1
            b["net_pnl_inr"] += r.net_pnl_inr

        bt_metrics = (await db.scalars(select(BacktestMetric).order_by(desc(BacktestMetric.created_at)).limit(5))).all()
        attribution_payload = {
            "instrument": "PORTFOLIO",
            "closed_trades": total,
            "wins": len(wins),
            "losses": len(losses),
            "rejected_or_expired_proposals": len(rejected_rows),
            "win_rate_pct": win_rate,
            "net_pnl_inr": str(net_pnl.quantize(Decimal("0.01"))),
            "expectancy_per_trade_inr": str(expectancy),
            "total_charges_inr": str(charges.quantize(Decimal("0.01"))),
            "total_slippage_inr": str(slippage.quantize(Decimal("0.01"))),
            "strategy_attribution": {
                k: {
                    "trades": v["trades"],
                    "win_rate_pct": round((v["wins"] / v["trades"]) * 100.0, 2),
                    "net_pnl_inr": str(v["net_pnl_inr"].quantize(Decimal("0.01"))),
                }
                for k, v in by_strategy.items()
            },
            "recent_backtests": [
                {
                    "total_trades": m.total_trades,
                    "net_pnl_inr": str(m.net_pnl_inr),
                    "profit_factor": str(m.profit_factor),
                    "max_drawdown_pct": str(m.max_drawdown_pct),
                }
                for m in bt_metrics
            ],
        }

        run = AIModelRun(
            correlation_id=correlation_id_ctx.get() or str(uuid.uuid4()),
            underlying_name="PORTFOLIO",
            trigger_reason="PERFORMANCE_ATTRIBUTION_REVIEW",
            status="RUNNING",
        )
        db.add(run)
        await db.flush()
        perf_run_id = run.id
        await db.commit()

        perf_agent = AGENT_BY_KEY["performance"]
        env, m_id, latency_ms, p_tok, c_tok, cost, val_status = await self._invoke_single_agent(
            db, perf_agent, attribution_payload
        )
        db.add(
            AIAgentOutput(
                run_id=perf_run_id,
                agent_key=perf_agent.agent_key,
                model_id=m_id,
                prompt_version=perf_agent.prompt_version,
                status="COMPLETED",
                latency_ms=latency_ms,
                validation_status=val_status,
                output_payload=env.model_dump(mode="json"),
            )
        )
        if p_tok or c_tok:
            db.add(
                AICostRecord(
                    run_id=perf_run_id,
                    agent_key=perf_agent.agent_key,
                    model_id=m_id,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=p_tok + c_tok,
                    estimated_cost_usd=cost,
                )
            )
        perf_run_row = await db.get(AIModelRun, perf_run_id)
        if perf_run_row is not None:
            perf_run_row.status = "COMPLETED"
            perf_run_row.completed_at = utc_now()
        await db.commit()
        return {
            "run_id": str(perf_run_id),
            "metrics": attribution_payload,
            "agent_output": env.model_dump(mode="json"),
            "validation_status": val_status,
        }

    async def sync_nim_models(self, db: AsyncSession) -> list[dict[str, Any]]:
        models = await self.nim_client.list_models()
        now = utc_now()
        available_ids = [str(item["id"]) for item in models]
        available_set = set(available_ids)
        existing = {
            m.model_id: m
            for m in (await db.scalars(select(AIModelRegistry).where(AIModelRegistry.provider == "nvidia_nim"))).all()
        }
        if available_ids:
            for m_id, row in existing.items():
                if m_id not in available_set:
                    row.is_available = False

        for item in models:
            m_id = str(item["id"])
            reg_row = existing.get(m_id)
            if reg_row is None:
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
                reg_row.is_available = True
                reg_row.last_verified_at = now
                reg_row.capabilities = item

        # Auto-repoint any active ModelProfile configs pointing to unavailable NIM models
        if available_ids:
            preferred = NvidiaNIMClient.pick_preferred_model(available_ids)
            if preferred:
                configs = (await db.scalars(select(AIModelConfig).where(AIModelConfig.is_active.is_(True)))).all()
                for cfg in configs:
                    if cfg.model_id not in available_set:
                        await upsert_model_profile_config(
                            db,
                            profile=ModelProfile(cfg.profile_name),
                            model_id=preferred,
                            temperature=str(cfg.temperature),
                            max_tokens=int(cfg.max_tokens),
                            timeout_seconds=int(cfg.timeout_seconds),
                        )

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
