"""Vault-backed persistence for Telegram secrets entered via the Settings UI.

Secrets are stored AES-256-GCM encrypted (existing CryptoVault) in a
SystemSetting row and restored into runtime overrides at startup, so a
UI-entered bot token survives restarts. Values are never logged or returned
by any API (booleans only).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import apply_runtime_overrides, get_settings
from app.core.logging import get_logger
from app.core.security import CryptoVault
from app.core.time_utils import utc_now
from app.models.user import SystemSetting

logger = get_logger(__name__)

SETTING_KEY = "telegram_secrets_vault"
_AAD = "telegram-secrets"
_SECRET_FIELDS = ("telegram_bot_token", "telegram_webhook_secret")


def _vault() -> CryptoVault:
    return CryptoVault(get_settings().encryption_master_key)


async def persist_telegram_secrets(db: AsyncSession, *, updated_by=None) -> bool:
    """Encrypt current runtime telegram secrets into the DB. Returns success."""
    settings = get_settings()
    payload = {f: getattr(settings, f) for f in _SECRET_FIELDS if (getattr(settings, f) or "").strip()}
    if not payload:
        return False
    try:
        blob = _vault().encrypt_dict(payload, aad=_AAD)
    except Exception as exc:
        logger.warning("telegram_secret_persist_failed", error=str(exc))
        return False
    row = await db.scalar(select(SystemSetting).where(SystemSetting.setting_key == SETTING_KEY))
    value = {"ciphertext": blob, "fields": sorted(payload.keys())}
    if row is None:
        db.add(
            SystemSetting(
                setting_key=SETTING_KEY,
                setting_value=value,
                description="Vault-encrypted Telegram bot token / webhook secret",
                updated_by=updated_by,
                last_changed_at=utc_now(),
            )
        )
    else:
        row.setting_value = value
        row.updated_by = updated_by
        row.last_changed_at = utc_now()
    await db.flush()
    return True


async def restore_telegram_secrets(db: AsyncSession) -> bool:
    """Decrypt stored telegram secrets into runtime overrides (startup)."""
    row = await db.scalar(select(SystemSetting).where(SystemSetting.setting_key == SETTING_KEY))
    if row is None or not isinstance(row.setting_value, dict):
        return False
    blob = str(row.setting_value.get("ciphertext") or "")
    if not blob:
        return False
    try:
        data = _vault().decrypt_dict(blob, aad=_AAD)
    except Exception as exc:
        logger.warning("telegram_secret_restore_failed", error=str(exc))
        return False
    updates = {f: data[f] for f in _SECRET_FIELDS if isinstance(data.get(f), str) and data[f].strip()}
    if not updates:
        return False
    apply_runtime_overrides(**updates)
    logger.info("telegram_secrets_restored", fields=sorted(updates.keys()))
    return True
