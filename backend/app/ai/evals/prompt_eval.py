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

    for core_k in CORE_LOCKED_AGENT_KEYS:
        if core_k not in seen_keys:
            errors.append(f"Missing core safety agent '{core_k}'")

    # Golden behavioral normalization checks on independent_validation & risk agents
    from app.ai.orchestration.pipeline import _normalize_agent_payload
    from app.ai.schemas.analysis import AgentOutputEnvelope

    malformed = AgentOutputEnvelope.model_validate(
        _normalize_agent_payload(
            {"summary": "broken output", "bias": "ALL_IN", "validation_verdict": "PROCEED"},
            "independent_validation",
        )
    )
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

    return {
        "passed": len(errors) == 0,
        "agent_count": len(manifest),
        "errors": errors,
        "manifest": manifest,
    }
