from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.auth.dependencies import get_current_user, require_roles
from app.compliance.service import attest_compliance_check, evaluate_live_compliance_gate
from app.core.config import UserRole, get_settings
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
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN))],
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
    current_user: Annotated[User, Depends(require_roles(UserRole.ADMIN, UserRole.TRADER))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Encrypt Angel One credentials at rest using AES-256-GCM; never returns secrets."""
    settings = get_settings()
    vault = CryptoVault(settings.encryption_master_key)
    ciphertext = vault.encrypt_dict(
        {
            "api_key": payload.api_key,
            "client_id": payload.client_id,
            "password": payload.password_or_pin,
            "totp_secret": payload.totp_secret,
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
            static_ip_registered=payload.static_ip_registered,
            is_active=True,
        )
        db.add(row)
    else:
        row.encrypted_payload = ciphertext
        row.static_ip_registered = payload.static_ip_registered
        row.is_active = True

    await record_audit_log(
        db,
        action="BROKER_CREDENTIALS_STORED_ENCRYPTED",
        resource_type="encrypted_broker_credential",
        actor_user_id=current_user.id,
        details={"broker": "angel_one", "static_ip": payload.static_ip_registered},
    )
    await db.commit()
    return {
        "broker_name": "angel_one",
        "static_ip_registered": row.static_ip_registered,
        "stored_encrypted": True,
    }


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
    return {
        "broker_name": "angel_one",
        "configured": row is not None and row.is_active,
        "static_ip_registered": row.static_ip_registered if row else None,
        "key_version": row.key_version if row else None,
    }
