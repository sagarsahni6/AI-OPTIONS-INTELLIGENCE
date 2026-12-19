from __future__ import annotations

import asyncio
import secrets
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.auth.dependencies import (
    get_current_user,
    get_refresh_store,
    require_roles,
    verify_fresh_mfa_step_up,
)
from app.auth.mfa_guard import verify_user_totp
from app.core.config import UserRole, get_settings
from app.core.exceptions import AuthenticationError, ConflictError
from app.core.security import (
    CryptoVault,
    JWTManager,
    RefreshTokenFamilyStore,
    TOTPManager,
    hash_password,
    verify_password,
)
from app.core.time_utils import to_utc, utc_now
from app.database.session import get_db_session
from app.models.paper import PaperAccount
from app.models.risk import RiskProfile
from app.models.user import User, UserSession
from app.schemas.auth import (
    BootstrapAdminRequest,
    LoginRequest,
    LogoutRequest,
    MFASetupRequest,
    MFASetupResponse,
    MFAVerifyRequest,
    RefreshRequest,
    RegisterUserRequest,
    TokenResponse,
    UserProfileResponse,
)

router = APIRouter(prefix="/auth", tags=["Auth"])

# M-13: a session may slide via refresh for at most this long from login.
SESSION_ABSOLUTE_MAX_DAYS = 30

# L-07: serialize first-admin bootstrap (plus a Postgres advisory lock below).
_bootstrap_lock = asyncio.Lock()

# L-07: dummy hash so unknown-user logins cost the same Argon2 verify as
# real ones (no user-enumeration timing oracle).
_dummy_password_hash: str | None = None


def _get_dummy_password_hash() -> str:
    global _dummy_password_hash
    if _dummy_password_hash is None:
        _dummy_password_hash = hash_password(secrets.token_urlsafe(32))
    return _dummy_password_hash


def _client_ip(request: Request) -> str | None:
    if request.client:
        return request.client.host
    return None


async def _create_default_user_profiles(db: AsyncSession, user: User) -> None:
    settings = get_settings()
    db.add(
        RiskProfile(
            user_id=user.id,
            capital_inr=settings.initial_capital_inr,
            risk_per_trade_pct=settings.default_risk_per_trade_pct,
            max_risk_per_trade_pct=settings.max_risk_per_trade_pct,
            daily_loss_limit_pct=settings.daily_loss_limit_pct,
            weekly_loss_limit_pct=settings.weekly_loss_limit_pct,
            max_simultaneous_positions=settings.max_simultaneous_positions,
            consecutive_loss_pause_count=settings.consecutive_loss_pause_count,
            max_open_exposure_pct=settings.max_open_exposure_pct,
            allow_naked_short=False,
            allow_averaging_losers=False,
            kill_switch_active=False,
        )
    )
    db.add(
        PaperAccount(
            user_id=user.id,
            initial_capital_inr=settings.initial_capital_inr,
            cash_balance_inr=settings.initial_capital_inr,
            reserved_margin_inr=Decimal("0.00"),
            realized_pnl_inr=Decimal("0.00"),
            total_charges_inr=Decimal("0.00"),
        )
    )


@router.get("/setup-status")
async def setup_status(
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, bool]:
    """Server truth for first-run setup (A7): whether bootstrap is still open.

    Unauthenticated by design — the login page needs it before sign-in to
    decide whether to offer the first-run setup tab. Returns only booleans.
    """
    existing_count = await db.scalar(select(func.count()).select_from(User))
    initialized = bool(existing_count and existing_count > 0)
    return {"initialized": initialized, "bootstrap_available": not initialized}


