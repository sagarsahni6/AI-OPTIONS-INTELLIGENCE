from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.definitions import ModelProfile
from app.core.config import Settings, get_settings
from app.models.user import AIModelConfig


async def resolve_model_profile_full(
    db: AsyncSession,
    profile: ModelProfile,
    settings: Settings | None = None,
) -> tuple[str, float, int, int]:
    """Resolve active (model_id, temperature, max_tokens, timeout_seconds) from DB config, then env."""
    cfg = settings or get_settings()

    db_row = await db.scalar(
        select(AIModelConfig).where(
            AIModelConfig.profile_name == profile.value,
            AIModelConfig.is_active.is_(True),
        )
    )
    if db_row is not None and db_row.model_id:
        return db_row.model_id, float(db_row.temperature), int(db_row.max_tokens), int(db_row.timeout_seconds)

    env_map = {
        ModelProfile.PRIMARY_REASONING: cfg.nim_model_primary_reasoning,
        ModelProfile.FAST_ANALYTICAL: cfg.nim_model_fast_analytical,
        ModelProfile.INDEPENDENT_REVIEWER: cfg.nim_model_independent_reviewer,
        ModelProfile.FALLBACK: cfg.nim_model_fallback,
    }
    return env_map.get(profile, "").strip(), 0.1, 2000, int(cfg.nvidia_request_timeout_seconds)


async def resolve_all_model_profiles_with_provider(
    db: AsyncSession,
    settings: Settings | None = None,
) -> dict[ModelProfile, tuple[str, str, float, int, int]]:
    """Batch-resolve all ModelProfiles -> (provider, model_id, temperature, max_tokens, timeout_seconds)."""
    cfg = settings or get_settings()
    rows = (await db.scalars(select(AIModelConfig).where(AIModelConfig.is_active.is_(True)))).all()
    by_name = {r.profile_name: r for r in rows if r.model_id}
    env_map = {
        ModelProfile.PRIMARY_REASONING: cfg.nim_model_primary_reasoning,
        ModelProfile.FAST_ANALYTICAL: cfg.nim_model_fast_analytical,
        ModelProfile.INDEPENDENT_REVIEWER: cfg.nim_model_independent_reviewer,
        ModelProfile.FALLBACK: cfg.nim_model_fallback,
    }
    out: dict[ModelProfile, tuple[str, str, float, int, int]] = {}
    for prof in ModelProfile:
        row = by_name.get(prof.value)
        if row is not None:
            out[prof] = (
                str(row.provider or "nvidia_nim").strip().lower(),
                row.model_id,
                float(row.temperature),
                int(row.max_tokens),
                int(row.timeout_seconds),
            )
        else:
            out[prof] = (
                "nvidia_nim",
                env_map.get(prof, "").strip(),
                0.1,
                2400,
                int(cfg.nvidia_request_timeout_seconds),
            )
    return out


async def resolve_all_model_profiles(
    db: AsyncSession,
    settings: Settings | None = None,
) -> dict[ModelProfile, tuple[str, float, int, int]]:
    """Batch-resolve all ModelProfiles in a single DB query."""
    full = await resolve_all_model_profiles_with_provider(db, settings)
    return {prof: (m_id, temp, max_tok, timeout_s) for prof, (_prov, m_id, temp, max_tok, timeout_s) in full.items()}


async def resolve_model_for_profile(
    db: AsyncSession,
    profile: ModelProfile,
    settings: Settings | None = None,
) -> tuple[str, float, int]:
    """Resolve active (model_id, temperature, max_tokens) from DB config, then env."""
    model_id, temp, max_tok, _ = await resolve_model_profile_full(db, profile, settings)
    return model_id, temp, max_tok


async def upsert_model_profile_config(
    db: AsyncSession,
    *,
    profile: ModelProfile,
    model_id: str,
    provider: str = "nvidia_nim",
    temperature: str = "0.10",
    max_tokens: int = 2400,
    timeout_seconds: int = 35,
) -> AIModelConfig:
    existing = await db.scalar(select(AIModelConfig).where(AIModelConfig.profile_name == profile.value))
    clean_prov = (provider or "nvidia_nim").strip().lower()
    if existing is None:
        existing = AIModelConfig(
            profile_name=profile.value,
            provider=clean_prov,
            model_id=model_id.strip(),
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
            is_active=True,
        )
        db.add(existing)
    else:
        existing.provider = clean_prov
        existing.model_id = model_id.strip()
        existing.temperature = temperature
        existing.max_tokens = max_tokens
        existing.timeout_seconds = timeout_seconds
        existing.is_active = True
    await db.flush()
    return existing
