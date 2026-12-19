from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.angel_one.client import AngelOneAdapter
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerAdapter
from app.brokers.zerodha_kite.client import ZerodhaKiteAdapter
from app.core.config import Settings, TradingMode, apply_runtime_overrides, clear_broker_runtime_overrides, get_settings
from app.core.exceptions import BrokerError, SafetyViolationError
from app.core.logging import get_logger
from app.core.security import CryptoVault
from app.models.user import EncryptedBrokerCredential

logger = get_logger(__name__)

_adapter_instance: BrokerAdapter | None = None
_secondary_instance: BrokerAdapter | None = None
# H-19: the broker session is a process-global singleton. Track which
# user's vault credential primed it so live execution for any other user
# can be refused instead of silently trading on the wrong account.
_primed_user_id: uuid.UUID | None = None
_primed_from_db: bool = False


def primed_credential_user_id() -> uuid.UUID | None:
    return _primed_user_id


def assert_primed_credential_user(user_id: uuid.UUID) -> None:
    """H-19: refuse live execution when the primed broker credential
    belongs to a different user than the one executing."""
    if _primed_from_db and _primed_user_id is not None and _primed_user_id != user_id:
        raise SafetyViolationError(
            "Broker session is primed with another user's credentials; "
            "live execution is single-operator until per-user adapters land",
            code="BROKER_USER_MISMATCH",
        )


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
    """Return standby secondary broker for quote cross-check/failover only (never dual order-routing).

    M-22: cached singleton — building a fresh adapter per call forced
    competing logins/token rotations on the same account.
    """
    global _secondary_instance
    cfg = settings or get_settings()
    sec = (cfg.secondary_quote_broker or "").strip().lower()
    if not sec or sec == cfg.broker_adapter:
        return None
    if settings is None and _secondary_instance is not None and _secondary_instance.adapter_name == sec:
        return _secondary_instance
    adapter: BrokerAdapter | None = None
    if sec == "zerodha_kite" and cfg.zerodha_api_key and cfg.zerodha_access_token:
        adapter = ZerodhaKiteAdapter(cfg)
    elif sec == "angel_one" and cfg.angel_api_key and cfg.angel_client_id:
        adapter = AngelOneAdapter(cfg)
    if adapter is not None and settings is None:
        _secondary_instance = adapter
    return adapter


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
    global _primed_user_id, _primed_from_db
    settings = get_settings()
    stmt = select(EncryptedBrokerCredential).where(
        EncryptedBrokerCredential.broker_name == "angel_one",
        EncryptedBrokerCredential.is_active.is_(True),
    )
    if user_id is not None:
        stmt = stmt.where(EncryptedBrokerCredential.user_id == user_id)
    # H-19: deterministic selection; ambiguous multi-user priming is refused.
    rows = list((await db.scalars(stmt.order_by(EncryptedBrokerCredential.created_at.asc()))).all())
    if user_id is None and len({r.user_id for r in rows}) > 1:
        logger.critical(
            "broker_prime_ambiguous_multi_user",
            detail="Multiple users hold active Angel credentials; refusing to prime a global session",
        )
        return False
    row = rows[0] if rows else None
    if row is None:
        # H-19: no vault row -> drop stale DB-primed overrides so a deleted
        # credential cannot keep trading from process memory.
        if _primed_from_db:
            clear_broker_runtime_overrides()
            _primed_user_id = None
            _primed_from_db = False
            reset_broker_adapter()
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
        _primed_user_id = row.user_id
        _primed_from_db = True
        reset_broker_adapter()
        return True
    return False


def reset_broker_adapter() -> None:
    global _adapter_instance, _secondary_instance
    # L-15: stop the tick streamer bound to the old session before dropping
    # the singleton so it cannot keep streaming on rotated tokens.
    old = _adapter_instance
    _adapter_instance = None
    _secondary_instance = None
    if old is not None:
        streamer = getattr(old, "streamer", None) or getattr(old, "_streamer", None)
        stop_fn = getattr(streamer, "stop", None) if streamer is not None else None
        if callable(stop_fn):
            try:
                stop_fn()
            except Exception:
                pass
