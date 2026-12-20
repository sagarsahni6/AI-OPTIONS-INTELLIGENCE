"""Advanced 7-Agent AI Committee for Equity Delivery (CNC) with Live News & Social Sentiment."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.definitions import ModelProfile
from app.ai.models.router import resolve_all_model_profiles_with_provider
from app.ai.nim.client import NvidiaNIMClient
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.equity_delivery.ensemble import DeliveryHorizon, DeliverySignalScore, FactorInputs
from app.equity_delivery.risk_manager import DeliveryRiskPlan
from app.equity_delivery.sentiment_feeds import NewsAndSocialBundle
from app.equity_delivery.universe import EquityCandidate

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class DeliveryAgentDefinition:
    agent_key: str
    name: str
    specialty: str
    role_description: str
    model_profile: ModelProfile
    prompt_version: str
    system_prompt: str


DELIVERY_AGENTS: tuple[DeliveryAgentDefinition, ...] = (
    DeliveryAgentDefinition(
        agent_key="delivery_trend_momentum",
        name="Equity Trend & VCP Breakout Agent",
        specialty="Multi-EMA Trend • VCP BB Squeeze • 20D Range Breakouts",
        role_description=(
            "Evaluates daily/weekly EMA 20/50/200 structure, ADX momentum, SuperTrend, "
            "Volatility Contraction (BB Squeeze), and breakout readiness for Swing, Positional & Breakout Radar."
        ),
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v1.1.0",
        system_prompt=(
            "You are the Equity Trend & VCP Breakout Agent for Indian NSE/BSE Cash Delivery (CNC). "
            "Analyze EMA20/50/200 alignment, RSI14, ADX14, SuperTrend, Bollinger Band width squeeze, "
            "20D range position, and breakout signals. "
            "Return strict JSON: {bias: 'BULLISH'|'NEUTRAL'|'BEARISH', confidence: int 0..100, "
            "summary: str, observations: list[str], warnings: list[str]}."
        ),
    ),
    DeliveryAgentDefinition(
        agent_key="delivery_accumulation",
        name="Delivery% & Institutional Flow Agent",
        specialty="Delivery% Spikes • Up/Down Volume Ratio • FII/DII Flows",
        role_description=(
            "Tracks NSE Delivery% accumulation, 20D volume surges, up-day vs down-day volume "
            "imbalance, and institutional FII/DII cash flows to detect smart-money buying."
        ),
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v1.1.0",
        system_prompt=(
            "You are the Delivery% & Institutional Flow Agent for Indian Equities. "
            "Assess whether buying volume represents genuine positional accumulation (high delivery%, "
            "up-day volume dominance, FII/DII alignment) or retail exhaustion. "
            "Return strict JSON: {bias: 'BULLISH'|'NEUTRAL'|'BEARISH', confidence: int 0..100, "
            "summary: str, observations: list[str], warnings: list[str]}."
        ),
    ),
    DeliveryAgentDefinition(
        agent_key="delivery_fundamental_catalyst",
        name="Fundamental & Sector Rotation Agent",
        specialty="ROE • Debt/Equity • EPS Growth • Valuation & RS vs NIFTY",
        role_description=(
            "Audits ROE%, Debt-to-Equity, YoY EPS growth, PE vs sector median, and 20-day "
            "relative strength vs NIFTY to ensure holdings have fundamental and sector tailwinds."
        ),
        model_profile=ModelProfile.PRIMARY_REASONING,
        prompt_version="v1.1.0",
        system_prompt=(
            "You are the Fundamental Quality & Sector Rotation Agent for Equity Delivery. "
            "Evaluate ROE, leverage (D/E), EPS growth, sector valuation ratio, and 20D relative "
            "strength vs NIFTY. Flag high-debt traps or weak earnings for Positional holds. "
            "Return strict JSON: {bias: 'BULLISH'|'NEUTRAL'|'BEARISH', confidence: int 0..100, "
            "summary: str, observations: list[str], warnings: list[str]}."
        ),
    ),
    DeliveryAgentDefinition(
        agent_key="delivery_news_catalyst",
        name="News & Corporate Catalyst Agent",
        specialty="Live Headlines • Order Wins • Earnings & Regulatory Alerts",
        role_description=(
            "Scans live Google News India, Economic Times, and corporate headlines for earnings "
            "surprises, order wins, buybacks, or hard bearish blockers (SEBI probes, fraud, downgrades)."
        ),
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v1.0.0",
        system_prompt=(
            "You are the News & Corporate Catalyst Agent for Indian NSE/BSE stocks. "
            "Analyze the provided live news headlines and catalyst flags. Highlight concrete positive "
            "catalysts (order wins, profit jumps, buybacks, upgrades) and strictly warn on regulatory "
            "probes, fraud, defaults, or downgrades. "
            "Return strict JSON: {bias: 'BULLISH'|'NEUTRAL'|'BEARISH', confidence: int 0..100, "
            "summary: str, observations: list[str], warnings: list[str]}."
        ),
    ),
    DeliveryAgentDefinition(
        agent_key="delivery_social_sentiment",
        name="Social Media & Retail Buzz Agent",
        specialty="Reddit India • StockTwits • Buzz Velocity & Pump-Trap Guard",
        role_description=(
            "Monitors Reddit (r/IndianStockMarket, DalalStreetTalks, IndiaInvestments) and StockTwits "
            "retail sentiment, buzz velocity, and detects euphoric pump-and-dump divergences."
        ),
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v1.0.0",
        system_prompt=(
            "You are the Social Media & Retail Buzz Agent for Indian stocks. "
            "Evaluate Reddit and StockTwits sentiment, buzz velocity, and hype/spam signals. "
            "If social euphoria is extreme while institutional delivery accumulation is weak, flag "
            "PUMP_TRAP_RISK and set bias=NEUTRAL/BEARISH. "
            "Return strict JSON: {bias: 'BULLISH'|'NEUTRAL'|'BEARISH', confidence: int 0..100, "
            "summary: str, observations: list[str], warnings: list[str]}."
        ),
    ),
    DeliveryAgentDefinition(
        agent_key="delivery_circuit_risk",
        name="Circuit-Guard & ATR Risk Agent",
        specialty="Liquidity Turnover • Upper/Lower Circuit Guard • ATR Sizing",
        role_description=(
            "Enforces liquidity floors, prevents chasing stocks near 10%/20% upper circuits, "
            "checks macro event risk, and validates ATR Stop-Loss and T1/T2 reward-to-risk."
        ),
        model_profile=ModelProfile.PRIMARY_REASONING,
        prompt_version="v1.1.0",
        system_prompt=(
            "You are the Circuit-Guard & ATR Risk Agent for Equity Delivery. "
            "Audit daily % move vs upper-circuit proximity (>=7% caution), RSI overextension (>75), "
            "turnover liquidity, macro event risk, and ATR SL/T1/T2 R:R ratios. "
            "Return strict JSON: {bias: 'BULLISH'|'NEUTRAL'|'BEARISH', confidence: int 0..100, "
            "summary: str, observations: list[str], warnings: list[str]}."
        ),
    ),
    DeliveryAgentDefinition(
        agent_key="delivery_committee_judge",
        name="Delivery Committee Strategist (Judge)",
        specialty="2-Stage Debate • Contradiction Audit • Catalyst Veto",
        role_description=(
            "Synthesizes all 6 specialist Delivery agents (including News & Social Sentiment), "
            "detects contradictions/pump traps, enforces hard-news vetoes, and sets the final verdict."
        ),
        model_profile=ModelProfile.INDEPENDENT_REVIEWER,
        prompt_version="v2.0.0",
        system_prompt=(
            "You are the Delivery Committee Strategist (Independent Judge) for NSE/BSE CNC Delivery. "
            "Review all 6 specialist reports (Trend/VCP, Delivery%, Fundamentals, News Catalyst, Social "
            "Sentiment, Circuit Risk), contradictions, and hard catalyst flags. Never issue STRONG_BUY "
            "if hard_negative_catalyst or pump_trap_risk is true. Return strict JSON: "
            "{verdict: 'STRONG_BUY'|'ACCUMULATE'|'WATCH'|'AVOID', adjustment: float -12..12, "
            "confidence: int 0..100, summary: str, catalyst_summary: str, "
            "invalidation_rule: str, observations: list[str], warnings: list[str]}."
        ),
    ),
)

DELIVERY_AGENT_BY_KEY: dict[str, DeliveryAgentDefinition] = {a.agent_key: a for a in DELIVERY_AGENTS}

# Horizon-specific specialist consensus weights across the 6 Stage-1 specialists
SPECIALIST_CONSENSUS_WEIGHTS: dict[DeliveryHorizon, dict[str, float]] = {
    DeliveryHorizon.SWING: {
        "delivery_trend_momentum": 0.24,
        "delivery_accumulation": 0.20,
        "delivery_fundamental_catalyst": 0.12,
        "delivery_news_catalyst": 0.18,
        "delivery_social_sentiment": 0.10,
        "delivery_circuit_risk": 0.16,
    },
    DeliveryHorizon.POSITIONAL: {
        "delivery_trend_momentum": 0.16,
        "delivery_accumulation": 0.16,
        "delivery_fundamental_catalyst": 0.28,
        "delivery_news_catalyst": 0.18,
        "delivery_social_sentiment": 0.06,
        "delivery_circuit_risk": 0.16,
    },
    DeliveryHorizon.BREAKOUT_RADAR: {
        "delivery_trend_momentum": 0.24,
        "delivery_accumulation": 0.22,
        "delivery_fundamental_catalyst": 0.06,
        "delivery_news_catalyst": 0.16,
        "delivery_social_sentiment": 0.14,
        "delivery_circuit_risk": 0.18,
    },
}

_DELIVERY_AGENT_TELEMETRY: dict[str, dict[str, Any]] = {}


@dataclass(frozen=True)
class DeliveryAgentReport:
    agent_key: str
    name: str
    specialty: str
    bias: str
    confidence: int
    summary: str
    observations: list[str]
    warnings: list[str]
    model_id: str | None
    latency_ms: int
    used_nim: bool
    verdict: str | None = None
    adjustment: float = 0.0
    catalyst_summary: str = ""
    invalidation_rule: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_key": self.agent_key,
            "name": self.name,
            "specialty": self.specialty,
            "bias": self.bias,
            "confidence": self.confidence,
            "summary": self.summary,
            "observations": self.observations,
            "warnings": self.warnings,
            "model_id": self.model_id,
            "latency_ms": self.latency_ms,
            "used_nim": self.used_nim,
            "verdict": self.verdict,
            "adjustment": round(self.adjustment, 2),
            "catalyst_summary": self.catalyst_summary,
            "invalidation_rule": self.invalidation_rule,
        }


@dataclass(frozen=True)
class CommitteeEvaluation:
    symbol: str
    verdict: str
    adjustment: float
    catalyst_summary: str
    invalidation_rule: str
    supporting_evidence: list[str]
    risk_flags: list[str]
    nim_model_used: str | None
    agreement_pct: float
    contradictions: list[str] = field(default_factory=list)
    reports: list[DeliveryAgentReport] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "verdict": self.verdict,
            "adjustment": round(self.adjustment, 2),
            "catalyst_summary": self.catalyst_summary,
            "invalidation_rule": self.invalidation_rule,
            "supporting_evidence": self.supporting_evidence,
            "risk_flags": self.risk_flags,
            "nim_model_used": self.nim_model_used,
            "agreement_pct": round(self.agreement_pct, 1),
            "contradictions": self.contradictions,
            "agents": [r.to_dict() for r in self.reports],
        }


def get_delivery_agents_status() -> list[dict[str, Any]]:
    """Return catalog + latest run telemetry for all 7 Equity Delivery AI Agents."""
    items: list[dict[str, Any]] = []
    for agent in DELIVERY_AGENTS:
        tel = _DELIVERY_AGENT_TELEMETRY.get(agent.agent_key) or {}
        items.append(
            {
                "agent_key": agent.agent_key,
                "name": agent.name,
                "specialty": agent.specialty,
                "role_description": agent.role_description,
                "model_profile": agent.model_profile.value,
                "prompt_version": agent.prompt_version,
                "latest_status": tel.get("status", "READY"),
                "latest_symbol": tel.get("symbol"),
                "latest_model_id": tel.get("model_id"),
                "latest_latency_ms": tel.get("latency_ms"),
                "latest_used_nim": tel.get("used_nim", False),
                "latest_run_at": tel.get("run_at"),
                "latest_output": tel.get("output"),
            }
        )
    return items


_NUMBER_TOKEN_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")


def _snapshot_numbers(payload: dict[str, Any]) -> list[float]:
    """All numeric leaves of the snapshot payload (the grounding universe)."""
    out: list[float] = []

    def _walk(node: Any) -> None:
        if isinstance(node, bool):
            return
        if isinstance(node, (int, float)):
            out.append(float(node))
        elif isinstance(node, dict):
            for v in node.values():
                _walk(v)
        elif isinstance(node, (list, tuple)):
            for v in node:
                _walk(v)

    _walk(payload)
    return out


def _number_is_grounded(value: float, allowed: list[float]) -> bool:
    # Small counts ("6 agents", "3 sessions") and years are structural.
    if value == int(value) and 0 <= value <= 12:
        return True
    if 1990 <= value <= 2100 and value == int(value):
        return True
    for ref in allowed:
        if ref == 0:
            if abs(value) <= 0.6:
                return True
            continue
        if abs(value - ref) <= max(0.6, abs(ref) * 0.02):
            return True
    return False


def _text_is_grounded(text: str, allowed: list[float]) -> bool:
    """True when every number cited in ``text`` exists in the snapshot."""
    for token in _NUMBER_TOKEN_RE.findall(text or ""):
        try:
            value = float(token.replace(",", ""))
        except ValueError:
            continue
        if not _number_is_grounded(value, allowed):
            return False
    return True


def _parse_confidence_pct(raw_val: Any, default: int = 65) -> int:
    """Parse 0-100 confidence, scaling fractional 0.0-1.0 LLM probabilities cleanly."""
    if raw_val is None or isinstance(raw_val, bool):
        return default
    if isinstance(raw_val, float):
        scaled = raw_val * 100.0 if (0.0 < raw_val <= 1.0) else raw_val
        return max(0, min(100, int(round(scaled))))
    if isinstance(raw_val, int):
        return max(0, min(100, raw_val))
    s = str(raw_val).strip().rstrip("%").strip()
    try:
        num = float(s)
        scaled = num * 100.0 if (0.0 < num <= 1.0 and "." in s) else num
        return max(0, min(100, int(round(scaled))))
    except ValueError:
        return default


class DeliveryAgentOrchestrator:
    """Coordinates the 7-Agent Equity Delivery Committee (Stage-1 Specialists + Stage-2 Debate Judge)."""

    def __init__(self, nim_client: NvidiaNIMClient | None = None) -> None:
        self.nim_client = nim_client or NvidiaNIMClient()

    async def resolve_runtime_profiles(
        self,
        db: AsyncSession,
        *,
        use_nim_ai: bool = True,
    ) -> tuple[bool, dict[ModelProfile, tuple[str, str, float, int, int]], list[str]]:
        """Resolve AI model profiles & fallback NIM catalog once before concurrent committee runs."""
        settings_obj = get_settings()
        nim_ready = use_nim_ai and self.nim_client.is_configured()
        if not nim_ready:
            return False, {}, []
        profile_models: dict[ModelProfile, tuple[str, str, float, int, int]] = {}
        available_ids: list[str] = []
        try:
            profile_models = await resolve_all_model_profiles_with_provider(db, settings_obj)
            if any(not m_id for _prov, m_id, _, _, _ in profile_models.values()):
                catalog = await self.nim_client.list_models()
                available_ids = [str(m["id"]) for m in catalog if m.get("id")]
        except Exception as exc:
            logger.warning("delivery_agents_profile_resolve_fallback", error=str(exc))
            return False, {}, []
        return True, profile_models, available_ids

    async def evaluate_candidate(
        self,
        db: AsyncSession,
        *,
        candidate: EquityCandidate,
        score: DeliverySignalScore,
        inputs: FactorInputs,
        risk_plan: DeliveryRiskPlan,
        horizon: DeliveryHorizon,
        nifty_regime: str,
        fii_bias: str,
        event_risk_active: bool,
        sentiment_bundle: NewsAndSocialBundle | None = None,
        use_nim_ai: bool = True,
        resolved_runtime: tuple[bool, dict[ModelProfile, tuple[str, str, float, int, int]], list[str]] | None = None,
    ) -> CommitteeEvaluation:
        """Run all 6 specialist agents in parallel, detect contradictions, then run Judge synthesis."""
        payload = self._build_snapshot_payload(
            candidate=candidate,
            score=score,
            inputs=inputs,
            risk_plan=risk_plan,
            horizon=horizon,
            nifty_regime=nifty_regime,
            fii_bias=fii_bias,
            event_risk_active=event_risk_active,
            sentiment_bundle=sentiment_bundle,
        )

        settings_obj = get_settings()
        if resolved_runtime is not None:
            nim_ready, profile_models, available_ids = resolved_runtime
        else:
            nim_ready, profile_models, available_ids = await self.resolve_runtime_profiles(
                db, use_nim_ai=use_nim_ai
            )

        stage1_keys = (
            "delivery_trend_momentum",
            "delivery_accumulation",
            "delivery_fundamental_catalyst",
            "delivery_news_catalyst",
            "delivery_social_sentiment",
            "delivery_circuit_risk",
        )
        if nim_ready and settings_obj.ai_two_tier_fast_mode:
            stage1_reports = await self._run_specialist_panel(
                stage1_keys,
                payload=payload,
                candidate=candidate,
                score=score,
                inputs=inputs,
                risk_plan=risk_plan,
                horizon=horizon,
                fii_bias=fii_bias,
                event_risk_active=event_risk_active,
                sentiment_bundle=sentiment_bundle,
                profile_models=profile_models,
                available_ids=available_ids,
            )
        else:
            stage1_reports = list(
                await asyncio.gather(
                    *(
                        self._run_specialist(
                            DELIVERY_AGENT_BY_KEY[k],
                            payload=payload,
                            candidate=candidate,
                            score=score,
                            inputs=inputs,
                            risk_plan=risk_plan,
                            horizon=horizon,
                            fii_bias=fii_bias,
                            event_risk_active=event_risk_active,
                            sentiment_bundle=sentiment_bundle,
                            nim_ready=nim_ready,
                            profile_models=profile_models,
                            available_ids=available_ids,
                        )
                        for k in stage1_keys
                    )
                )
            )

        agreement_pct, contradictions = self._analyze_debate_contradictions(
            stage1_reports,
            horizon=horizon,
            inputs=inputs,
            sentiment_bundle=sentiment_bundle,
        )

        judge_report = await self._run_judge(
            DELIVERY_AGENT_BY_KEY["delivery_committee_judge"],
            payload=payload,
            specialist_reports=stage1_reports,
            agreement_pct=agreement_pct,
            contradictions=contradictions,
            score=score,
            inputs=inputs,
            risk_plan=risk_plan,
            horizon=horizon,
            sentiment_bundle=sentiment_bundle,
            nim_ready=nim_ready,
            profile_models=profile_models,
            available_ids=available_ids,
        )

        all_reports = [*stage1_reports, judge_report]
        now_iso = utc_now().isoformat()
        for rep in all_reports:
            _DELIVERY_AGENT_TELEMETRY[rep.agent_key] = {
                "status": "NIM_ACTIVE" if rep.used_nim else "QUANT_ENGINE",
                "symbol": candidate.symbol,
                "model_id": rep.model_id,
                "latency_ms": rep.latency_ms,
                "used_nim": rep.used_nim,
                "run_at": now_iso,
                "output": rep.to_dict(),
            }

        evidence: list[str] = list(inputs.supporting_evidence)
        flags: list[str] = list(inputs.risk_flags)
        # Numeric grounding: agent prose may only cite numbers that exist in
        # the snapshot payload. Ungrounded observations are dropped from
        # evidence (and counted) instead of reaching the user as facts.
        allowed_numbers = _snapshot_numbers(payload)
        dropped_ungrounded = 0
        for rep in all_reports:
            for obs in rep.observations[:2]:
                if not _text_is_grounded(obs, allowed_numbers):
                    dropped_ungrounded += 1
                    continue
                if obs not in evidence:
                    evidence.append(obs)
            for warn in rep.warnings[:2]:
                if warn not in flags:
                    flags.append(warn)
        if dropped_ungrounded:
            flags.append(
                f"UNGROUNDED_CLAIMS_DROPPED: {dropped_ungrounded} agent observation(s) "
                "cited numbers absent from the market snapshot"
            )
        for c in contradictions:
            if c not in flags:
                flags.append(c)

        nim_model_used = next((r.model_id for r in reversed(all_reports) if r.used_nim and r.model_id), None)
        return CommitteeEvaluation(
            symbol=candidate.symbol,
            verdict=judge_report.verdict or "ACCUMULATE",
            adjustment=judge_report.adjustment,
            catalyst_summary=judge_report.catalyst_summary or judge_report.summary,
            invalidation_rule=judge_report.invalidation_rule
            or f"Exit on daily close below hard SL ₹{risk_plan.stop_loss:.2f}",
            supporting_evidence=evidence[:10],
            risk_flags=flags[:10],
            nim_model_used=nim_model_used,
            agreement_pct=agreement_pct,
            contradictions=contradictions,
            reports=all_reports,
        )

    async def evaluate_holding_recheck(
        self,
        db: AsyncSession,
        *,
        candidate: EquityCandidate,
        score: DeliverySignalScore,
        inputs: FactorInputs,
        risk_plan: DeliveryRiskPlan,
        horizon: DeliveryHorizon,
        nifty_regime: str,
        fii_bias: str,
        event_risk_active: bool,
        sentiment_bundle: NewsAndSocialBundle | None,
        avg_price: float,
        current_price: float,
        trailing_sl: float,
        target_1: float,
        t1_hit: bool,
        hold_days: int,
        use_nim_ai: bool = True,
    ) -> dict[str, Any]:
        """Re-evaluate an open CNC position with fresh technicals, MTF, and News/Social feeds."""
        committee = await self.evaluate_candidate(
            db,
            candidate=candidate,
            score=score,
            inputs=inputs,
            risk_plan=risk_plan,
            horizon=horizon,
            nifty_regime=nifty_regime,
            fii_bias=fii_bias,
            event_risk_active=event_risk_active,
            sentiment_bundle=sentiment_bundle,
            use_nim_ai=use_nim_ai,
        )
        pnl_pct = ((current_price - avg_price) / avg_price * 100.0) if avg_price > 0 else 0.0
        hard_neg = bool(sentiment_bundle and sentiment_bundle.hard_negative_catalyst)
        pump_trap = bool(sentiment_bundle and sentiment_bundle.pump_trap_risk)
        suggested_sl = round(trailing_sl, 2)

        if hard_neg or (committee.verdict == "AVOID" and pnl_pct < 2.0):
            action = "EXIT_NOW"
            headline = "Hard negative news catalyst or structural breakdown — exit CNC position."
        elif not t1_hit and current_price >= target_1 * 0.985 and pnl_pct >= 5.0:
            action = "BOOK_PARTIAL"
            headline = f"Near/above T1 (+{pnl_pct:.1f}%): book 50% profit and raise SL to breakeven."
            suggested_sl = round(max(trailing_sl, avg_price), 2)
        elif pump_trap or (pnl_pct >= 3.0 and (committee.agreement_pct < 65.0 or committee.contradictions)):
            action = "TRAIL_SL_TIGHTER"
            lock_floor = avg_price * (1.015 if pnl_pct >= 4.0 else 1.0)
            atr_tight = current_price - max(risk_plan.atr_14 * 1.1, current_price * 0.01)
            suggested_sl = round(max(trailing_sl, lock_floor, atr_tight), 2)
            headline = f"Protect +{pnl_pct:.1f}% gain amid caution/hype: tighten SL to ₹{suggested_sl:.2f}."
        else:
            action = "HOLD"
            headline = (
                f"Trend & sentiment constructive ({committee.agreement_pct:.0f}% agreement): "
                f"keep holding with Trailing SL ₹{trailing_sl:.2f}."
            )

        return {
            "symbol": candidate.symbol,
            "recommendation": action,
            "headline": headline,
            "pnl_pct": round(pnl_pct, 2),
            "hold_days": hold_days,
            "current_trailing_sl": round(trailing_sl, 2),
            "suggested_trailing_sl": suggested_sl,
            "ai_verdict": committee.verdict,
            "agreement_pct": committee.agreement_pct,
            "contradictions": committee.contradictions,
            "catalyst_summary": committee.catalyst_summary,
            "agent_committee": [r.to_dict() for r in committee.reports],
            "live_news": list(sentiment_bundle.headlines[:4]) if sentiment_bundle else [],
        }

    @staticmethod
    def _analyze_debate_contradictions(
        specialist_reports: list[DeliveryAgentReport],
        *,
        horizon: DeliveryHorizon,
        inputs: FactorInputs,
        sentiment_bundle: NewsAndSocialBundle | None,
    ) -> tuple[float, list[str]]:
        """Compute weighted specialist agreement % and explicit cross-agent contradictions."""
        weights = SPECIALIST_CONSENSUS_WEIGHTS[horizon]
        by_key = {r.agent_key: r for r in specialist_reports}
        bullish_w = sum(
            weights.get(r.agent_key, 0.15) * (r.confidence / 100.0)
            for r in specialist_reports
            if r.bias == "BULLISH"
        )
        total_w = sum(weights.get(r.agent_key, 0.15) * max(0.25, r.confidence / 100.0) for r in specialist_reports)
        agreement_pct = round((bullish_w / max(0.01, total_w)) * 100.0, 1)

        contradictions: list[str] = []
        acc_rep = by_key.get("delivery_accumulation")
        soc_rep = by_key.get("delivery_social_sentiment")
        news_rep = by_key.get("delivery_news_catalyst")
        trend_rep = by_key.get("delivery_trend_momentum")

        if soc_rep and acc_rep and soc_rep.bias == "BULLISH" and inputs.volume_delivery_score < 52.0:
            contradictions.append(
                "SOCIAL_VS_INSTITUTIONAL_DIVERGENCE: Social buzz is bullish while Delivery%/accumulation is weak."
            )
        if news_rep and trend_rep and news_rep.bias == "BEARISH" and trend_rep.bias == "BULLISH":
            contradictions.append(
                "NEWS_VS_TECHNICAL_CONFLICT: Negative news headlines conflict with bullish chart structure."
            )
        if sentiment_bundle and sentiment_bundle.pump_trap_risk:
            contradictions.append(
                "PUMP_TRAP_DIVERGENCE: Retail hype spike detected without institutional accumulation support."
            )
        if sentiment_bundle and sentiment_bundle.hard_negative_catalyst:
            contradictions.append(
                "HARD_CATALYST_VETO: Severe negative corporate/regulatory news blocks high conviction."
            )
        return agreement_pct, contradictions

    def _resolve_model(
        self,
        profile: ModelProfile,
        profile_models: dict[ModelProfile, tuple[str, str, float, int, int]],
        available_ids: list[str],
    ) -> tuple[str, str, float, int, float]:
        prov, m_id, temp, max_tok, timeout_s = profile_models.get(profile, ("nvidia_nim", "", 0.1, 1400, 15))
        if not m_id and available_ids:
            m_id = self.nim_client.pick_model_for_profile(available_ids, profile) or ""
        return prov, m_id, temp, min(max_tok, 1800), min(float(timeout_s), 20.0)

    async def _run_specialist_panel(
        self,
        stage1_keys: tuple[str, ...],
        *,
        payload: dict[str, Any],
        candidate: EquityCandidate,
        score: DeliverySignalScore,
        inputs: FactorInputs,
        risk_plan: DeliveryRiskPlan,
        horizon: DeliveryHorizon,
        fii_bias: str,
        event_risk_active: bool,
        sentiment_bundle: NewsAndSocialBundle | None,
        profile_models: dict[ModelProfile, tuple[str, str, float, int, int]],
        available_ids: list[str],
    ) -> list[DeliveryAgentReport]:
        """Run all 6 equity specialist agents via one consolidated low-latency LLM panel call."""
        t0 = time.perf_counter()
        prov, m_id, temp, max_tok, timeout_s = self._resolve_model(
            ModelProfile.FAST_ANALYTICAL, profile_models, available_ids
        )
        parsed: dict[str, Any] = {}
        res_model = m_id
        res_lat = 0
        used_nim = False
        if m_id:
            try:
                sys_prompt = (
                    "You are an institutional NSE Cash/CNC Equity Delivery 6-Specialist Research Panel. "
                    f"Evaluate ONLY these specialist keys: {', '.join(stage1_keys)}. "
                    'Respond ONLY with JSON: {"agents": {"<agent_key>": {"bias": "BULLISH|NEUTRAL|BEARISH", '
                    '"confidence": 0-100, "summary": "...", "observations": ["..."], "warnings": ["..."]}}}.'
                )
                res = await self.nim_client.chat_completion(
                    profile=ModelProfile.FAST_ANALYTICAL,
                    model_id=m_id,
                    provider=prov,
                    system_prompt=sys_prompt,
                    user_payload={"panel_keys": list(stage1_keys), **payload},
                    temperature=temp,
                    max_tokens=max(max_tok, 1600),
                    timeout_seconds=timeout_s,
                    enable_thinking=False,
                )
                parsed = res.parsed_json if isinstance(res.parsed_json, dict) else {}
                res_model = res.model_id
                res_lat = res.latency_ms
                used_nim = True
            except Exception as exc:
                logger.warning("delivery_specialist_panel_fallback", error=str(exc))

        agents_map = parsed.get("agents") if isinstance(parsed.get("agents"), dict) else None
        reports: list[DeliveryAgentReport] = []
        for k in stage1_keys:
            agent = DELIVERY_AGENT_BY_KEY[k]
            item = agents_map.get(k) if agents_map else None
            has_single_dict = used_nim and isinstance(parsed, dict) and ("bias" in parsed or "summary" in parsed)
            if isinstance(item, dict) or has_single_dict:
                raw = item if isinstance(item, dict) else parsed
                bias = str(raw.get("bias") or "NEUTRAL").upper()
                if bias not in {"BULLISH", "NEUTRAL", "BEARISH"}:
                    bias = "NEUTRAL"
                conf = _parse_confidence_pct(raw.get("confidence"), default=65)
                obs = [str(x)[:180] for x in (raw.get("observations") or [])[:4] if str(x).strip()]
                warns = [str(x)[:180] for x in (raw.get("warnings") or [])[:4] if str(x).strip()]
                reports.append(
                    DeliveryAgentReport(
                        agent_key=agent.agent_key,
                        name=agent.name,
                        specialty=agent.specialty,
                        bias=bias,
                        confidence=conf,
                        summary=str(raw.get("summary") or "")[:360] or f"{agent.name} evaluated {candidate.symbol}.",
                        observations=obs,
                        warnings=warns,
                        model_id=res_model,
                        latency_ms=res_lat,
                        used_nim=True,
                    )
                )
            else:
                det = self._deterministic_specialist(
                    agent,
                    candidate=candidate,
                    score=score,
                    inputs=inputs,
                    risk_plan=risk_plan,
                    horizon=horizon,
                    fii_bias=fii_bias,
                    event_risk_active=event_risk_active,
                    sentiment_bundle=sentiment_bundle,
                )
                elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
                reports.append(
                    DeliveryAgentReport(
                        agent_key=det.agent_key,
                        name=det.name,
                        specialty=det.specialty,
                        bias=det.bias,
                        confidence=det.confidence,
                        summary=det.summary,
                        observations=det.observations,
                        warnings=det.warnings,
                        model_id="deterministic-quant-v2",
                        latency_ms=elapsed_ms,
                        used_nim=False,
                    )
                )
        return reports

    async def _run_specialist(
        self,
        agent: DeliveryAgentDefinition,
        *,
        payload: dict[str, Any],
        candidate: EquityCandidate,
        score: DeliverySignalScore,
        inputs: FactorInputs,
        risk_plan: DeliveryRiskPlan,
        horizon: DeliveryHorizon,
        fii_bias: str,
        event_risk_active: bool,
        sentiment_bundle: NewsAndSocialBundle | None,
        nim_ready: bool,
        profile_models: dict[ModelProfile, tuple[str, str, float, int, int]],
        available_ids: list[str],
    ) -> DeliveryAgentReport:
        t0 = time.perf_counter()
        if nim_ready:
            prov, m_id, temp, max_tok, timeout_s = self._resolve_model(
                agent.model_profile, profile_models, available_ids
            )
            if m_id:
                try:
                    res = await self.nim_client.chat_completion(
                        profile=agent.model_profile,
                        model_id=m_id,
                        provider=prov,
                        system_prompt=agent.system_prompt,
                        user_payload=payload,
                        temperature=temp,
                        max_tokens=max_tok,
                        timeout_seconds=timeout_s,
                        enable_thinking=False,
                    )
                    parsed = res.parsed_json
                    bias = str(parsed.get("bias") or "NEUTRAL").upper()
                    if bias not in {"BULLISH", "NEUTRAL", "BEARISH"}:
                        bias = "NEUTRAL"
                    conf = _parse_confidence_pct(parsed.get("confidence"), default=65)
                    obs = [str(x)[:180] for x in (parsed.get("observations") or [])[:4] if str(x).strip()]
                    warns = [str(x)[:180] for x in (parsed.get("warnings") or [])[:4] if str(x).strip()]
                    return DeliveryAgentReport(
                        agent_key=agent.agent_key,
                        name=agent.name,
                        specialty=agent.specialty,
                        bias=bias,
                        confidence=conf,
                        summary=str(parsed.get("summary") or "")[:360] or f"{agent.name} evaluated {candidate.symbol}.",
                        observations=obs,
                        warnings=warns,
                        model_id=res.model_id,
                        latency_ms=res.latency_ms,
                        used_nim=True,
                    )
                except Exception as exc:
                    logger.warning("delivery_specialist_nim_fallback", agent=agent.agent_key, error=str(exc))

        report = self._deterministic_specialist(
            agent,
            candidate=candidate,
            score=score,
            inputs=inputs,
            risk_plan=risk_plan,
            horizon=horizon,
            fii_bias=fii_bias,
            event_risk_active=event_risk_active,
            sentiment_bundle=sentiment_bundle,
        )
        elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
        return DeliveryAgentReport(
            agent_key=report.agent_key,
            name=report.name,
            specialty=report.specialty,
            bias=report.bias,
            confidence=report.confidence,
            summary=report.summary,
            observations=report.observations,
            warnings=report.warnings,
            model_id="deterministic-quant-v2",
            latency_ms=elapsed_ms,
            used_nim=False,
        )

    async def _run_judge(
        self,
        agent: DeliveryAgentDefinition,
        *,
        payload: dict[str, Any],
        specialist_reports: list[DeliveryAgentReport],
        agreement_pct: float,
        contradictions: list[str],
        score: DeliverySignalScore,
        inputs: FactorInputs,
        risk_plan: DeliveryRiskPlan,
        horizon: DeliveryHorizon,
        sentiment_bundle: NewsAndSocialBundle | None,
        nim_ready: bool,
        profile_models: dict[ModelProfile, tuple[str, str, float, int, int]],
        available_ids: list[str],
    ) -> DeliveryAgentReport:
        t0 = time.perf_counter()
        hard_neg = bool(sentiment_bundle and sentiment_bundle.hard_negative_catalyst)
        pump_trap = bool(sentiment_bundle and sentiment_bundle.pump_trap_risk)

        if nim_ready:
            prov, m_id, temp, max_tok, timeout_s = self._resolve_model(
                agent.model_profile, profile_models, available_ids
            )
            if m_id:
                try:
                    # Judge blinding: the judge synthesizes specialist reports
                    # and raw market facts WITHOUT the ensemble quant score or
                    # factor scores, so it cannot anchor on the number it is
                    # meant to independently check.
                    blinded_payload = {
                        k: v for k, v in payload.items() if k not in {"quant_score", "factors"}
                    }
                    judge_payload = {
                        **blinded_payload,
                        "agreement_pct": agreement_pct,
                        "contradictions": contradictions,
                        "specialist_reports": [r.to_dict() for r in specialist_reports],
                    }
                    res = await self.nim_client.chat_completion(
                        profile=agent.model_profile,
                        model_id=m_id,
                        provider=prov,
                        system_prompt=agent.system_prompt,
                        user_payload=judge_payload,
                        temperature=temp,
                        max_tokens=max_tok,
                        timeout_seconds=timeout_s,
                        enable_thinking=bool(get_settings().ai_enable_thinking_on_judge),
                    )
                    parsed = res.parsed_json
                    verdict = str(parsed.get("verdict") or "ACCUMULATE").upper()
                    if verdict not in {"STRONG_BUY", "ACCUMULATE", "WATCH", "AVOID"}:
                        verdict = "ACCUMULATE"
                    adj = max(-12.0, min(12.0, float(parsed.get("adjustment") or 0.0)))
                    if hard_neg:
                        verdict = "AVOID"
                        adj = min(adj, -10.0)
                    elif pump_trap and verdict == "STRONG_BUY":
                        verdict = "WATCH"
                        adj = min(adj, -6.0)
                    conf = _parse_confidence_pct(parsed.get("confidence"), default=70)
                    return DeliveryAgentReport(
                        agent_key=agent.agent_key,
                        name=agent.name,
                        specialty=agent.specialty,
                        bias="BULLISH" if verdict in {"STRONG_BUY", "ACCUMULATE"} else "NEUTRAL",
                        confidence=conf,
                        summary=str(parsed.get("summary") or "")[:360],
                        observations=[str(x)[:180] for x in (parsed.get("observations") or [])[:4]],
                        warnings=[str(x)[:180] for x in (parsed.get("warnings") or [])[:4]],
                        model_id=res.model_id,
                        latency_ms=res.latency_ms,
                        used_nim=True,
                        verdict=verdict,
                        adjustment=adj,
                        catalyst_summary=str(parsed.get("catalyst_summary") or "")[:240],
                        invalidation_rule=str(parsed.get("invalidation_rule") or "")[:240],
                    )
                except Exception as exc:
                    logger.warning("delivery_judge_nim_fallback", error=str(exc))

        # Deterministic Stage-2 Debate synthesis with Hard-Catalyst & Pump-Trap Vetoes
        bullish_votes = sum(1 for r in specialist_reports if r.bias == "BULLISH")
        bearish_votes = sum(1 for r in specialist_reports if r.bias == "BEARISH")
        avg_conf = int(round(sum(r.confidence for r in specialist_reports) / max(1, len(specialist_reports))))
        all_warns = [*contradictions, *(w for r in specialist_reports for w in r.warnings)]

        adj = 0.0
        if hard_neg:
            adj = -12.0
        elif pump_trap:
            adj = -7.0
        elif agreement_pct >= 80.0 and bullish_votes >= 5 and inputs.circuit_penalty == 0:
            adj = 5.0
        elif agreement_pct >= 65.0 and bullish_votes >= 4 and bearish_votes == 0:
            adj = 2.5
        elif bearish_votes >= 2 or len(contradictions) >= 2:
            adj = -6.0

        # Blinded deterministic judge: verdict derives from specialist votes
        # and agreement only — never from the ensemble ai_score.
        if hard_neg:
            verdict = "AVOID"
        elif pump_trap:
            verdict = "WATCH" if bullish_votes >= 3 else "AVOID"
        elif bullish_votes >= 5 and agreement_pct >= 80.0 and inputs.circuit_penalty == 0 and not contradictions:
            verdict = "STRONG_BUY"
        elif bullish_votes >= 4 and bearish_votes <= 1 and agreement_pct >= 60.0:
            verdict = "ACCUMULATE"
        elif bullish_votes >= 2:
            verdict = "WATCH"
        else:
            verdict = "AVOID"

        elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
        judge_bias = (
            "BULLISH"
            if verdict in {"STRONG_BUY", "ACCUMULATE"}
            else ("BEARISH" if verdict == "AVOID" else "NEUTRAL")
        )
        return DeliveryAgentReport(
            agent_key=agent.agent_key,
            name=agent.name,
            specialty=agent.specialty,
            bias=judge_bias,
            confidence=avg_conf,
            summary=(
                f"7-Agent Debate ({horizon.value}): {bullish_votes}/6 bullish ({agreement_pct:.0f}% weighted "
                f"agreement) → {verdict} (adj {adj:+.1f})."
            ),
            observations=[
                f"Weighted specialist agreement {agreement_pct:.0f}% across 6 domain agents.",
                f"News & Social status: {sentiment_bundle.source_status if sentiment_bundle else 'QUANT_BASELINE'}.",
            ],
            warnings=all_warns[:4],
            model_id="deterministic-judge-v2",
            latency_ms=elapsed_ms,
            used_nim=False,
            verdict=verdict,
            adjustment=adj,
            catalyst_summary=inputs.catalyst_summary or f"{score.symbol} {score.horizon.value} setup.",
            invalidation_rule=(
                f"Invalidate on daily close below hard SL ₹{risk_plan.stop_loss:.2f} or hard negative news."
            ),
        )

    @staticmethod
    def _deterministic_specialist(
        agent: DeliveryAgentDefinition,
        *,
        candidate: EquityCandidate,
        score: DeliverySignalScore,
        inputs: FactorInputs,
        risk_plan: DeliveryRiskPlan,
        horizon: DeliveryHorizon,
        fii_bias: str,
        event_risk_active: bool,
        sentiment_bundle: NewsAndSocialBundle | None,
    ) -> DeliveryAgentReport:
        if agent.agent_key == "delivery_trend_momentum":
            s = inputs.technical_score
            bias = "BULLISH" if s >= 62 else ("BEARISH" if s < 42 else "NEUTRAL")
            obs = [f"Technical/VCP score {s:.0f}/100 ({horizon.value} profile)."]
            if inputs.mtf and inputs.mtf.get("alignment_label"):
                obs.append(
                    f"MTF {inputs.mtf['alignment_label']}: Weekly bias {inputs.mtf.get('weekly_bias')} "
                    f"(W-RSI {inputs.mtf.get('weekly_rsi14', '-')})."
                )
            if inputs.bb_width_pct is not None and inputs.bb_width_pct <= 11.0:
                obs.append(f"Tight BB squeeze width {inputs.bb_width_pct:.1f}% signals pre-breakout coil.")
            warns = ["Extended intraday/RSI momentum — prefer pullback entry."] if s < 55 else []
            return DeliveryAgentReport(
                agent_key=agent.agent_key,
                name=agent.name,
                specialty=agent.specialty,
                bias=bias,
                confidence=int(round(s)),
                summary=f"Price structure & momentum rated {s:.0f}/100 ({bias}).",
                observations=obs,
                warnings=warns,
                model_id="deterministic-quant-v2",
                latency_ms=1,
                used_nim=False,
            )

        if agent.agent_key == "delivery_accumulation":
            s = inputs.volume_delivery_score
            bias = "BULLISH" if s >= 62 else ("BEARISH" if s < 42 else "NEUTRAL")
            obs = [f"Volume/Delivery% score {s:.0f}/100; FII/DII bias {fii_bias}."]
            if inputs.volume_surge_ratio and inputs.volume_surge_ratio >= 1.4:
                obs.append(f"Volume surge {inputs.volume_surge_ratio:.2f}x supports institutional accumulation.")
            warns = ["Institutional FII/DII flow currently bearish."] if fii_bias == "BEARISH" else []
            return DeliveryAgentReport(
                agent_key=agent.agent_key,
                name=agent.name,
                specialty=agent.specialty,
                bias=bias,
                confidence=int(round(s)),
                summary=f"Accumulation & delivery volume rated {s:.0f}/100 ({bias}).",
                observations=obs,
                warnings=warns,
                model_id="deterministic-quant-v2",
                latency_ms=1,
                used_nim=False,
            )

        if agent.agent_key == "delivery_fundamental_catalyst":
            f_score = inputs.fundamental_score
            sec_score = inputs.sector_regime_score
            avg = (f_score + sec_score) / 2.0
            bias = "BULLISH" if avg >= 60 else ("BEARISH" if avg < 42 else "NEUTRAL")
            fp = candidate.fundamentals
            obs = [
                f"ROE {fp.roe_pct:.1f}%, EPS growth {fp.eps_growth_yoy_pct:.1f}%, "
                f"D/E {fp.debt_to_equity:.2f}, Sector RS score {sec_score:.0f}/100."
            ]
            warns = (
                [f"High leverage (D/E {fp.debt_to_equity:.2f}) — reduce Positional allocation."]
                if fp.debt_to_equity > 1.5
                else []
            )
            return DeliveryAgentReport(
                agent_key=agent.agent_key,
                name=agent.name,
                specialty=agent.specialty,
                bias=bias,
                confidence=int(round(avg)),
                summary=f"Fundamentals ({f_score:.0f}) & Sector/Regime ({sec_score:.0f}) favor {bias}.",
                observations=obs,
                warnings=warns,
                model_id="deterministic-quant-v2",
                latency_ms=1,
                used_nim=False,
            )

        if agent.agent_key == "delivery_news_catalyst":
            if sentiment_bundle is None or sentiment_bundle.news_count == 0:
                return DeliveryAgentReport(
                    agent_key=agent.agent_key,
                    name=agent.name,
                    specialty=agent.specialty,
                    bias="NEUTRAL",
                    confidence=55,
                    summary="No fresh breaking corporate headlines detected; neutral news baseline.",
                    observations=["Checked Google News India & Economic Times RSS feeds."],
                    warnings=[],
                    model_id="deterministic-news-v1",
                    latency_ms=1,
                    used_nim=False,
                )
            ns = sentiment_bundle.news_score
            if ns is None:
                # No scored headlines: no sentiment input (not a bearish 0).
                return DeliveryAgentReport(
                    agent_key=agent.agent_key,
                    name=agent.name,
                    specialty=agent.specialty,
                    bias="NEUTRAL",
                    confidence=50,
                    summary="No scored headlines available; news sentiment excluded.",
                    observations=["News sentiment unavailable for this symbol."],
                    warnings=[],
                    model_id="deterministic-news-v1",
                    latency_ms=1,
                    used_nim=False,
                )
            if sentiment_bundle.hard_negative_catalyst:
                bias = "BEARISH"
            elif ns >= 62.0 or sentiment_bundle.hard_positive_catalyst:
                bias = "BULLISH"
            elif ns < 44.0:
                bias = "BEARISH"
            else:
                bias = "NEUTRAL"
            top_hl = sentiment_bundle.headlines[0]["title"] if sentiment_bundle.headlines else ""
            obs = [f"{sentiment_bundle.news_count} recent headlines scored {ns:.0f}/100."]
            if top_hl:
                obs.append(f"Top headline: {top_hl[:140]}")
            warns = [a for a in sentiment_bundle.catalyst_alerts if "BEARISH" in a]
            return DeliveryAgentReport(
                agent_key=agent.agent_key,
                name=agent.name,
                specialty=agent.specialty,
                bias=bias,
                confidence=int(round(ns)),
                summary=f"News Catalyst score {ns:.0f}/100 across {sentiment_bundle.news_count} headlines ({bias}).",
                observations=obs,
                warnings=warns,
                model_id="deterministic-news-v1",
                latency_ms=1,
                used_nim=False,
            )

        if agent.agent_key == "delivery_social_sentiment":
            if sentiment_bundle is None or sentiment_bundle.social_mentions == 0:
                return DeliveryAgentReport(
                    agent_key=agent.agent_key,
                    name=agent.name,
                    specialty=agent.specialty,
                    bias="NEUTRAL",
                    confidence=52,
                    summary="Quiet retail social chatter on Reddit India & StockTwits (low hype risk).",
                    observations=["Checked r/IndianStockMarket, DalalStreetTalks, IndiaInvestments & StockTwits."],
                    warnings=[],
                    model_id="deterministic-social-v1",
                    latency_ms=1,
                    used_nim=False,
                )
            ss = sentiment_bundle.social_score
            if ss is None:
                return DeliveryAgentReport(
                    agent_key=agent.agent_key,
                    name=agent.name,
                    specialty=agent.specialty,
                    bias="NEUTRAL",
                    confidence=50,
                    summary="No scored social posts available; social sentiment excluded.",
                    observations=["Social sentiment unavailable for this symbol."],
                    warnings=[],
                    model_id="deterministic-social-v1",
                    latency_ms=1,
                    used_nim=False,
                )
            if sentiment_bundle.pump_trap_risk:
                bias = "BEARISH"
                warns = ["PUMP_TRAP_RISK: Retail euphoria diverges from institutional delivery volume."]
            elif ss >= 62.0:
                bias = "BULLISH"
                warns = []
            elif ss < 44.0:
                bias = "BEARISH"
                warns = ["Negative retail/trader social sentiment on Reddit/StockTwits."]
            else:
                bias = "NEUTRAL"
                warns = []
            obs = [
                f"{sentiment_bundle.social_mentions} social mentions "
                f"(Reddit {sentiment_bundle.reddit_mentions}, StockTwits {sentiment_bundle.stocktwits_mentions}), "
                f"Buzz {sentiment_bundle.buzz_score:.0f}/100."
            ]
            return DeliveryAgentReport(
                agent_key=agent.agent_key,
                name=agent.name,
                specialty=agent.specialty,
                bias=bias,
                confidence=int(round(ss)),
                summary=f"Social Sentiment {ss:.0f}/100 · Buzz {sentiment_bundle.buzz_score:.0f}/100 ({bias}).",
                observations=obs,
                warnings=warns,
                model_id="deterministic-social-v1",
                latency_ms=1,
                used_nim=False,
            )

        # delivery_circuit_risk
        pen = inputs.circuit_penalty
        warns = []
        if pen > 0:
            warns.append(f"Circuit-proximity guard active (+{inputs.daily_change_pct:.1f}% today).")
        if event_risk_active:
            warns.append("High-impact macro event risk active today.")
        bias = "NEUTRAL" if pen > 0 or event_risk_active else "BULLISH"
        conf = max(35, min(92, int(round(85 - pen - (15 if event_risk_active else 0)))))
        return DeliveryAgentReport(
            agent_key=agent.agent_key,
            name=agent.name,
            specialty=agent.specialty,
            bias=bias,
            confidence=conf,
            summary=(
                f"ATR Risk Plan: Qty {risk_plan.suggested_qty}, SL ₹{risk_plan.stop_loss:.2f}, "
                f"T1 ₹{risk_plan.target_1:.2f} ({risk_plan.reward_risk_t1}R), "
                f"T2 ₹{risk_plan.target_2:.2f} ({risk_plan.reward_risk_t2}R)."
            ),
            observations=[
                f"Turnover floor ₹{candidate.min_avg_turnover_cr:.0f} Cr; Max risk ₹{risk_plan.max_risk_amount:.0f}."
            ],
            warnings=warns,
            model_id="deterministic-quant-v2",
            latency_ms=1,
            used_nim=False,
        )

    @staticmethod
    def _build_snapshot_payload(
        *,
        candidate: EquityCandidate,
        score: DeliverySignalScore,
        inputs: FactorInputs,
        risk_plan: DeliveryRiskPlan,
        horizon: DeliveryHorizon,
        nifty_regime: str,
        fii_bias: str,
        event_risk_active: bool,
        sentiment_bundle: NewsAndSocialBundle | None,
    ) -> dict[str, Any]:
        return {
            "symbol": candidate.symbol,
            "sector": candidate.sector,
            "horizon": horizon.value,
            "nifty_regime": nifty_regime,
            "fii_dii_bias": fii_bias,
            "event_risk_active": event_risk_active,
            "quant_score": score.ai_score,
            "factors": score.factors.to_dict(),
            "daily_change_pct": round(inputs.daily_change_pct, 2),
            "bb_width_pct": inputs.bb_width_pct,
            "volume_surge_ratio": inputs.volume_surge_ratio,
            "circuit_penalty": inputs.circuit_penalty,
            "mtf": inputs.mtf or {},
            "delivery_pct": inputs.delivery_pct,
            "delivery_source": inputs.delivery_source,
            "fundamentals": {
                "roe_pct": candidate.fundamentals.roe_pct,
                "debt_to_equity": candidate.fundamentals.debt_to_equity,
                "eps_growth_yoy_pct": candidate.fundamentals.eps_growth_yoy_pct,
                "pe_vs_sector_ratio": candidate.fundamentals.pe_vs_sector_ratio,
            },
            "news_and_social": {
                "source_status": sentiment_bundle.source_status if sentiment_bundle else "UNAVAILABLE",
                "news_score": sentiment_bundle.news_score if sentiment_bundle else None,
                "social_score": sentiment_bundle.social_score if sentiment_bundle else None,
                "buzz_score": sentiment_bundle.buzz_score if sentiment_bundle else 0.0,
                "hard_positive_catalyst": sentiment_bundle.hard_positive_catalyst if sentiment_bundle else False,
                "hard_negative_catalyst": sentiment_bundle.hard_negative_catalyst if sentiment_bundle else False,
                "pump_trap_risk": sentiment_bundle.pump_trap_risk if sentiment_bundle else False,
                "catalyst_alerts": sentiment_bundle.catalyst_alerts if sentiment_bundle else [],
                "top_headlines": [h["title"] for h in (sentiment_bundle.headlines[:4] if sentiment_bundle else [])],
                "top_social_posts": [
                    f"[{p.get('platform')}] {p.get('text', '')[:120]}"
                    for p in (sentiment_bundle.social_posts[:4] if sentiment_bundle else [])
                ],
            },
            "risk_plan": {
                "entry_price": risk_plan.entry_price,
                "stop_loss": risk_plan.stop_loss,
                "target_1": risk_plan.target_1,
                "target_2": risk_plan.target_2,
                "atr_14": risk_plan.atr_14,
                "suggested_qty": risk_plan.suggested_qty,
                "reward_risk_t1": risk_plan.reward_risk_t1,
                "reward_risk_t2": risk_plan.reward_risk_t2,
            },
            "evidence": list(inputs.supporting_evidence),
            "flags": list(inputs.risk_flags),
        }
