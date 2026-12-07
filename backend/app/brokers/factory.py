from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.angel_one.client import AngelOneAdapter
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerAdapter
from app.core.config import Settings, TradingMode, apply_runtime_overrides, get_settings
from app.core.exceptions import BrokerError
from app.core.logging import get_logger
from app.core.security import CryptoVault
from app.models.user import EncryptedBrokerCredential

logger = get_logger(__name__)

_adapter_instance: BrokerAdapter | None = None


def get_broker_adapter(settings: Settings | None = None) -> BrokerAdapter:
    """Return configured broker adapter. Never silently falls back from LIVE to mock."""
    global _adapter_instance
    if _adapter_instance is not None and settings is None:
        return _adapter_instance

    cfg = settings or get_settings()
    if cfg.broker_adapter == "angel_one":
        if not (cfg.angel_api_key and cfg.angel_client_id):
            if cfg.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED:
                raise BrokerError(
                    "Live mode requires Angel One credentials; silent fallback to mock is forbidden",
                    code="LIVE_BROKER_MISSING",
                )
        adapter: BrokerAdapter = AngelOneAdapter(cfg)
        if settings is None:
            _adapter_instance = adapter
        return adapter

    if cfg.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED:
        raise BrokerError(
            "LIVE_APPROVAL_REQUIRED mode cannot run on MockBrokerAdapter",
            code="MOCK_FORBIDDEN_IN_LIVE",
        )

    adapter = MockBrokerAdapter(initial_cash_inr=cfg.initial_capital_inr)
    if settings is None:
        _adapter_instance = adapter
    return adapter


async def prime_broker_credentials_from_db(
    db: AsyncSession,
    *,
    user_id: uuid.UUID | None = None,
) -> bool:
    """Decrypt active EncryptedBrokerCredential from DB and apply to runtime broker config."""
    settings = get_settings()
    stmt = select(EncryptedBrokerCredential).where(
        EncryptedBrokerCredential.broker_name == "angel_one",
        EncryptedBrokerCredential.is_active.is_(True),
    )
    if user_id is not None:
        stmt = stmt.where(EncryptedBrokerCredential.user_id == user_id)
    row = await db.scalar(stmt.limit(1))
    if row is None:
        return False

    try:
        vault = CryptoVault(settings.encryption_master_key)
        creds = vault.decrypt_dict(row.encrypted_payload, aad=f"{row.user_id}:angel_one")
    except Exception as exc:
        logger.warning("broker_vault_decrypt_failed", error=type(exc).__name__)
        return False

    updates: dict[str, str] = {}
    if creds.get("api_key"):
        updates["angel_api_key"] = str(creds["api_key"])
    if creds.get("client_id"):
        updates["angel_client_id"] = str(creds["client_id"])
    if creds.get("password"):
        updates["angel_password"] = str(creds["password"])
    if creds.get("totp_secret"):
        updates["angel_totp_secret"] = str(creds["totp_secret"])
    if row.static_ip_registered:
        updates["angel_static_ip"] = str(row.static_ip_registered)

    if updates:
        apply_runtime_overrides(**updates)
        reset_broker_adapter()
        return True
    return False


def reset_broker_adapter() -> None:
    global _adapter_instance
    _adapter_instance = None
