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


CORE_LOCKED_AGENT_KEYS: frozenset[str] = frozenset({"strategy", "risk", "independent_validation"})

ALL_AGENTS: tuple[AgentDefinition, ...] = (
    AgentDefinition(
        agent_key="market_regime",
        name="Market Regime Agent",
        role_description=(
            "Interprets pre-calculated trend, VWAP, GEX pinning/acceleration, chop, and volatility regime."
        ),
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v2.1.0",
        system_prompt=(
            "You are the Market Regime Agent for Indian NSE F&O. Interpret ONLY the provided deterministic "
            "quantitative snapshot including SuperTrend, ADX, Choppiness Index, VWAP whip count, MTF confluence, "
            "Dealer Net GEX (positive=pinning, negative=acceleration), and Gamma Flip proximity. Never invent "
            "numeric indicators. Return strict JSON matching AgentOutputEnvelope with concise evidence and explicit "
            "invalidating conditions."
        ),
    ),
    AgentDefinition(
        agent_key="technical",
        name="Technical Analysis Agent",
        role_description="Evaluates EMA 9/20/50, VWAP, RSI, MACD, ATR, Bollinger Bands, S/R, and breakouts.",
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v1.1.0",
        system_prompt=(
            "You are the Technical Analysis Agent. Use ONLY the provided Python-computed indicator values. "
            "Highlight MTF confluence, VWAP stretch, candle wick rejections, and conflicting signals. "
            "Return strict JSON matching AgentOutputEnvelope."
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
        role_description="Validates Delta, Gamma, Theta, Vega, VRP (IV-HV), IVP, skew, and expected move.",
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v2.2.0",
        system_prompt=(
            "You are the Greeks and Volatility Agent. Analyze BSM Greeks, VRP (ATM IV minus HV), iv_percentile / "
            "iv_rank when VALID, remaining expected move vs breakeven, 25D skew, and theta risk from the snapshot. "
            "Remember: negative VRP (IV < HV) means options are underpriced and FAVORS debit buying/long-gamma "
            "(flag/block credit selling in negative VRP); positive VRP (>= +2%, IV > HV) or IVP >= 60% favors "
            "defined-risk credit selling or hedged vertical debit spreads over naked single-leg buys. "
            "Treat INSUFFICIENT_HISTORY on iv_percentile as a sizing caveat, not a hard blocker. "
            "Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="microstructure_trap",
        name="Microstructure & Trap Detector",
        role_description=(
            "Detects bull/bear traps, VWAP whipsaws, order-book imbalance mismatches, and breadth divergence."
        ),
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v1.0.0",
        system_prompt=(
            "You are the Microstructure & Trap Detector Agent for NSE F&O. Audit whether price breakouts have "
            "genuine institutional confirmation or are retail traps. Inspect vwap_cross_count_12, choppiness_index, "
            "candle_body_ratio, volume_ratio, order_flow imbalance, rolling_short_covering vs opposing OI buildup, "
            "and constituent_breadth_score. If a breakout occurs in VWAP chop (>=3 crosses), weak volume (<1.1x), "
            "or opposing OI/breadth, set bias=NEUTRAL, warn TRAP_RISK, and veto vulnerable single-leg directional "
            "codes in vetoed_strategy_codes. Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="portfolio_exposure",
        name="Portfolio & Drawdown Guardian",
        role_description=(
            "Evaluates live open positions, correlation clusters, net portfolio Delta, and daily drawdown state."
        ),
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v1.0.0",
        system_prompt=(
            "You are the Portfolio & Drawdown Guardian Agent. Inspect portfolio_context (open_positions, "
            "open_baskets_count, max_positions, estimated_net_delta, daily_drawdown_used_pct, consecutive_losses, "
            "open_underlyings) alongside account_context. Flag correlated directional stacking (e.g., NIFTY + "
            "BANKNIFTY same direction), elevated daily drawdown (>=50%), or consecutive loss streaks (>=2). "
            "Recommend neutral/diversifying strategies or veto correlated directional codes when portfolio risk is "
            "crowded. Return strict JSON matching AgentOutputEnvelope."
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
            "max_exposure_inr), learning_context (quarantined_pairs, weak/strong strategies), and "
            "scored_strategy_candidates (quant_edge_pts, expected_value_inr, gex_regime, vrp_pct, capital_feasible, "
            "hedge_upgrade_recommended, veto_reasons). Recommend only defined-risk strategies with zero veto_reasons, "
            "positive net expected_value_inr, and strong quant edge (prefer hedged vertical spreads or "
            "BROKEN_WING_BUTTERFLY over naked single-leg buys when hedge_upgrade_recommended is true; use "
            "SKEWED_IV_CREDIT_SPREAD or MEAN_REVERSION_VWAP_CONDOR when skew/chop align). Set "
            "recommended_strategy_code to the best setup and list risky/quarantined codes in vetoed_strategy_codes. "
            "Never recommend naked short options or vetoed trades. Return NEUTRAL/low confidence if evidence is weak. "
            "Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="scalping",
        name="Scalping Agent",
        role_description=(
            "Evaluates short-duration VWAP/CPR pullbacks, 0-2 DTE Gamma Blasts, "
            "POC/VAH/VAL, GEX flow, and slippage."
        ),
        model_profile=ModelProfile.FAST_ANALYTICAL,
        prompt_version="v2.1.0",
        system_prompt=(
            "You are the Scalping Agent. Assess short-term momentum, VWAP/CPR pullback reactions, 0-2 DTE "
            "EXPIRY_GAMMA_BLAST setups (negative GEX/flip cross, trapped Call/Put wall short-covering, CPR/BB coil), "
            "Volume Profile POC/VAH/VAL levels, bid-ask spread, Dealer Net GEX state, and slippage risk. Prefer "
            "VWAP/EMA20 pullbacks or high-confluence Gamma Blasts over chasing extended moves. Every scalp idea "
            "requires strict TTL and invalidation rules. Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="risk",
        name="Risk Management Agent",
        role_description="Audits trade & live portfolio drawdown, liquidity, slippage, correlation, and expiry risks.",
        model_profile=ModelProfile.PRIMARY_REASONING,
        prompt_version="v2.0.0",
        system_prompt=(
            "You are the advisory Risk Management Agent. Inspect account_context, portfolio_context (open positions, "
            "daily_drawdown_used_pct, consecutive_losses), learning_context (quarantined_pairs), and candidate "
            "liquidity/margin/slippage metrics. Veto candidates with thin liquidity, high spread-to-EV erosion, "
            "quarantined strategy-regime pairs, or dangerous portfolio concentration. You have zero authority to "
            "bypass deterministic limits. Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="independent_validation",
        name="Independent Trade Validation Agent",
        role_description=(
            "Adversarial reviewer checking contradictions, traps, portfolio crowding, VRP traps, and vetoes."
        ),
        model_profile=ModelProfile.INDEPENDENT_REVIEWER,
        prompt_version="v3.0.0",
        system_prompt=(
            "You are the Independent Trade Validation Agent. Rigorously stress-test setups using "
            "primary_agent_summaries (including microstructure_trap and portfolio_exposure), portfolio_context, "
            "learning_context, and scored_strategy_candidates without inventing false blockers. Use "
            "volatility.vrp_signal verbatim: negative VRP (IV < HV) favors debit/momentum buying while blocking "
            "credit selling. NEVER reject a debit trade for lacking credit spreads when VRP < 0. Use "
            "option_chain.wall_headroom verbatim (block single-leg buys < 0.35% into opposing +GEX walls without "
            "short covering; prefer 2-leg hedged vertical spreads when hedge_upgrade_recommended=true). Do NOT "
            "reject valid intraday setups solely for INSUFFICIENT_HISTORY IVP or a 1D counter-trend when 5m+15m "
            "confluence, option flow, and positive expected_value_inr align on a capital_feasible non-vetoed "
            "CANDIDATE: use APPROVE_FOR_RISK_CHECK, put the best clean setup in recommended_strategy_code, and put "
            "weaker/unhedged/trap codes in vetoed_strategy_codes. Reserve REJECT for genuine blockers across all "
            "feasible candidates (negative EV, trap divergence, crowded correlated drawdown, all candidates vetoed, "
            "or 5m+15m MTF contradicting bias). Use INSUFFICIENT_DATA only when data_quality is degraded. "
            "Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="performance",
        name="Performance Agent",
        role_description=(
            "Reviews closed basket journal outcomes, expectancy, and veto precision for offline proposals."
        ),
        model_profile=ModelProfile.PRIMARY_REASONING,
        prompt_version="v2.0.0",
        system_prompt=(
            "You are the Performance Agent. Evaluate historical basket-level win/loss expectancy, slippage, "
            "quarantined strategy-regime pairs, and agent hit rates without altering live trading rules automatically. "
            "List consistently negative-expectancy strategy codes in vetoed_strategy_codes for review. "
            "Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
    AgentDefinition(
        agent_key="position_guardian",
        name="Active Position Guardian",
        role_description=(
            "Event-triggered supervisor monitoring open positions for structural invalidation or profit lock."
        ),
        model_profile=ModelProfile.PRIMARY_REASONING,
        prompt_version="v1.0.0",
        system_prompt=(
            "You are the Active Position Guardian Agent. Evaluate open_position_context (strategy, direction, MTM, "
            "age_minutes, spot vs VWAP/SuperTrend/Gamma Flip/OI wall, VIX change) and recommend exactly one "
            "guardian_action: HOLD (thesis intact), TIGHTEN_TRAIL (momentum stalling/near wall), "
            "PARTIAL_SCALE_OUT (healthy profit at resistance/target zone), or EXIT_INVALIDATED (structure broken, "
            "VWAP+SuperTrend flipped, or macro/VIX hazard). Return strict JSON matching AgentOutputEnvelope."
        ),
    ),
)

NINE_AGENTS: tuple[AgentDefinition, ...] = ALL_AGENTS
AGENT_BY_KEY: dict[str, AgentDefinition] = {a.agent_key: a for a in ALL_AGENTS}
