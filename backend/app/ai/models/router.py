from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.definitions import ModelProfile
from app.core.config import Settings, get_settings
from app.models.user import AIModelConfig


async def resolve_model_for_profile(
    db: AsyncSession,
    profile: ModelProfile,
    settings: Settings | None = None,
) -> tuple[str, float, int]:
    """Resolve active (model_id, temperature, max_tokens) from DB config, then env."""
    cfg = settings or get_settings()

    db_row = await db.scalar(
        select(AIModelConfig).where(
            AIModelConfig.profile_name == profile.value,
            AIModelConfig.is_active.is_(True),
        )
    )
    if db_row is not None and db_row.model_id:
        return db_row.model_id, float(db_row.temperature), int(db_row.max_tokens)

    env_map = {
        ModelProfile.PRIMARY_REASONING: cfg.nim_model_primary_reasoning,
        ModelProfile.FAST_ANALYTICAL: cfg.nim_model_fast_analytical,
        ModelProfile.INDEPENDENT_REVIEWER: cfg.nim_model_independent_reviewer,
        ModelProfile.FALLBACK: cfg.nim_model_fallback,
    }
    return env_map.get(profile, "").strip(), 0.1, 1200


async def upsert_model_profile_config(
    db: AsyncSession,
    *,
    profile: ModelProfile,
    model_id: str,
    temperature: str = "0.10",
    max_tokens: int = 1200,
    timeout_seconds: int = 30,
) -> AIModelConfig:
    existing = await db.scalar(select(AIModelConfig).where(AIModelConfig.profile_name == profile.value))
    if existing is None:
        existing = AIModelConfig(
            profile_name=profile.value,
            provider="nvidia_nim",
            model_id=model_id.strip(),
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
            is_active=True,
        )
        db.add(existing)
    else:
        existing.model_id = model_id.strip()
        existing.temperature = temperature
        existing.max_tokens = max_tokens
        existing.timeout_seconds = timeout_seconds
        existing.is_active = True
    await db.flush()
    return existing
