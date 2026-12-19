from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.mfa_guard import verify_user_totp
from app.core.config import UserRole, get_settings
from app.core.exceptions import AuthenticationError, AuthorizationError
from app.core.logging import user_id_ctx
from app.core.security import CryptoVault, JWTManager, RefreshTokenFamilyStore
from app.core.time_utils import to_utc, utc_now
from app.database.redis_client import get_redis
from app.database.session import get_db_session
from app.models.user import User, UserSession

_bearer_scheme = HTTPBearer(auto_error=False)
_fallback_refresh_store = RefreshTokenFamilyStore(redis_client=None)


async def get_refresh_store() -> RefreshTokenFamilyStore:
    redis = await get_redis()
    if redis is not None:
        return RefreshTokenFamilyStore(redis_client=redis)
    return _fallback_refresh_store


async def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> User:
    token: str | None = None
    if credentials is not None and credentials.scheme.lower() == "bearer":
        token = credentials.credentials
    elif "access_token" in request.cookies:
        token = request.cookies.get("access_token")

    if not token:
        raise AuthenticationError("Missing authentication token", code="MISSING_TOKEN")

    jwt_mgr = JWTManager(get_settings())
    payload = jwt_mgr.decode_token(token, expected_type="access")
    user_id_str = payload.get("sub")
    session_id_str = payload.get("sid")
    if not user_id_str or not session_id_str:
        raise AuthenticationError("Malformed authentication token", code="MALFORMED_TOKEN")

    try:
        user_uuid = uuid.UUID(user_id_str)
        session_uuid = uuid.UUID(session_id_str)
    except ValueError as exc:
        raise AuthenticationError("Invalid token subject", code="INVALID_SUBJECT") from exc

    user = await db.scalar(select(User).where(User.id == user_uuid))
    if user is None or not user.is_active:
        raise AuthenticationError("Account unavailable", code="ACCOUNT_INACTIVE")

    user_session = await db.scalar(select(UserSession).where(UserSession.id == session_uuid))
    if user_session is None or user_session.revoked_at is not None:
        raise AuthenticationError("Session has been revoked", code="SESSION_REVOKED")
    # L-07: the session must belong to the token subject.
    if user_session.user_id != user_uuid:
        raise AuthenticationError("Session does not belong to token subject", code="SESSION_USER_MISMATCH")
    # M-13: absolute session expiry is enforced on every request.
    if to_utc(user_session.expires_at) <= utc_now():
        raise AuthenticationError("Session has expired; please sign in again", code="SESSION_EXPIRED")

    jwt_mfa = bool(payload.get("mfa", False))
    if user.mfa_enabled and (not jwt_mfa or not user_session.mfa_verified):
        raise AuthenticationError("MFA verification required", code="MFA_REQUIRED")

    request.state.jwt_mfa = jwt_mfa
    request.state.jwt_mfa_at = payload.get("mfa_at")
    request.state.user_session = user_session
    request.state.jwt_claims = payload

    user_id_ctx.set(str(user.id))
    return user


def require_roles(*allowed_roles: UserRole) -> Callable[..., Awaitable[User]]:
    allowed_values = {role.value for role in allowed_roles}

    async def _role_guard(
        current_user: Annotated[User, Depends(get_current_user)],
    ) -> User:
        if current_user.role not in allowed_values:
            raise AuthorizationError(f"Role '{current_user.role}' is not permitted for this operation")
        return current_user

    return _role_guard


async def verify_fresh_mfa_step_up(
    request: Request,
    current_user: User,
    db: AsyncSession,
    *,
    inline_code: str | None = None,
) -> None:
    """Enforce fresh TOTP verification (<=5 min) via JWT mfa claim + session timestamp or X-MFA-Code."""
    settings = get_settings()
    if not current_user.mfa_enabled or not current_user.mfa_secret_encrypted:
        raise AuthorizationError(
            "MFA must be enabled and verified before performing this action",
            code="MFA_SETUP_REQUIRED",
        )

    user_session: UserSession | None = getattr(request.state, "user_session", None)
    code = (inline_code or request.headers.get("X-MFA-Code") or "").strip()
    now = utc_now()

    if code:
        vault = CryptoVault(settings.encryption_master_key)
        secret_data = vault.decrypt_dict(current_user.mfa_secret_encrypted, aad=str(current_user.id))
        # M-11/M-12: replay-guarded, lockout-counted verification. The
        # returned consumption time does not extend freshness on
        # idempotent same-session reuse.
        consumed_at = await verify_user_totp(
            db,
            current_user,
            secret_data["secret"],
            code,
            purpose="step_up",
            session_id=str(user_session.id) if user_session is not None else None,
        )
        if user_session is not None:
            user_session.mfa_verified = True
            user_session.mfa_verified_at = consumed_at
            await db.flush()
        request.state.jwt_mfa = True
        request.state.jwt_mfa_at = int(consumed_at.timestamp())
        return

    jwt_mfa = bool(getattr(request.state, "jwt_mfa", False))
    jwt_mfa_at = getattr(request.state, "jwt_mfa_at", None)
    if not jwt_mfa or user_session is None or not user_session.mfa_verified:
        raise AuthorizationError(
            "Fresh MFA step-up required (TOTP <= 5 min)",
            code="MFA_STEP_UP_REQUIRED",
        )

    session_ts = to_utc(user_session.mfa_verified_at) if user_session.mfa_verified_at is not None else None
    jwt_ts: datetime | None = None
    if jwt_mfa_at is not None:
        try:
            jwt_ts = datetime.fromtimestamp(int(jwt_mfa_at), tz=UTC)
        except (TypeError, ValueError):
            jwt_ts = None

    if session_ts is None or jwt_ts is None:
        raise AuthorizationError(
            "Fresh MFA step-up required (missing verification timestamp)",
            code="MFA_STEP_UP_REQUIRED",
        )

    effective_ts = min(session_ts, jwt_ts)
    age_seconds = (now - effective_ts).total_seconds()
    if age_seconds > settings.mfa_step_up_ttl_seconds or age_seconds < -30:
        raise AuthorizationError(
            "MFA step-up expired (>5 min); provide fresh TOTP via /auth/mfa/step-up or X-MFA-Code",
            code="MFA_STEP_UP_EXPIRED",
        )


def require_fresh_mfa(*allowed_roles: UserRole) -> Callable[..., Awaitable[User]]:
    """Role guard + mandatory fresh (<=5 min) TOTP step-up verification."""
    allowed_values = {role.value for role in allowed_roles} if allowed_roles else None

    async def _mfa_guard(
        request: Request,
        current_user: Annotated[User, Depends(get_current_user)],
        db: Annotated[AsyncSession, Depends(get_db_session)],
    ) -> User:
        if allowed_values is not None and current_user.role not in allowed_values:
            raise AuthorizationError(f"Role '{current_user.role}' is not permitted for this operation")
        await verify_fresh_mfa_step_up(request, current_user, db)
        return current_user

    return _mfa_guard
