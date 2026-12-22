"""Candidate explanations for the POP Strategy Generator.

The deterministic summary is always available and cites only numbers from
the candidate payload. The optional NIM narrative follows the Trade
Review Coach pattern: every number it cites must ground against the
deterministic facts, otherwise the narrative is suppressed and the
deterministic summary is shown instead. Nothing here trades.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.definitions import ModelProfile
from app.ai.grounding import assess_text_grounding, collect_numeric_values
from app.ai.models.router import resolve_model_profile_full
from app.ai.nim.client import NIMUnavailableError, NvidiaNIMClient
from app.core.logging import get_logger
from app.core.time_utils import utc_now

logger = get_logger(__name__)

PROMPT_VERSION = "popgen-explain-v1"

_SYSTEM_PROMPT = (
    "You explain ONE options strategy candidate produced by a probability-of-profit "
    "generator. You receive deterministic facts computed server-side: structure legs, "
    "payoff, probability of profit estimates, expected value, sizing and constraint "
    "checks. Respond ONLY with a JSON object {\"summary\": string, \"observations\": "
    "[string], \"risks\": [string]}. Rules: cite ONLY numbers that appear in the "
    "payload; never invent prices, percentages, amounts or counts. If a value is null, "
    "say it is unavailable instead of estimating it. summary: 2-3 plain-language "
    "sentences on what the structure does and when it profits. observations: at most "
    "4 short bullets tied to the facts. risks: at most 3 short bullets on what can go "
    "wrong (costs, gaps, volatility changes, liquidity). Do not predict markets and "
    "do not recommend trading; this is an explanation of computed facts only."
)


def _d(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _money(value: Any) -> str:
    dec = _d(value)
    if dec is None:
        return "unavailable"
    return f"₹{dec:,.2f}"


def _pct(value: Any) -> str:
    dec = _d(value)
    if dec is None:
        return "unavailable"
    return f"{dec:.1f}%"


def deterministic_summary(candidate: Mapping[str, Any]) -> str:
    """Plain-language summary built only from candidate payload facts."""
    label = str(candidate.get("label") or candidate.get("catalog_code") or "This structure")
    direction = str(candidate.get("direction") or "NEUTRAL").lower()
    payoff = candidate.get("payoff") or {}
    pop = candidate.get("pop") or {}
    ev = candidate.get("ev") or {}
    sizing = candidate.get("sizing") or {}
    breakevens = payoff.get("breakevens") or []
    be_text = (
        " and ".join(f"{_d(b):,.0f}" for b in breakevens if _d(b) is not None)
        if breakevens
        else "unavailable"
    )
    lots = sizing.get("lots")
    parts = [
        f"{label} is a {direction} defined-risk structure.",
        f"Estimated probability of profit is {_pct(pop.get('pop_rank_pct'))} "
        f"(risk-neutral {_pct(pop.get('pop_rn_pct'))}"
        + (f", physical {_pct(pop.get('pop_physical_pct'))}" if pop.get("pop_physical_pct") is not None else "")
        + ").",
        f"Expected value after costs is {_money(ev.get('ev_per_lot_inr'))} per lot.",
        f"Maximum loss is {_money(payoff.get('max_loss_per_lot_inr'))} per lot"
        + (f" ({_money(sizing.get('max_loss_total_inr'))} for {lots} lot(s))" if lots else "")
        + f"; maximum profit is {_money(payoff.get('max_profit_per_lot_inr'))} per lot.",
        f"Breakeven level(s): {be_text}.",
    ]
    if candidate.get("actionable"):
        parts.append("It passes all generator constraints, including the expected-value and cost gates.")
    else:
        vetoes = [str(v) for v in (candidate.get("veto_reasons") or [])]
        if vetoes:
            parts.append(f"It is not actionable: {', '.join(vetoes)}.")
        else:
            parts.append("It is not actionable under the current constraints.")
    parts.append("Estimates come from the recorded chain snapshot and can change as prices move.")
    return " ".join(parts)


def _parse_nim_explanation(parsed: Mapping[str, Any]) -> tuple[str, list[str], list[str]] | None:
    summary = parsed.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return None

    def _items(key: str, cap: int) -> list[str]:
        raw = parsed.get(key)
        if not isinstance(raw, list):
            return []
        return [str(o).strip() for o in raw if isinstance(o, str) and str(o).strip()][:cap]

    return summary.strip()[:1600], _items("observations", 4), _items("risks", 3)


def _facts_payload(candidate: Any) -> dict[str, Any]:
    """Numeric facts slice handed to NIM (and used as the grounding base)."""
    return {
        "label": candidate.label,
        "catalog_code": candidate.catalog_code,
        "family": candidate.family,
        "direction": candidate.direction,
        "actionable": bool(candidate.actionable),
        "veto_reasons": list(candidate.veto_reasons or []),
        "legs": list(candidate.legs or []),
        "payoff": dict(candidate.payoff or {}),
        "pop": dict(candidate.pop or {}),
        "ev": dict(candidate.ev or {}),
        "sizing": dict(candidate.sizing or {}),
        "constraint_results": dict(candidate.constraint_results or {}),
        "score": str(candidate.score) if candidate.score is not None else None,
        "portfolio_impact": dict(candidate.portfolio_impact or {}),
    }


async def nim_explanation(
    db: AsyncSession,
    candidate: Any,
    *,
    candidate_payload: Mapping[str, Any],
    nim_client: Any | None = None,
) -> dict[str, Any]:
    """Generate (and persist) a grounded NIM explanation for one candidate.

    Any ungrounded number suppresses the narrative; NIM unavailability
    degrades to the deterministic summary. The stored explanation always
    carries an explicit status — narrative is never fabricated.
    """
    summary_text = deterministic_summary(candidate_payload)
    result: dict[str, Any] = {
        "status": "DEGRADED",
        "summary": summary_text,
        "observations": [],
        "risks": [],
        "grounding_status": "NOT_CHECKED",
        "model_id": None,
        "prompt_version": PROMPT_VERSION,
        "generated_at": utc_now().isoformat(),
    }
    payload = _facts_payload(candidate)
    try:
        resolved_model, temperature, max_tokens, timeout_seconds = await resolve_model_profile_full(
            db, ModelProfile.FAST_ANALYTICAL
        )
        client = nim_client if nim_client is not None else NvidiaNIMClient()
        if nim_client is None and not client.is_configured():
            raise NIMUnavailableError("NVIDIA_API_KEY is not configured", code="NIM_NOT_CONFIGURED")
        nim_result = await client.chat_completion(
            profile=ModelProfile.FAST_ANALYTICAL,
            model_id=resolved_model,
            system_prompt=_SYSTEM_PROMPT,
            user_payload=payload,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=float(timeout_seconds),
        )
        result["model_id"] = getattr(nim_result, "model_id", None) or resolved_model or None
        parsed = _parse_nim_explanation(getattr(nim_result, "parsed_json", None) or {})
        if parsed is None:
            result["grounding_status"] = "NOT_CHECKED"
            logger.info("popgen_explain_contract_mismatch", candidate_id=str(candidate.id))
        else:
            nim_summary, observations, risks = parsed
            allowed = collect_numeric_values(payload)
            ungrounded: list[str] = []
            claims_total = 0
            for text in [nim_summary, *observations, *risks]:
                assessment = assess_text_grounding(text, allowed)
                claims_total += len(assessment.claims)
                ungrounded.extend(claim.raw for claim in assessment.ungrounded)
            if ungrounded:
                result["status"] = "SUPPRESSED_UNGROUNDED"
                result["grounding_status"] = (
                    "UNGROUNDED" if len(ungrounded) == claims_total and claims_total else "PARTIAL"
                )
                logger.warning(
                    "popgen_explain_suppressed_ungrounded",
                    candidate_id=str(candidate.id),
                    ungrounded=ungrounded[:5],
                )
            else:
                result["status"] = "COMPLETED"
                result["summary"] = nim_summary
                result["observations"] = observations
                result["risks"] = risks
                result["grounding_status"] = "GROUNDED"
    except NIMUnavailableError as exc:
        logger.info("popgen_explain_degraded", candidate_id=str(candidate.id), code=exc.code)
    except Exception as exc:  # defensive: explanation must never break generation reads
        logger.warning("popgen_explain_degraded_unexpected", candidate_id=str(candidate.id), error=str(exc))

    candidate.explanation = result
    await db.commit()
    await db.refresh(candidate)
    return result
