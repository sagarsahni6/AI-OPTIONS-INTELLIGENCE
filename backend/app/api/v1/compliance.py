from __future__ import annotations

import ipaddress
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_password_confirmation, require_roles
from app.brokers.factory import get_broker_adapter, prime_broker_credentials_from_db, reset_broker_adapter
from app.compliance.service import (
    attest_compliance_check,
    evaluate_live_compliance_gate,
    invalidate_compliance_checks,
)
from app.core.config import UserRole, clear_broker_runtime_overrides, get_settings
from app.core.security import CryptoVault
from app.database.session import get_db_session
from app.models.user import EncryptedBrokerCredential, User

router = APIRouter(prefix="/compliance", tags=["Compliance & Broker Config"])


class AttestCheckRequest(BaseModel):
    check_code: str
    is_satisfied: bool
    evidence_note: str = Field(min_length=3, max_length=500)


class SaveBrokerCredentialsRequest(BaseModel):
    api_key: str = Field(min_length=4, max_length=128)
    client_id: str = Field(min_length=2, max_length=64)
    password_or_pin: str = Field(min_length=4, max_length=64)
    totp_secret: str = Field(min_length=8, max_length=128)
    static_ip_registered: str = Field(min_length=7, max_length=64)

    @field_validator("static_ip_registered")
    @classmethod
    def _validate_static_ipv4(cls, value: str) -> str:
        # M-14: a registered static IP must be a real, routable IPv4.
        ip = ipaddress.IPv4Address(value.strip())
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
            raise ValueError("static_ip_registered must be a routable public IPv4 address")
        return str(ip)