@router.post("/bootstrap", response_model=UserProfileResponse, status_code=status.HTTP_201_CREATED)
async def bootstrap_admin(
    payload: BootstrapAdminRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> UserProfileResponse:
    """Create the very first ADMIN user when the database has zero users."""
    # L-07: serialize bootstrap so two concurrent first-run requests cannot
    # both pass the zero-user check (advisory lock covers multi-process PG).
    async with _bootstrap_lock:
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            await db.execute(text("SELECT pg_advisory_xact_lock(727001)"))
        existing_count = await db.scalar(select(func.count()).select_from(User))
        if existing_count and existing_count > 0:
            raise ConflictError("System already initialized; admin bootstrap disabled", code="ALREADY_BOOTSTRAPPED")

        user = User(
            email=payload.email.lower(),
            username=payload.username.strip(),
            full_name=payload.full_name.strip(),
            password_hash=hash_password(payload.password),
            role=UserRole.ADMIN.value,
            is_active=True,
            mfa_enabled=False,
        )
        db.add(user)
        await db.flush()
        await _create_default_user_profiles(db, user)
        await record_audit_log(
            db,
            action="USER_BOOTSTRAP_ADMIN",
            resource_type="user",
            actor_user_id=user.id,
            resource_id=str(user.id),
            ip_address=_client_ip(request),
            details={"username": user.username},
        )
        await db.commit()
        await db.refresh(user)
        return UserProfileResponse.model_validate(user)


@router.post("/users", response_model=UserProfileResponse, status_code=status.HTTP_201_CREATED)
async def register_user(
    payload: RegisterUserRequest,
    request: Request,
    admin_user: Annotated[User, Depends(require_roles(UserRole.ADMIN))],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> UserProfileResponse:
    # M-15: minting a new ADMIN requires a fresh MFA step-up.
    if payload.role == UserRole.ADMIN:
        await verify_fresh_mfa_step_up(request, admin_user, db)
    duplicate = await db.scalar(
        select(User).where(or_(User.email == payload.email.lower(), User.username == payload.username))
    )
    if duplicate is not None:
        raise ConflictError("User with this email or username already exists")

    user = User(
        email=payload.email.lower(),
        username=payload.username.strip(),
        full_name=payload.full_name.strip(),
        password_hash=hash_password(payload.password),
        role=payload.role.value,
        is_active=True,
    )
    db.add(user)
    await db.flush()
    await _create_default_user_profiles(db, user)
    await record_audit_log(
        db,
        action="USER_CREATED",
        resource_type="user",
        actor_user_id=admin_user.id,
        resource_id=str(user.id),
        ip_address=_client_ip(request),
        details={"created_username": user.username, "role": user.role},
    )
    await db.commit()
    await db.refresh(user)
    return UserProfileResponse.model_validate(user)


@router.post("/login", response_model=TokenResponse)
async def login(
    payload: LoginRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    refresh_store: Annotated[RefreshTokenFamilyStore, Depends(get_refresh_store)],
) -> TokenResponse:
    settings = get_settings()
    identifier = payload.identifier.strip()
    user = await db.scalar(select(User).where(or_(User.email == identifier.lower(), User.username == identifier)))
    if user is None or not user.is_active:
        # L-07: burn an Argon2 verify so unknown users are not
        # distinguishable from wrong passwords by timing.
        verify_password(payload.password, _get_dummy_password_hash())
        raise AuthenticationError("Invalid credentials")

    valid, needs_rehash = verify_password(payload.password, user.password_hash)
    if not valid:
        await record_audit_log(
            db,
            action="AUTH_LOGIN_FAILED",
            resource_type="user",
            actor_user_id=user.id,
            resource_id=str(user.id),
            ip_address=_client_ip(request),
            details={"reason": "invalid_password"},
        )
        await db.commit()
        raise AuthenticationError("Invalid credentials")

    if needs_rehash:
        user.password_hash = hash_password(payload.password)

    mfa_verified = False
    mfa_consumed_at = None
    session_id = uuid.uuid4()
    if user.mfa_enabled:
        if not payload.mfa_code or not user.mfa_secret_encrypted:
            raise AuthenticationError("MFA verification code required", code="MFA_REQUIRED")
        vault = CryptoVault(settings.encryption_master_key)
        secret_data = vault.decrypt_dict(user.mfa_secret_encrypted, aad=str(user.id))
        # M-11/M-12: replay-guarded + lockout-counted verification.
        mfa_consumed_at = await verify_user_totp(
            db, user, secret_data["secret"], payload.mfa_code, purpose="login", session_id=str(session_id)
        )
        mfa_verified = True

    now = utc_now()
    mfa_verified_at = mfa_consumed_at if mfa_verified else None
    family_id = secrets.token_urlsafe(24)
    jwt_mgr = JWTManager(settings)
    access_token, _ = jwt_mgr.create_access_token(
        user_id=str(user.id),
        role=user.role,
        session_id=str(session_id),
        mfa_verified=mfa_verified,
        mfa_verified_at=mfa_verified_at,
    )
    refresh_token, refresh_jti = jwt_mgr.create_refresh_token(
        user_id=str(user.id),
        role=user.role,
        session_id=str(session_id),
        family_id=family_id,
    )

    ttl_seconds = settings.refresh_token_expire_days * 86400
    session_row = UserSession(
        id=session_id,
        user_id=user.id,
        family_id=family_id,
        current_jti=refresh_jti,
        mfa_verified=mfa_verified,
        mfa_verified_at=mfa_verified_at,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("user-agent", "")[:512],
        expires_at=now + timedelta(days=settings.refresh_token_expire_days),
    )
    user.last_login_at = now
    db.add(session_row)
    await refresh_store.register_family(family_id, refresh_jti, ttl_seconds)
    await record_audit_log(
        db,
        action="AUTH_LOGIN_SUCCESS",
        resource_type="user_session",
        actor_user_id=user.id,
        resource_id=str(session_id),
        ip_address=_client_ip(request),
        details={"mfa_verified": mfa_verified},
    )
    await db.commit()
    await db.refresh(user)

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=settings.access_token_expire_minutes * 60,
        mfa_required=False,
        user=UserProfileResponse.model_validate(user),
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh_tokens(
    payload: RefreshRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    refresh_store: Annotated[RefreshTokenFamilyStore, Depends(get_refresh_store)],
) -> TokenResponse:
    settings = get_settings()
    jwt_mgr = JWTManager(settings)
    claims = jwt_mgr.decode_token(payload.refresh_token, expected_type="refresh")

    user_id_str = claims.get("sub")
    session_id_str = claims.get("sid")
    family_id = claims.get("fam")
    presented_jti = claims.get("jti")
    if not user_id_str or not session_id_str or not family_id or not presented_jti:
        raise AuthenticationError("Malformed refresh token", code="MALFORMED_REFRESH_TOKEN")

    # L-07: malformed subject/session ids are authentication failures, not 500s.
    try:
        user_uuid = uuid.UUID(user_id_str)
        session_uuid = uuid.UUID(session_id_str)
    except (ValueError, TypeError, AttributeError) as exc:
        raise AuthenticationError("Invalid token subject", code="INVALID_SUBJECT") from exc
    user = await db.scalar(select(User).where(User.id == user_uuid))
    session_row = await db.scalar(select(UserSession).where(UserSession.id == session_uuid))

    if user is None or not user.is_active or session_row is None or session_row.revoked_at is not None:
        raise AuthenticationError("Session unavailable", code="SESSION_REVOKED")
    # L-07/M-13: session must belong to the subject and be within its
    # absolute lifetime (30 days from login, regardless of refreshes).
    now = utc_now()
    absolute_cap = to_utc(session_row.created_at) + timedelta(days=SESSION_ABSOLUTE_MAX_DAYS)
    if session_row.user_id != user_uuid or to_utc(session_row.expires_at) <= now or now >= absolute_cap:
        session_row.revoked_at = now
        await db.commit()
        raise AuthenticationError("Session has expired; please sign in again", code="SESSION_EXPIRED")

    new_access, _ = jwt_mgr.create_access_token(
        user_id=str(user.id),
        role=user.role,
        session_id=str(session_row.id),
        mfa_verified=session_row.mfa_verified,
        mfa_verified_at=session_row.mfa_verified_at,
    )
    new_refresh, new_jti = jwt_mgr.create_refresh_token(
        user_id=str(user.id),
        role=user.role,
        session_id=str(session_row.id),
        family_id=family_id,
    )
    ttl_seconds = settings.refresh_token_expire_days * 86400
    rotated_ok = await refresh_store.rotate(
        family_id,
        presented_jti,
        new_jti,
        ttl_seconds,
        fallback_current_jti=session_row.current_jti if session_row.revoked_at is None else None,
    )
    if not rotated_ok or session_row.current_jti != presented_jti:
        session_row.revoked_at = utc_now()
        await refresh_store.revoke_family(family_id, ttl_seconds)
        await record_audit_log(
            db,
            action="AUTH_REFRESH_REUSE_DETECTED",
            resource_type="user_session",
            actor_user_id=user.id,
            resource_id=str(session_row.id),
            ip_address=_client_ip(request),
            details={"family_id": family_id},
        )
        await db.commit()
        raise AuthenticationError("Refresh token reuse detected; session revoked", code="TOKEN_REUSE")

    session_row.current_jti = new_jti
    # M-13: slide expiry deliberately, never past the absolute cap.
    session_row.expires_at = min(now + timedelta(days=settings.refresh_token_expire_days), absolute_cap)
    await db.commit()

    return TokenResponse(
        access_token=new_access,
        refresh_token=new_refresh,
        expires_in=settings.access_token_expire_minutes * 60,
        mfa_required=False,
        user=UserProfileResponse.model_validate(user),
    )


@router.post("/logout")
async def logout(
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    refresh_store: Annotated[RefreshTokenFamilyStore, Depends(get_refresh_store)],
    payload: LogoutRequest | None = None,
) -> dict[str, str]:
    settings = get_settings()
    if payload and payload.refresh_token:
        try:
            claims = JWTManager(settings).decode_token(payload.refresh_token, expected_type="refresh")
            sid = claims.get("sid")
            fam = claims.get("fam")
            if sid:
                session_row = await db.scalar(select(UserSession).where(UserSession.id == uuid.UUID(sid)))
                if session_row and session_row.user_id == current_user.id:
                    session_row.revoked_at = utc_now()
            if fam:
                await refresh_store.revoke_family(fam)
        except AuthenticationError:
            pass
    else:
        sessions = (
            await db.scalars(
                select(UserSession).where(UserSession.user_id == current_user.id, UserSession.revoked_at.is_(None))
            )
        ).all()
        for sess in sessions:
            sess.revoked_at = utc_now()
            await refresh_store.revoke_family(sess.family_id)

    await record_audit_log(
        db,
        action="AUTH_LOGOUT",
        resource_type="user",
        actor_user_id=current_user.id,
        resource_id=str(current_user.id),
        ip_address=_client_ip(request),
    )
    await db.commit()
    return {"status": "logged_out"}


@router.get("/me", response_model=UserProfileResponse)
async def get_me(
    current_user: Annotated[User, Depends(get_current_user)],
) -> UserProfileResponse:
    return UserProfileResponse.model_validate(current_user)


@router.post("/mfa/setup", response_model=MFASetupResponse)
async def setup_mfa(
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    payload: MFASetupRequest | None = None,
) -> MFASetupResponse:
    settings = get_settings()
    vault = CryptoVault(settings.encryption_master_key)
    if current_user.mfa_enabled and current_user.mfa_secret_encrypted:
        current_code = (
            (payload.current_code if payload and payload.current_code else None)
            or request.headers.get("X-MFA-Code")
            or ""
        ).strip()
        if not current_code:
            raise AuthenticationError("Current TOTP code required to rotate MFA secret", code="CURRENT_MFA_REQUIRED")
        existing_data = vault.decrypt_dict(current_user.mfa_secret_encrypted, aad=str(current_user.id))
        rotate_session: UserSession | None = getattr(request.state, "user_session", None)
        await verify_user_totp(
            db,
            current_user,
            existing_data["secret"],
            current_code,
            purpose="step_up",
            session_id=str(rotate_session.id) if rotate_session is not None else None,
        )

    secret = TOTPManager.generate_secret()
    current_user.mfa_secret_encrypted = vault.encrypt_dict({"secret": secret}, aad=str(current_user.id))
    await record_audit_log(
        db,
        action="AUTH_MFA_SETUP_INITIATED",
        resource_type="user",
        actor_user_id=current_user.id,
        resource_id=str(current_user.id),
        ip_address=_client_ip(request),
        details={"rotated": bool(current_user.mfa_enabled)},
    )
    await db.commit()
    uri = TOTPManager.provisioning_uri(secret, current_user.email, settings.mfa_issuer)
    return MFASetupResponse(secret=secret, provisioning_uri=uri)


@router.post("/mfa/verify")
async def verify_and_enable_mfa(
    payload: MFAVerifyRequest,
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, object]:
    settings = get_settings()
    if not current_user.mfa_secret_encrypted:
        raise AuthenticationError("MFA not initialized; run setup first", code="MFA_NOT_INITIALIZED")
    vault = CryptoVault(settings.encryption_master_key)
    secret_data = vault.decrypt_dict(current_user.mfa_secret_encrypted, aad=str(current_user.id))
    # Enrollment confirmation proves possession without consuming the
    # replay counter; the first real authentication consumes it (M-11).
    await verify_user_totp(
        db, current_user, secret_data["secret"], payload.code, purpose="enroll", consume=False
    )
    now = utc_now()
    current_user.mfa_enabled = True
    user_session: UserSession | None = getattr(request.state, "user_session", None)
    new_access: str | None = None
    if user_session is not None:
        user_session.mfa_verified = True
        user_session.mfa_verified_at = now
        new_access, _ = JWTManager(settings).create_access_token(
            user_id=str(current_user.id),
            role=current_user.role,
            session_id=str(user_session.id),
            mfa_verified=True,
            mfa_verified_at=now,
        )
    await record_audit_log(
        db,
        action="AUTH_MFA_ENABLED",
        resource_type="user",
        actor_user_id=current_user.id,
        resource_id=str(current_user.id),
        ip_address=_client_ip(request),
    )
    await db.commit()
    resp: dict[str, object] = {"mfa_enabled": True, "mfa_verified_at": now.isoformat()}
    if new_access:
        resp["access_token"] = new_access
    return resp


@router.post("/mfa/step-up")
async def step_up_mfa(
    payload: MFAVerifyRequest,
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, object]:
    """Verify a fresh TOTP code and mint a step-up access token valid for <= 5 minutes."""
    settings = get_settings()
    if not current_user.mfa_enabled or not current_user.mfa_secret_encrypted:
        raise AuthenticationError("MFA is not enabled on this account", code="MFA_NOT_INITIALIZED")
    vault = CryptoVault(settings.encryption_master_key)
    secret_data = vault.decrypt_dict(current_user.mfa_secret_encrypted, aad=str(current_user.id))
    user_session: UserSession | None = getattr(request.state, "user_session", None)
    if user_session is None:
        raise AuthenticationError("Session missing for step-up", code="SESSION_REVOKED")
    # M-11/M-12: replay-guarded verification; idempotent same-session
    # reuse does not extend step-up freshness.
    consumed_at = await verify_user_totp(
        db,
        current_user,
        secret_data["secret"],
        payload.code,
        purpose="step_up",
        session_id=str(user_session.id),
    )

    now = consumed_at
    user_session.mfa_verified = True
    user_session.mfa_verified_at = now
    access_token, _ = JWTManager(settings).create_access_token(
        user_id=str(current_user.id),
        role=current_user.role,
        session_id=str(user_session.id),
        mfa_verified=True,
        mfa_verified_at=now,
    )
    await record_audit_log(
        db,
        action="AUTH_MFA_STEP_UP",
        resource_type="user_session",
        actor_user_id=current_user.id,
        resource_id=str(user_session.id),
        ip_address=_client_ip(request),
    )
    await db.commit()
    return {
        "verified": True,
        "access_token": access_token,
        "mfa_verified_at": now.isoformat(),
        "expires_in_seconds": settings.mfa_step_up_ttl_seconds,
    }
