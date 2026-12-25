from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import UserRole, get_settings
from app.core.exceptions import AuthenticationError, AuthorizationError
from app.core.logging import user_id_ctx
from app.core.security import JWTManager, RefreshTokenFamilyStore, verify_password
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


async def verify_password_confirmation(
    request: Request,
    current_user: User,
    *,
    inline_password: str | None = None,
) -> None:
    """Require current-account password confirmation via X-Confirm-Password or payload field."""
    password = (inline_password or request.headers.get("X-Confirm-Password") or "").strip()
    if not password:
        raise AuthorizationError(
            "Current password confirmation required (X-Confirm-Password header)",
            code="PASSWORD_CONFIRMATION_REQUIRED",
        )
    valid, _ = verify_password(password, current_user.password_hash)
    if not valid:
        raise AuthorizationError(
            "Invalid password confirmation",
            code="INVALID_PASSWORD_CONFIRMATION",
        )


def require_password_confirmation(*allowed_roles: UserRole) -> Callable[..., Awaitable[User]]:
    """Role guard + current-password confirmation for highest-impact actions."""
    allowed_values = {role.value for role in allowed_roles} if allowed_roles else None

    async def _guard(
        request: Request,
        current_user: Annotated[User, Depends(get_current_user)],
    ) -> User:
        if allowed_values is not None and current_user.role not in allowed_values:
            raise AuthorizationError(f"Role '{current_user.role}' is not permitted for this operation")
        await verify_password_confirmation(request, current_user)
        return current_user

    return _guard