@router.get("/status")
async def get_compliance_status(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    permitted, blockers, rows = await evaluate_live_compliance_gate(db, current_user.id)
    await db.commit()
    return {
        "live_execution_permitted": permitted,
        "blockers": blockers,
        "checks": [
            {
                "check_code": r.check_code,
                "description": r.description,
                "is_satisfied": r.is_satisfied,
                "evidence_note": r.evidence_note,
                "verified_at": r.verified_at.isoformat() if r.verified_at else None,
            }
            for r in rows
        ],
    }


@router.post("/attest")
async def update_compliance_attestation(
    payload: AttestCheckRequest,
    # M-14: attestation is a live-enablement action; require password confirmation.
    current_user: Annotated[User, Depends(require_password_confirmation(UserRole.ADMIN))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    row = await attest_compliance_check(
        db,
        user_id=current_user.id,
        check_code=payload.check_code,
        is_satisfied=payload.is_satisfied,
        evidence_note=payload.evidence_note,
    )
    return {
        "check_code": row.check_code,
        "is_satisfied": row.is_satisfied,
        "verified_at": row.verified_at.isoformat() if row.verified_at else None,
    }


@router.put("/broker-credentials")
async def save_encrypted_broker_credentials(
    payload: SaveBrokerCredentialsRequest,
    current_user: Annotated[User, Depends(require_password_confirmation(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Encrypt Angel One credentials at rest using AES-256-GCM; never returns secrets."""
    settings = get_settings()
    api_key = payload.api_key.strip()
    client_id = payload.client_id.strip()
    password_or_pin = payload.password_or_pin.strip()
    totp_secret = payload.totp_secret.strip().replace(" ", "")
    static_ip = payload.static_ip_registered.strip()

    vault = CryptoVault(settings.encryption_master_key)
    ciphertext = vault.encrypt_dict(
        {
            "api_key": api_key,
            "client_id": client_id,
            "password": password_or_pin,
            "totp_secret": totp_secret,
        },
        aad=f"{current_user.id}:angel_one",
    )
    row = await db.scalar(
        select(EncryptedBrokerCredential).where(
            EncryptedBrokerCredential.user_id == current_user.id,
            EncryptedBrokerCredential.broker_name == "angel_one",
        )
    )
    if row is None:
        row = EncryptedBrokerCredential(
            user_id=current_user.id,
            broker_name="angel_one",
            encrypted_payload=ciphertext,
            static_ip_registered=static_ip,
            is_active=True,
        )
        db.add(row)
    else:
        row.encrypted_payload = ciphertext
        row.static_ip_registered = static_ip
        row.is_active = True

    # M-14: credential/IP changes force re-attestation before live use.
    await invalidate_compliance_checks(
        db,
        user_id=current_user.id,
        check_codes=("STATIC_IP_WHITELISTED", "ANGEL_ONE_API_PERMISSIONS"),
    )
    await record_audit_log(
        db,
        action="BROKER_CREDENTIALS_STORED_ENCRYPTED",
        resource_type="encrypted_broker_credential",
        actor_user_id=current_user.id,
        details={"broker": "angel_one", "static_ip": static_ip},
    )
    await db.commit()
    primed = await prime_broker_credentials_from_db(db, user_id=current_user.id)
    return {
        "broker_name": "angel_one",
        "static_ip_registered": row.static_ip_registered,
        "stored_encrypted": True,
        "vault_primed": primed,
    }


def _mask_client_id(cid: str | None) -> str | None:
    if not cid:
        return None
    s = cid.strip()
    if len(s) <= 4:
        return "*" * len(s)
    return f"{s[:2]}***{s[-2:]}"


@router.get("/broker-credentials")
async def get_broker_credentials_status(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    row = await db.scalar(
        select(EncryptedBrokerCredential).where(
            EncryptedBrokerCredential.user_id == current_user.id,
            EncryptedBrokerCredential.broker_name == "angel_one",
        )
    )
    settings = get_settings()
    vault_client_masked: str | None = None
    if row is not None and row.is_active:
        try:
            creds = CryptoVault(settings.encryption_master_key).decrypt_dict(
                row.encrypted_payload, aad=f"{row.user_id}:angel_one"
            )
            vault_client_masked = _mask_client_id(str(creds.get("client_id") or ""))
        except Exception:
            vault_client_masked = "DECRYPT_ERR"
    return {
        "broker_name": "angel_one",
        "configured": row is not None and row.is_active,
        "static_ip_registered": row.static_ip_registered if row else None,
        "key_version": row.key_version if row else None,
        "vault_client_id_masked": vault_client_masked,
        "active_client_id_masked": _mask_client_id(settings.angel_client_id),
    }


@router.post("/broker-credentials/verify")
async def verify_active_broker_credentials(
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Verify active Angel One SmartAPI login without exposing credentials."""
    await prime_broker_credentials_from_db(db, user_id=current_user.id)
    cfg = get_settings()
    # M-22: verify through the shared singleton session instead of a fresh
    # adapter that would force a competing login/token rotation.
    adapter = get_broker_adapter()
    if getattr(adapter, "adapter_name", "") != "angel_one":
        return {
            "authenticated": False,
            "client_id_masked": _mask_client_id(cfg.angel_client_id),
            "detail": f"Active broker adapter is {getattr(adapter, 'adapter_name', 'unknown')}, not angel_one.",
        }
    try:
        ok = await adapter.authenticate()
        return {
            "authenticated": bool(ok),
            "client_id_masked": _mask_client_id(cfg.angel_client_id),
            "detail": "SmartAPI session authenticated successfully.",
        }
    except Exception as exc:
        return {
            "authenticated": False,
            "client_id_masked": _mask_client_id(cfg.angel_client_id),
            "detail": str(exc),
        }


@router.delete("/broker-credentials")
async def clear_broker_credentials_vault(
    current_user: Annotated[User, Depends(require_password_confirmation(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Deactivate DB Vault credentials and fall back cleanly to environment .env values."""
    row = await db.scalar(
        select(EncryptedBrokerCredential).where(
            EncryptedBrokerCredential.user_id == current_user.id,
            EncryptedBrokerCredential.broker_name == "angel_one",
        )
    )
    if row is not None:
        row.is_active = False
    await invalidate_compliance_checks(
        db,
        user_id=current_user.id,
        check_codes=("STATIC_IP_WHITELISTED", "ANGEL_ONE_API_PERMISSIONS"),
    )
    clear_broker_runtime_overrides()
    reset_broker_adapter()
    await record_audit_log(
        db,
        action="BROKER_CREDENTIALS_VAULT_CLEARED",
        resource_type="encrypted_broker_credential",
        actor_user_id=current_user.id,
        details={"broker": "angel_one"},
    )
    await db.commit()
    cfg = get_settings()
    return {
        "cleared": True,
        "active_client_id_masked": _mask_client_id(cfg.angel_client_id),
    }
