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
from app.core.security import JWTManager, RefreshTokenFamilyStore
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
