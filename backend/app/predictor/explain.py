"""Drivers + explanation for predictor forecasts.

Deterministic drivers/summary are always available and cite only
computed numbers. The optional NIM narrative follows the POP generator
pattern (``app.generator.explain``): every number it cites must ground
against the deterministic facts payload, otherwise the narrative is
suppressed and the deterministic text stands. Nothing here trades.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.definitions import ModelProfile
from app.ai.grounding import assess_text_grounding, collect_numeric_values
from app.ai.models.router import resolve_model_profile_full
from app.ai.nim.client import NIMUnavailableError, NvidiaNIMClient
from app.core.logging import get_logger

logger = get_logger(__name__)

PROMPT_VERSION = "predictor-explain-v1"

_SYSTEM_PROMPT = (
    "You explain ONE next-session Nifty probability forecast produced by a "
    "transparent rule-based model. You receive deterministic facts computed "
    "server-side: direction/gap probabilities, expected range band, regime "
    "call and the feature snapshot. Respond ONLY with a JSON object "
    '{"summary": string, "drivers": [string, string, string]}. Rules: '
    "cite ONLY numbers that appear in the payload; never invent prices, "
    "percentages or counts. If a feature value is null, say it is "
    "unavailable instead of estimating it. summary: 2-3 plain-language "
    "sentences on what the forecast says and its limits (it is "
    "uncalibrated). drivers: exactly 3 short plain-English reasons tied to "
    "the facts. Do not recommend trading and do not promise outcomes."
)


def deterministic_summary(facts: Mapping[str, Any]) -> str:
    direction = facts.get("direction_pct") or {}
    gap = facts.get("gap_pct") or {}
    band = facts.get("range") or {}
    return (
        f"For {facts.get('target_date')}, the model puts Nifty up "
        f"{direction.get('up', 0):.0f}%, flat {direction.get('flat', 0):.0f}%, "
        f"down {direction.get('down', 0):.0f}% versus the reference close "
        f"{facts.get('reference_close', 0):,.0f}, with an expected high-low band of "
        f"{band.get('low', 0):,.0f}-{band.get('high', 0):,.0f}. "
        f"Gap odds: up {gap.get('up', 0):.0f}%, flat {gap.get('flat', 0):.0f}%, "
        f"down {gap.get('down', 0):.0f}%. Regime call: {facts.get('regime')}. "
        "This is an uncalibrated rule-based forecast, not a prediction to trade on."
    )


def _parse(parsed: Mapping[str, Any]) -> tuple[str, list[str]] | None:
    summary = parsed.get("summary")
    drivers = parsed.get("drivers")
    if not isinstance(summary, str) or not summary.strip():
        return None
    if not isinstance(drivers, list):
        return None
    clean = [str(d).strip() for d in drivers if isinstance(d, str) and str(d).strip()]
    if len(clean) != 3:
        return None
    return summary.strip()[:1600], [d[:300] for d in clean]


async def explain_forecast(
    db: AsyncSession,
    *,
    facts: dict[str, Any],
    deterministic_drivers: list[str],
    nim_client: Any | None = None,
) -> tuple[list[str], str, str]:
    """Return (drivers, explanation, source) — NIM only when grounded."""
    summary = deterministic_summary(facts)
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
            user_payload=facts,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=float(timeout_seconds),
        )
        parsed = _parse(getattr(nim_result, "parsed_json", None) or {})
        if parsed is None:
            logger.info("predictor_explain_contract_mismatch")
            return deterministic_drivers, summary, "deterministic"
        nim_summary, nim_drivers = parsed
        allowed = collect_numeric_values(facts)
        ungrounded: list[str] = []
        for text in [nim_summary, *nim_drivers]:
            assessment = assess_text_grounding(text, allowed)
            ungrounded.extend(claim.raw for claim in assessment.ungrounded)
        if ungrounded:
            logger.warning("predictor_explain_suppressed_ungrounded", ungrounded=ungrounded[:5])
            return deterministic_drivers, summary, "deterministic"
        return nim_drivers, nim_summary, "nim"
    except NIMUnavailableError as exc:
        logger.info("predictor_explain_degraded", code=exc.code)
    except Exception as exc:  # explanation must never break forecast storage
        logger.warning("predictor_explain_degraded_unexpected", error=str(exc))
    return deterministic_drivers, summary, "deterministic"
