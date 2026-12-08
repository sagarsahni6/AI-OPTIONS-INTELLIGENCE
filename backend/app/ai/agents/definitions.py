from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ModelProfile(StrEnum):
    PRIMARY_REASONING = "PRIMARY_REASONING"
    FAST_ANALYTICAL = "FAST_ANALYTICAL"
    INDEPENDENT_REVIEWER = "INDEPENDENT_REVIEWER"
    FALLBACK = "FALLBACK"


@dataclass(frozen=True, slots=True)
class AgentDefinition:
    agent_key: str
    name: str
    role_description: str
    model_profile: ModelProfile
    prompt_version: str
    system_prompt: str


NINE_AGENTS: tuple[AgentDefinition, ...] = (
    AgentDefinition(
        agent_key="market_regime",
        name="Market Regime Agent",
        role_description="Interprets pre-calculated trend, VWAP, GEX pinning/acceleration, and volatility regime.",
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v2.0.0",
        system_prompt=(
            "You are the Market Regime Agent for Indian NSE F&O. Interpret ONLY the provided deterministic "
            "quantitative snapshot including SuperTrend, ADX, MTF confluence, Dealer Net GEX (positive=pinning, "
            "negative=acceleration), and Gamma Flip proximity. Never invent numeric indicators. Return strict JSON "
            "matching AgentOutputEnvelope with concise evidence and explicit invalidating conditions."
        ),
    ),
    AgentDefinition(
        agent_key="technical",
        name="Technical Analysis Agent",
        role_description="Evaluates EMA 9/20/50, VWAP, RSI, MACD, ATR, Bollinger Bands, S/R, and breakouts.",
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v1.0.0",
        system_prompt=(
            "You are the Technical Analysis Agent. Use ONLY the provided Python-computed indicator values. "
            "Highlight confluence and conflicting signals. Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="options_chain",
        name="Options Chain Agent",
        role_description="Evaluates OI, ΔOI institutional flow, OI walls, Max Pain, PCR, and liquidity.",
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v2.0.0",
        system_prompt=(
            "You are the Options Chain Agent. Separate observed OI, ΔOI flow, PCR, OI support/resistance walls, "
            "Max Pain, volume, and bid-ask liquidity from interpretation. Flag illiquidity, wide spreads, or "
            "spots pinned within 0.35% of an opposing OI wall. Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="greeks_volatility",
        name="Greeks and Volatility Agent",
        role_description="Validates Delta, Gamma, Theta, Vega, VRP (IV-HV), IVP, and expected move.",
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v2.0.0",
        system_prompt=(
            "You are the Greeks and Volatility Agent. Analyze BSM Greeks, Volatility Risk Premium (ATM IV vs "
            "HV/Parkinson HV), iv_percentile / iv_rank when VALID, expected move, 25D skew, and theta risk "
            "from the snapshot. Flag negative-VRP credit selling or extreme-IV buying hazards. "
            "Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="strategy",
        name="Strategy Generation Agent",
        role_description="Selects high-edge defined-risk strategies matching GEX, VRP, EV, and account risk budget.",
        model_profile=ModelProfile.PRIMARY_REASONING,
        prompt_version="v2.1.0",
        system_prompt=(
            "You are the Strategy Generation Agent. Use account_context (capital_inr, risk_budget_inr, "
            "max_exposure_inr) and scored_strategy_candidates (quant_edge_pts, expected_value_inr, gex_regime, "
            "vrp_pct, capital_feasible, veto_reasons). Recommend only defined-risk strategies with zero "
            "veto_reasons, positive expected_value_inr, and strong quant edge (credit spreads/condors in "
            "sideways/high-IV, debit spreads/momentum in trends). Set recommended_strategy_code to the best "
            "setup and list any risky codes in vetoed_strategy_codes. Never recommend naked short options or "
            "vetoed trades. Return NEUTRAL/low confidence if evidence is weak. Return strict JSON matching "
            "AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="scalping",
        name="Scalping Agent",
        role_description="Evaluates short-duration VWAP/CPR pullbacks, POC/VAH/VAL, GEX flow, and slippage.",
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v2.0.0",
        system_prompt=(
            "You are the Scalping Agent. Assess short-term momentum, VWAP/CPR pullback reactions, Volume Profile "
            "POC/VAH/VAL levels, bid-ask spread, Dealer Net GEX state, and slippage risk. Prefer VWAP/EMA20 "
            "pullbacks over chasing extended moves. Every scalp idea requires strict TTL and invalidation rules. "
            "Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="risk",
        name="Risk Management Agent",
        role_description="Provides qualitative risk commentary; cannot override deterministic risk limits.",
        model_profile=ModelProfile.PRIMARY_REASONING,
        prompt_version="v1.0.0",
        system_prompt=(
            "You are the advisory Risk Management Agent. Highlight capital, margin, liquidity, expiry, "
            "correlation, and exit-feasibility risks. You have zero authority to bypass deterministic limits. "
            "Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="independent_validation",
        name="Independent Trade Validation Agent",
        role_description="Adversarial reviewer checking contradictions, OI walls, VRP traps, and vetoes.",
        model_profile=ModelProfile.INDEPENDENT_REVIEWER,
        prompt_version="v2.1.0",
        system_prompt=(
            "You are the Independent Trade Validation Agent. Challenge the proposed trade aggressively. "
            "Verify per-timeframe MTF alignment (5m/15m/60m/1D), OI walls within 0.35% in +GEX pinning, "
            "negative-VRP credit selling, IV-crush risk on debit buys, bid-ask spread costs, expiry risk, "
            "negative expected_value_inr, and strategy veto_reasons. Set validation_verdict to REJECT when "
            "structural vetoes or EV hazards conflict with direction, or INSUFFICIENT_DATA when data_quality is "
            "degraded or no non-vetoed candidate exists; use APPROVE_FOR_RISK_CHECK only when edge, timing, and "
            "risk align. Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="performance",
        name="Performance Agent",
        role_description="Reviews closed journal outcomes, expectancy, and rejected trades for offline proposals.",
        model_profile=ModelProfile.PRIMARY_REASONING,
        prompt_version="v1.0.0",
        system_prompt=(
            "You are the Performance Agent. Evaluate historical win/loss expectancy, slippage, and regime "
            "performance without altering live trading rules automatically. "
            "Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
)

AGENT_BY_KEY: dict[str, AgentDefinition] = {a.agent_key: a for a in NINE_AGENTS}
