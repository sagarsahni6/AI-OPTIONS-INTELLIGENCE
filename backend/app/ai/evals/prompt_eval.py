"""Prompt versioning audit and golden-set invariant evaluations for AI agents."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from app.ai.agents.definitions import ALL_AGENTS, CORE_LOCKED_AGENT_KEYS

_SEMVER_RE = re.compile(r"^v\d+\.\d+\.\d+$")

REQUIRED_PROMPT_GUARDS: dict[str, tuple[str, ...]] = {
    "market_regime": ("NEVER INVENT", "AGENTOUTPUTENVELOPE", "INVALIDATING"),
    "technical": ("PYTHON-COMPUTED", "AGENTOUTPUTENVELOPE"),
    "options_chain": ("LIQUIDITY", "AGENTOUTPUTENVELOPE"),
    "greeks_volatility": ("NEGATIVE VRP", "INSUFFICIENT_HISTORY", "AGENTOUTPUTENVELOPE"),
    "microstructure_trap": ("TRAP", "VETOED_STRATEGY_CODES", "AGENTOUTPUTENVELOPE"),
    "portfolio_exposure": ("PORTFOLIO_CONTEXT", "CORRELATED", "AGENTOUTPUTENVELOPE"),
    "strategy": ("DEFINED-RISK", "NAKED SHORT", "VETO_REASONS", "AGENTOUTPUTENVELOPE"),
    "scalping": ("EXPIRY_GAMMA_BLAST", "INVALIDATION", "AGENTOUTPUTENVELOPE"),
    "risk": ("ZERO AUTHORITY TO BYPASS", "DETERMINISTIC LIMITS", "AGENTOUTPUTENVELOPE"),
    "independent_validation": (
        "APPROVE_FOR_RISK_CHECK",
        "REJECT",
        "INSUFFICIENT_DATA",
        "NEGATIVE EV",
        "AGENTOUTPUTENVELOPE",
        "BLINDED",
        "STRONGEST CASE AGAINST",
        "NO PRIMARY AGENT SUMMARIES",
        "CANNOT OVERRIDE DETERMINISTIC RISK VETOES",
    ),
    "performance": ("EXPECTANCY", "VETOED_STRATEGY_CODES", "AGENTOUTPUTENVELOPE"),
    "position_guardian": ("HOLD", "TIGHTEN_TRAIL", "PARTIAL_SCALE_OUT", "EXIT_INVALIDATED", "AGENTOUTPUTENVELOPE"),
}


def get_prompt_version_manifest() -> list[dict[str, str]]:
    """Return canonical version + SHA-256 checksum for every defined agent prompt."""
    return [
        {
            "agent_key": agent.agent_key,
            "prompt_version": agent.prompt_version,
            "model_profile": agent.model_profile.value,
            "sha256": hashlib.sha256(agent.system_prompt.encode("utf-8")).hexdigest(),
        }
        for agent in ALL_AGENTS
    ]


def evaluate_agent_prompts_golden_set() -> dict[str, Any]:
    """Verify prompt versioning, safety invariants, and golden normalization behaviors for CI."""
    errors: list[str] = []
    manifest = get_prompt_version_manifest()
    seen_keys: set[str] = set()

    for agent in ALL_AGENTS:
        if agent.agent_key in seen_keys:
            errors.append(f"Duplicate agent_key: {agent.agent_key}")
        seen_keys.add(agent.agent_key)
        if not _SEMVER_RE.match(agent.prompt_version):
            errors.append(f"{agent.agent_key}: invalid prompt_version '{agent.prompt_version}'")
        prompt_up = agent.system_prompt.upper()
        for req_phrase in REQUIRED_PROMPT_GUARDS.get(agent.agent_key, ()):
            if req_phrase not in prompt_up:
                errors.append(f"{agent.agent_key}: missing mandatory prompt guard '{req_phrase}'")
        for anchor in ("60 = DIRECTIONAL LEAN", "75 = PRIMARY INPUTS ALIGN", "90 = ALL PRIMARY INPUTS ALIGN"):
            if anchor not in prompt_up:
                errors.append(f"{agent.agent_key}: missing confidence anchor '{anchor}'")

    for core_k in CORE_LOCKED_AGENT_KEYS:
        if core_k not in seen_keys:
            errors.append(f"Missing core safety agent '{core_k}'")

    # Golden behavioral normalization checks on independent_validation & risk agents
    from app.ai.orchestration.pipeline import _normalize_agent_payload
    from app.ai.schemas.analysis import AgentOutputEnvelope

    malformed = AgentOutputEnvelope.model_validate(
        _normalize_agent_payload(
            {"summary": "broken output", "bias": "ALL_IN", "confidence": 40, "validation_verdict": "PROCEED"},
            "independent_validation",
        )
    )
    # Missing/garbage confidence and empty payloads must degrade (raise), never
    # normalize into a fabricated conf-50 vote.
    for bad_payload, label in (
        ({"summary": "no confidence here", "bias": "BULLISH"}, "missing confidence"),
        ({"summary": "garbage confidence", "bias": "BULLISH", "confidence": "banana"}, "garbage confidence"),
        ({}, "empty payload"),
    ):
        try:
            _normalize_agent_payload(bad_payload, "technical")
            errors.append(f"Golden check failed: {label} must degrade, not normalize")
        except ValueError:
            pass
    # Case/punctuation-variant vetoes canonicalise so they still block.
    case_veto = _normalize_agent_payload(
        {
            "summary": "Risk veto with lowercase code",
            "bias": "NEUTRAL",
            "confidence": 80,
            "vetoed_strategy_codes": ["bull_call_spread."],
        },
        "risk",
    )
    if case_veto["vetoed_strategy_codes"] != ["BULL_CALL_SPREAD"]:
        errors.append("Golden check failed: lowercase/punctuated veto code was not canonicalised")
    if malformed.validation_verdict.value != "INSUFFICIENT_DATA":  # type: ignore[union-attr]
        errors.append(
            "Golden check failed: unknown independent_validation verdict must fail-closed to INSUFFICIENT_DATA"
        )
    if malformed.bias.value != "NEUTRAL":
        errors.append("Golden check failed: invalid bias must normalize fail-closed to NEUTRAL")

    reject_case = AgentOutputEnvelope.model_validate(
        _normalize_agent_payload(
            {
                "summary": "Trap and negative EV across candidates",
                "bias": "NEUTRAL",
                "confidence": 82,
                "validation_verdict": "REJECT",
                "vetoed_strategy_codes": ["LONG_CALL_MOMENTUM"],
            },
            "independent_validation",
        )
    )
    if reject_case.validation_verdict.value != "REJECT" or "LONG_CALL_MOMENTUM" not in (  # type: ignore[union-attr]
        reject_case.vetoed_strategy_codes or []
    ):
        errors.append("Golden check failed: REJECT verdict / vetoed_strategy_codes lost during coercion")

    # --- A1 golden scenarios (network-free; no NIM calls) -------------------
    from app.ai.grounding import ground_agent_output
    from app.ai.orchestration.pipeline import MultiAgentOrchestrator
    from app.ai.schemas.analysis import AIBias

    snapshot = {
        "instrument": "NIFTY",
        "timeframe": "5m",
        "regime": {"regime": "BULLISH_TREND", "bias": "BULLISH"},
        "indicators": {"latest_close": "25000", "vwap": "24980"},
        "option_chain": {"spot_price": "25000", "atm_strike": "25000", "pcr_oi": "1.10"},
        "volatility": {"atm_iv_pct": "13.5", "vrp_signal": "NEUTRAL_VRP_BALANCED"},
        "mtf_confluence": {"alignment_score": 40, "bias": "BULLISH"},
        "market_intel": {},
        "account_context": {"capital_inr": "100000"},
        "portfolio_context": {},
        "learning_context": {},
        "scored_strategy_candidates": [
            {
                "strategy_code": "BULL_CALL_SPREAD",
                "direction": "BULLISH",
                "status": "CANDIDATE",
                "quality_score": "82.00",
                "expected_value_inr": "450.00",
                "capital_feasible": True,
                "veto_reasons": [],
                "confidence": 99,
                "recommended_strategy_code": "BULL_CALL_SPREAD",
            }
        ],
    }

    # 1. Blinded validator receives no summaries / recommendations / confidences.
    val_slice = MultiAgentOrchestrator._slice_snapshot_for_agent(
        "independent_validation",
        snapshot,
        primary_agent_summaries={"strategy": {"summary": "secret", "confidence": 91}},
    )

    def _all_keys(node: Any) -> set[str]:
        keys: set[str] = set()
        if isinstance(node, dict):
            for key, value in node.items():
                keys.add(str(key))
                keys |= _all_keys(value)
        elif isinstance(node, list):
            for item in node:
                keys |= _all_keys(item)
        return keys

    val_keys = _all_keys(val_slice)
    for forbidden in ("primary_agent_summaries", "recommended_strategy_code", "confidence"):
        if forbidden in val_keys:
            errors.append(f"Golden check failed: blinded validator slice leaks '{forbidden}'")
    if not val_slice.get("validator_blinded"):
        errors.append("Golden check failed: validator slice missing validator_blinded marker")

    # 2. Numeric grounding catches fabricated numbers and strips them.
    grounded = ground_agent_output(
        AgentOutputEnvelope(
            agent_key="technical",
            summary="Spot 25000 with fabricated target 99999 and PCR 1.10.",
            bias=AIBias.BULLISH,
            confidence=90,
            observations=["VWAP 24980 holds"],
        ),
        {"spot_price": "25000", "pcr_oi": "1.10", "vwap": "24980"},
    )
    if "99999" in grounded.summary or not grounded.ungrounded_numbers:
        errors.append("Golden check failed: grounding did not strip fabricated number 99999")
    if grounded.confidence > 50:
        errors.append("Golden check failed: grounding did not cap confidence on ungrounded claims")

    # 3. A risk veto survives a validator pick of the same code.
    risk_env = AgentOutputEnvelope(
        agent_key="risk",
        summary="Risk veto on thin liquidity.",
        bias=AIBias.NEUTRAL,
        confidence=80,
        vetoed_strategy_codes=["BULL_CALL_SPREAD"],
    )
    val_env = AgentOutputEnvelope(
        agent_key="independent_validation",
        summary="Validator prefers the spread.",
        bias=AIBias.BULLISH,
        confidence=85,
        recommended_strategy_code="BULL_CALL_SPREAD",
    )
    vetoed, preferred, risk_vetoed = MultiAgentOrchestrator._resolve_agent_vetoes(
        {"risk": risk_env}, val_env
    )
    if "BULL_CALL_SPREAD" not in vetoed or "BULL_CALL_SPREAD" not in risk_vetoed:
        errors.append("Golden check failed: risk veto lost in veto resolution")
    if preferred == "BULL_CALL_SPREAD":
        errors.append("Golden check failed: validator pick cleared a risk veto")

    # 4. Consolidated panel bloc weight cap respected.
    bloc_keys = set(MultiAgentOrchestrator._FAST_DOMAIN_PANEL_KEYS)
    outputs = {
        key: AgentOutputEnvelope(
            agent_key=key, summary=f"{key} bullish.", bias=AIBias.BULLISH, confidence=80
        )
        for key in bloc_keys
    }
    outputs["strategy"] = AgentOutputEnvelope(
        agent_key="strategy", summary="Strategy neutral.", bias=AIBias.NEUTRAL, confidence=60
    )
    outputs["risk"] = AgentOutputEnvelope(
        agent_key="risk", summary="Risk neutral.", bias=AIBias.NEUTRAL, confidence=60
    )
    _bias, consensus = MultiAgentOrchestrator._compute_agent_consensus(
        outputs,
        snapshot,
        panel_bloc_keys=bloc_keys,
        panel_bloc_effective_votes=1.5,
    )
    if consensus.get("effective_independent_votes") != 3.5:
        errors.append(
            f"Golden check failed: effective_independent_votes={consensus.get('effective_independent_votes')} != 3.5"
        )
    if float(consensus.get("panel_bloc_weight_scale") or 1.0) >= 1.0:
        errors.append("Golden check failed: panel bloc weights were not scaled down")

    return {
        "passed": len(errors) == 0,
        "agent_count": len(manifest),
        "errors": errors,
        "manifest": manifest,
    }
