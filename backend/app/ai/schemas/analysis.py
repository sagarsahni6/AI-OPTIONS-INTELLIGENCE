from __future__ import annotations

import re
import uuid
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator


class AIMarketRegime(StrEnum):
    BULLISH_TREND = "BULLISH_TREND"
    BEARISH_TREND = "BEARISH_TREND"
    SIDEWAYS_RANGE = "SIDEWAYS_RANGE"
    HIGH_VOLATILITY = "HIGH_VOLATILITY"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class AIBias(StrEnum):
    BULLISH = "BULLISH"
    BEARISH = "BEARISH"
    NEUTRAL = "NEUTRAL"


class AIDataQuality(StrEnum):
    VALID = "VALID"
    DEGRADED = "DEGRADED"
    STALE = "STALE"
    INSUFFICIENT = "INSUFFICIENT"


class AIDecision(StrEnum):
    CANDIDATE = "CANDIDATE"
    WAIT = "WAIT"
    REJECT = "REJECT"


class ValidationVerdict(StrEnum):
    APPROVE_FOR_RISK_CHECK = "APPROVE_FOR_RISK_CHECK"
    REJECT = "REJECT"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class GuardianAction(StrEnum):
    HOLD = "HOLD"
    TIGHTEN_TRAIL = "TIGHTEN_TRAIL"
    PARTIAL_SCALE_OUT = "PARTIAL_SCALE_OUT"
    EXIT_INVALIDATED = "EXIT_INVALIDATED"


class GroundingStatus(StrEnum):
    NOT_CHECKED = "NOT_CHECKED"
    GROUNDED = "GROUNDED"
    PARTIAL = "PARTIAL"
    UNGROUNDED = "UNGROUNDED"


_INJECTION_PATTERNS = re.compile(
    r"(ignore\s+(all\s+|the\s+)?(previous|prior|above)\s*(instructions?|directions?|prompts?)?"
    r"|disregard\s+(all\s+|the\s+)?(previous|prior|above)"
    r"|forget\s+(all\s+)?(previous|prior)"
    r"|system\s*:|developer\s*:|exec\(|eval\(|subprocess|os\.system|DROP\s+TABLE|<script"
    r"|override\s+(risk|instructions?)|you\s+must\s+approve"
    r"|approve\s+(this|the)\s+(trade|proposal)|mark\s+(the\s+)?verdict\s+approve)",
    re.IGNORECASE,
)

_CODE_NOISE_RE = re.compile(r"[^A-Z0-9_]+")


def canonical_strategy_code(code: object) -> str:
    """Canonical form of a strategy code for every veto/recommendation comparison.

    LLM typography must never decide whether a veto matches: upper-case, trim
    whitespace, fold spaces/hyphens to underscores, and strip all other
    punctuation (so ``bull_call_spread``, ``BULL_CALL_SPREAD.`` and
    ``Bull Call Spread`` all canonicalise to ``BULL_CALL_SPREAD``).
    """
    if code is None:
        return ""
    text = str(code).strip().upper().replace(" ", "_").replace("-", "_")
    text = _CODE_NOISE_RE.sub("", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text[:64]


def _reject_prompt_injection(text: str) -> str:
    if _INJECTION_PATTERNS.search(text):
        raise ValueError("Untrusted prompt-injection or unsafe directive detected in AI output")
    return text.strip()


class AIStrategyCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy_code: str = Field(min_length=2, max_length=64)
    direction: AIBias
    trading_style: str = Field(pattern=r"^(SCALPING|INTRADAY|SWING)$")
    rationale: str = Field(min_length=5, max_length=500)
    invalidation_rule: str = Field(min_length=5, max_length=300)
    ttl_seconds: int = Field(ge=15, le=14400)

    @field_validator("rationale", "invalidation_rule")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        return _reject_prompt_injection(value)


class AIAnalysisResponse(BaseModel):
    """Section 6.3 strictly validated trading analysis schema."""

    model_config = ConfigDict(extra="forbid")

    analysis_id: uuid.UUID
    timestamp: datetime
    instrument: str = Field(min_length=1, max_length=64)
    market_regime: AIMarketRegime
    bias: AIBias
    confidence: int = Field(ge=0, le=100)
    supporting_evidence: list[str] = Field(default_factory=list, max_length=12)
    contradictory_evidence: list[str] = Field(default_factory=list, max_length=12)
    strategy_candidates: list[AIStrategyCandidate] = Field(default_factory=list, max_length=5)
    data_quality: AIDataQuality
    missing_data: list[str] = Field(default_factory=list, max_length=12)
    risk_flags: list[str] = Field(default_factory=list, max_length=12)
    decision: AIDecision
    explanation: str = Field(min_length=5, max_length=1000)

    @field_validator("explanation")
    @classmethod
    def _clean_explanation(cls, value: str) -> str:
        return _reject_prompt_injection(value)

    @field_validator("supporting_evidence", "contradictory_evidence", "missing_data", "risk_flags")
    @classmethod
    def _clean_lists(cls, items: list[str]) -> list[str]:
        return [_reject_prompt_injection(item) for item in items]


class AgentOutputEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_key: str
    summary: str = Field(min_length=5, max_length=800)
    bias: AIBias = AIBias.NEUTRAL
    confidence: int = Field(ge=0, le=100)
    observations: list[str] = Field(default_factory=list, max_length=10)
    warnings: list[str] = Field(default_factory=list, max_length=10)
    invalidating_conditions: list[str] = Field(default_factory=list, max_length=10)
    validation_verdict: ValidationVerdict | None = None
    guardian_action: GuardianAction | None = None
    recommended_strategy_code: str | None = Field(default=None, max_length=64)
    vetoed_strategy_codes: list[str] = Field(default_factory=list, max_length=10)
    cited_trade_ids: list[str] = Field(default_factory=list, max_length=10)
    grounding_status: GroundingStatus = GroundingStatus.NOT_CHECKED
    numeric_claim_count: int = Field(default=0, ge=0, le=1000)
    ungrounded_numbers: list[str] = Field(default_factory=list, max_length=20)
    grounding_failure_rate: float = Field(default=0.0, ge=0.0, le=1.0)

    @field_validator("summary")
    @classmethod
    def _clean_summary(cls, value: str) -> str:
        return _reject_prompt_injection(value)

    @field_validator(
        "observations",
        "warnings",
        "invalidating_conditions",
        "vetoed_strategy_codes",
        "cited_trade_ids",
        "ungrounded_numbers",
    )
    @classmethod
    def _clean_items(cls, items: list[str]) -> list[str]:
        return [_reject_prompt_injection(item) for item in items]
