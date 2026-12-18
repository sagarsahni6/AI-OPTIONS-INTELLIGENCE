from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.angel_one.client import AngelOneAdapter
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerAdapter
from app.brokers.zerodha_kite.client import ZerodhaKiteAdapter
from app.core.config import Settings, TradingMode, apply_runtime_overrides, get_settings
from app.core.exceptions import BrokerError, SafetyViolationError
from app.core.logging import get_logger
from app.core.security import CryptoVault
from app.models.user import EncryptedBrokerCredential

logger = get_logger(__name__)

_adapter_instance: BrokerAdapter | None = None


def get_broker_adapter(settings: Settings | None = None) -> BrokerAdapter:
    """Return configured single active order-routing broker adapter. Never silently falls back from LIVE to mock."""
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

    if cfg.broker_adapter == "zerodha_kite":
        if not (cfg.zerodha_api_key and cfg.zerodha_access_token):
            if cfg.trading_mode == TradingMode.LIVE_APPROVAL_REQUIRED:
                raise BrokerError(
                    "Live mode requires Zerodha Kite credentials; silent fallback to mock is forbidden",
                    code="LIVE_BROKER_MISSING",
                )
        adapter = ZerodhaKiteAdapter(cfg)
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


def get_secondary_quote_adapter(settings: Settings | None = None) -> BrokerAdapter | None:
    """Return standby secondary broker for quote cross-check/failover only (never dual order-routing)."""
    cfg = settings or get_settings()
    sec = (cfg.secondary_quote_broker or "").strip().lower()
    if not sec or sec == cfg.broker_adapter:
        return None
    if sec == "zerodha_kite" and cfg.zerodha_api_key and cfg.zerodha_access_token:
        return ZerodhaKiteAdapter(cfg)
    if sec == "angel_one" and cfg.angel_api_key and cfg.angel_client_id:
        return AngelOneAdapter(cfg)
    return None


async def cross_check_broker_quotes(
    primary: BrokerAdapter,
    secondary: BrokerAdapter,
    *,
    exchange: str,
    token: str,
    trading_symbol: str,
    max_divergence_pct: float | None = None,
) -> dict[str, Any]:
    """Cross-check primary vs secondary broker quote and fail closed on disagreement or error."""
    limit_pct = float(
        max_divergence_pct
        if max_divergence_pct is not None
        else get_settings().quote_crosscheck_max_divergence_pct
    )
    if primary.adapter_name == secondary.adapter_name:
        raise SafetyViolationError(
            "Quote cross-check requires two distinct broker adapters.",
            code="CROSSCHECK_SAME_BROKER",
        )
    try:
        q1 = await primary.get_quote(exchange, token, trading_symbol)
        q2 = await secondary.get_quote(exchange, token, trading_symbol)
    except Exception as exc:
        raise SafetyViolationError(
            f"Cross-broker quote check failed closed ({primary.adapter_name} vs {secondary.adapter_name}): {exc}",
            code="BROKER_QUOTE_CROSSCHECK_ERROR",
        ) from exc

    p1 = float(q1.ltp or 0)
    p2 = float(q2.ltp or 0)
    if p1 <= 0.0 or p2 <= 0.0:
        raise SafetyViolationError(
            f"Non-positive LTP during cross-broker quote check: {p1} vs {p2}",
            code="BROKER_QUOTE_DISAGREEMENT",
        )
    div_pct = round(abs(p1 - p2) / ((p1 + p2) / 2.0) * 100.0, 4)
    if div_pct > limit_pct:
        raise SafetyViolationError(
            f"Cross-broker quote disagreement {div_pct:.2f}% > {limit_pct:.2f}% "
            f"({primary.adapter_name}={p1:.2f} vs {secondary.adapter_name}={p2:.2f})",
            code="BROKER_QUOTE_DISAGREEMENT",
            details={
                "primary_broker": primary.adapter_name,
                "secondary_broker": secondary.adapter_name,
                "primary_ltp": p1,
                "secondary_ltp": p2,
                "divergence_pct": div_pct,
                "max_divergence_pct": limit_pct,
            },
        )
    return {
        "agreed": True,
        "primary_broker": primary.adapter_name,
        "secondary_broker": secondary.adapter_name,
        "primary_ltp": str(q1.ltp),
        "secondary_ltp": str(q2.ltp),
        "divergence_pct": div_pct,
        "max_divergence_pct": limit_pct,
    }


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
