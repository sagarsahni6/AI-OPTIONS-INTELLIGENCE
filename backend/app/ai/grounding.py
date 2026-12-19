"""Numeric grounding for LLM agent prose.

Agents may only cite numbers that are present in the deterministic input slice
they were given. Ungrounded numeric tokens are stripped from prose and recorded
on the envelope so the learning scoreboard can accumulate a per-agent grounding
failure rate. This is a post-processing integrity check only: it never sizes a
trade and never places an order.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from app.ai.schemas.analysis import AgentOutputEnvelope, GroundingStatus

# Dates/times are identifiers, not numeric claims; remove them before extraction
# so an expiry date cited verbatim is not mistaken for three fabricated numbers.
_DATE_TIME_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?\b"
)
_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?:₹|Rs\.?|INR)?\s*"
    r"(?P<sign>[+-])?"
    r"(?P<value>(?:\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d+)?)"
    r"(?P<pct>\s*%)?"
)
_REMOVED_MARKER = "[number removed]"


@dataclass(frozen=True, slots=True)
class NumericClaim:
    raw: str
    value: float
    decimals: int
    is_percent: bool
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class GroundingAssessment:
    claims: tuple[NumericClaim, ...]
    ungrounded: tuple[NumericClaim, ...]

    @property
    def failure_rate(self) -> float:
        if not self.claims:
            return 0.0
        return len(self.ungrounded) / len(self.claims)

    @property
    def status(self) -> GroundingStatus:
        if not self.claims:
            return GroundingStatus.GROUNDED
        if not self.ungrounded:
            return GroundingStatus.GROUNDED
        if len(self.ungrounded) == len(self.claims):
            return GroundingStatus.UNGROUNDED
        return GroundingStatus.PARTIAL


def _parse_number(raw_value: str) -> float | None:
    try:
        return float(Decimal(raw_value.replace(",", "")))
    except (InvalidOperation, ValueError):
        return None


def extract_numeric_claims(text: str) -> list[NumericClaim]:
    """Extract numeric claims from one prose field."""
    if not text:
        return []
    scrubbed = _DATE_TIME_RE.sub(" ", text)
    claims: list[NumericClaim] = []
    for match in _NUMBER_RE.finditer(scrubbed):
        value_text = match.group("value")
        parsed = _parse_number(value_text)
        if parsed is None:
            continue
        if match.group("sign") == "-":
            parsed = -parsed
        decimals = len(value_text.split(".", 1)[1]) if "." in value_text else 0
        claims.append(
            NumericClaim(
                raw=match.group(0).strip(),
                value=parsed,
                decimals=decimals,
                is_percent=bool(match.group("pct")),
                start=match.start(),
                end=match.end(),
            )
        )
    return claims


def _is_small_integer(value: float) -> bool:
    """Small integers/counts (0-10) ground almost any prose number by coincidence."""
    return float(value).is_integer() and abs(value) <= 10.0


def _append_allowed(out: list[float], value: float) -> None:
    if not _is_small_integer(value):
        out.append(value)


def _collect_from_string(text: str, out: list[float]) -> None:
    parsed = _parse_number(text.strip().rstrip("%"))
    if parsed is not None and re.fullmatch(r"[+-]?(?:\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d+)?%?", text.strip()):
        _append_allowed(out, parsed)
        return
    for claim in extract_numeric_claims(text):
        _append_allowed(out, claim.value)


def collect_numeric_values(payload: Any) -> list[float]:
    """Collect numeric leaves (and numbers embedded in strings) from an input slice.

    Small integers/counts are excluded from the allowed set: values like 3
    appear in nearly every slice (counts, legs, thresholds) and would
    otherwise "ground" arbitrary small-number claims.
    """
    values: list[float] = []

    def walk(node: Any) -> None:
        if node is None or isinstance(node, bool):
            return
        if isinstance(node, (int, float, Decimal)):
            try:
                _append_allowed(values, float(node))
            except (TypeError, ValueError):
                return
            return
        if isinstance(node, str):
            _collect_from_string(node, values)
            return
        if isinstance(node, dict):
            for key, item in node.items():
                if isinstance(key, str):
                    _collect_from_string(key, values)
                walk(item)
            return
        if isinstance(node, (list, tuple, set)):
            for item in node:
                walk(item)

    walk(payload)
    return values


def _matches(claim: NumericClaim, candidate: float) -> bool:
    candidates = [candidate]
    if claim.is_percent:
        # Inputs store percentages both as points (0.35) and fractions (0.0035).
        candidates.extend([candidate * 100.0, candidate / 100.0])
    for cand in candidates:
        if round(cand, claim.decimals) == round(claim.value, claim.decimals):
            return True
        if claim.decimals > 0:
            tolerance = max(10.0 ** (-claim.decimals) * 0.51, abs(cand) * 0.01)
            if abs(claim.value - cand) <= tolerance:
                return True
        elif cand == claim.value:
            return True
    return False


def assess_text_grounding(text: str, allowed_values: list[float]) -> GroundingAssessment:
    claims = extract_numeric_claims(text)
    ungrounded = tuple(
        claim for claim in claims if not any(_matches(claim, candidate) for candidate in allowed_values)
    )
    return GroundingAssessment(claims=tuple(claims), ungrounded=ungrounded)


def _strip_ungrounded(text: str, assessment: GroundingAssessment) -> str:
    if not assessment.ungrounded:
        return text
    # Claims were extracted from a date-scrubbed copy with identical length for
    # the matched spans we replace; rebuild from the original text by raw token.
    result = text
    for claim in sorted(assessment.ungrounded, key=lambda c: len(c.raw), reverse=True):
        result = result.replace(claim.raw, _REMOVED_MARKER, 1)
    return result


def ground_agent_output(
    envelope: AgentOutputEnvelope,
    input_slice: Any,
) -> AgentOutputEnvelope:
    """Strip/flag numeric claims not present in the agent's input slice.

    ``invalidating_conditions`` are checked too: fabricated exit levels are
    exactly the numbers that must not survive grounding.
    """
    allowed = collect_numeric_values(input_slice)
    fields: list[tuple[str, str]] = [("summary", envelope.summary)]
    fields.extend(("observations", item) for item in envelope.observations)
    fields.extend(("warnings", item) for item in envelope.warnings)
    fields.extend(("invalidating_conditions", item) for item in envelope.invalidating_conditions)

    all_claims: list[NumericClaim] = []
    all_ungrounded: list[NumericClaim] = []
    cleaned: dict[str, list[str]] = {"observations": [], "warnings": [], "invalidating_conditions": []}
    summary = envelope.summary
    for field_name, text in fields:
        assessment = assess_text_grounding(text, allowed)
        all_claims.extend(assessment.claims)
        all_ungrounded.extend(assessment.ungrounded)
        stripped = _strip_ungrounded(text, assessment)
        if field_name == "summary":
            summary = stripped if len(stripped.strip()) >= 5 else "Agent summary withheld: ungrounded numbers."
        else:
            cleaned[field_name].append(stripped)

    overall = GroundingAssessment(claims=tuple(all_claims), ungrounded=tuple(all_ungrounded))
    warnings = list(cleaned["warnings"])
    confidence = envelope.confidence
    if overall.ungrounded:
        warnings.append(f"UNGROUNDED_NUMERIC_CLAIMS:{len(overall.ungrounded)}")
        confidence = min(confidence, 35 if overall.failure_rate > 0.5 else 50)
    warnings = warnings[:10]

    return envelope.model_copy(
        update={
            "summary": summary[:800],
            "observations": cleaned["observations"][:10],
            "invalidating_conditions": cleaned["invalidating_conditions"][:10],
            "warnings": warnings,
            "confidence": confidence,
            "grounding_status": overall.status,
            "numeric_claim_count": len(overall.claims),
            "ungrounded_numbers": [claim.raw for claim in overall.ungrounded[:20]],
            "grounding_failure_rate": round(overall.failure_rate, 4),
        }
    )
