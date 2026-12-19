"""M-11/M-12: TOTP replay guard + per-account failed-MFA lockout.

Replay semantics (RFC 6238 section 5.2, adapted to this app's step-up flow):
- A counter older than the last consumed counter is always rejected.
- Reusing the last consumed counter is rejected for logins and whenever the
  presenting session differs from the session that consumed it
  (cross-session replay of an observed code).
- Same-session step-up/inline reuse of the current counter is accepted
  idempotently but does NOT extend freshness: the returned ``consumed_at``
  is the original consumption time, so a replay gains no extra step-up
  validity. Enrollment confirmation (``consume=False``) proves possession
  without consuming the counter; the first real authentication consumes it.

Failed-code attempts increment a per-account counter; reaching
``MAX_MFA_FAILURES`` locks MFA verification for ``MFA_LOCKOUT_SECONDS``.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AuthenticationError
from app.core.security import TOTPManager
from app.core.time_utils import to_utc, utc_now
from app.models.user import User

MAX_MFA_FAILURES = 5
MFA_LOCKOUT_SECONDS = 15 * 60


async def _record_failure(db: AsyncSession, user: User) -> None:
    user.mfa_failed_attempts = int(user.mfa_failed_attempts or 0) + 1
    if user.mfa_failed_attempts >= MAX_MFA_FAILURES:
        user.mfa_locked_until = utc_now() + timedelta(seconds=MFA_LOCKOUT_SECONDS)
        user.mfa_failed_attempts = 0
    await db.commit()


async def verify_user_totp(
    db: AsyncSession,
    user: User,
    secret: str,
    code: str,
    *,
    purpose: str,
    session_id: str | None = None,
    consume: bool = True,
) -> datetime:
    """Verify a TOTP code with replay + lockout enforcement.

    Returns the consumption timestamp to use as ``mfa_verified_at``
    (original consumption time for idempotent same-session reuse).
    Raises AuthenticationError on lockout, invalid code, or replay.
    """
    now = utc_now()
    locked_until = to_utc(user.mfa_locked_until) if user.mfa_locked_until is not None else None
    if locked_until is not None and locked_until > now:
        raise AuthenticationError(
            "MFA verification is temporarily locked after repeated failures",
            code="MFA_LOCKED",
        )

    counter = TOTPManager.verify_with_counter(secret, code)
    if counter is None:
        await _record_failure(db, user)
        raise AuthenticationError("Invalid MFA verification code", code="INVALID_MFA_CODE")

    last_counter = user.mfa_last_counter
    if consume and last_counter is not None:
        if counter < int(last_counter):
            raise AuthenticationError("MFA code has already been used", code="MFA_CODE_REPLAYED")
        if counter == int(last_counter):
            same_session = (
                session_id is not None
                and user.mfa_last_session_id is not None
                and str(session_id) == str(user.mfa_last_session_id)
            )
            if purpose == "login" or not same_session:
                raise AuthenticationError("MFA code has already been used", code="MFA_CODE_REPLAYED")
            # Idempotent same-session reuse: accept without extending freshness.
            consumed_at = to_utc(user.mfa_last_counter_at) if user.mfa_last_counter_at else now
            return consumed_at

    user.mfa_failed_attempts = 0
    user.mfa_locked_until = None
    if consume:
        user.mfa_last_counter = counter
        user.mfa_last_session_id = str(session_id) if session_id is not None else user.mfa_last_session_id
        user.mfa_last_counter_at = now
    await db.flush()
    return now
