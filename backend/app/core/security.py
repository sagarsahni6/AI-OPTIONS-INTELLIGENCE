from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import time
from datetime import datetime, timedelta
from typing import Any

import jwt
import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import Settings, get_settings
from app.core.exceptions import AuthenticationError
from app.core.time_utils import utc_now

_password_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(password: str, password_hash: str) -> tuple[bool, bool]:
    """Return (is_valid, needs_rehash)."""
    try:
        valid = _password_hasher.verify(password_hash, password)
        return valid, _password_hasher.check_needs_rehash(password_hash)
    except (VerifyMismatchError, InvalidHashError):
        return False, False


class CryptoVault:
    """AES-256-GCM authenticated encryption for broker credentials at rest."""

    def __init__(self, master_key: str) -> None:
        self._key = hashlib.sha256(master_key.encode("utf-8")).digest()
        self._aesgcm = AESGCM(self._key)

    def encrypt_dict(self, payload: dict[str, Any], aad: str = "") -> str:
        nonce = os.urandom(12)
        plaintext = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        ciphertext = self._aesgcm.encrypt(nonce, plaintext, aad.encode("utf-8") if aad else None)
        blob = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
        return f"v1:{blob}"

    def decrypt_dict(self, token: str, aad: str = "") -> dict[str, Any]:
        if not token.startswith("v1:"):
            raise ValueError("Unsupported ciphertext version")
        raw = base64.urlsafe_b64decode(token[3:].encode("ascii"))
        nonce, ciphertext = raw[:12], raw[12:]
        plaintext = self._aesgcm.decrypt(nonce, ciphertext, aad.encode("utf-8") if aad else None)
        data = json.loads(plaintext.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Decrypted payload is not a JSON object")
        return data


class TOTPManager:
    @staticmethod
    def generate_secret() -> str:
        return pyotp.random_base32()

    @staticmethod
    def provisioning_uri(secret: str, account_name: str, issuer: str) -> str:
        return pyotp.TOTP(secret).provisioning_uri(name=account_name, issuer_name=issuer)

    @staticmethod
    def verify(secret: str, code: str, valid_window: int = 1) -> bool:
        clean_code = code.strip().replace(" ", "")
        if not clean_code.isdigit() or len(clean_code) != 6:
            return False
        return bool(pyotp.TOTP(secret).verify(clean_code, valid_window=valid_window))

    @staticmethod
    def verify_with_counter(secret: str, code: str, valid_window: int = 1) -> int | None:
        """M-11: return the matched RFC 6238 time-step counter, or None.

        Callers persist the counter per user and reject replays
        (counter regression, login replay, cross-session replay).
        """
        clean_code = code.strip().replace(" ", "")
        if not clean_code.isdigit() or len(clean_code) != 6:
            return None
        totp = pyotp.TOTP(secret)
        now_counter = int(time.time()) // int(totp.interval)
        for offset in range(-valid_window, valid_window + 1):
            candidate_counter = now_counter + offset
            expected = totp.at(candidate_counter * int(totp.interval))
            if secrets.compare_digest(expected, clean_code):
                return candidate_counter
        return None


class JWTManager:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def create_access_token(
        self,
        *,
        user_id: str,
        role: str,
        session_id: str,
        mfa_verified: bool = False,
        mfa_verified_at: datetime | None = None,
    ) -> tuple[str, str]:
        now = utc_now()
        jti = secrets.token_urlsafe(16)
        mfa_ts = int((mfa_verified_at or now).timestamp()) if mfa_verified else None
        payload = {
            "sub": user_id,
            "role": role,
            "sid": session_id,
            "mfa": mfa_verified,
            "mfa_at": mfa_ts,
            "typ": "access",
            "jti": jti,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=self.settings.access_token_expire_minutes)).timestamp()),
        }
        token = jwt.encode(payload, self.settings.jwt_secret_key, algorithm=self.settings.jwt_algorithm)
        return token, jti

    def create_refresh_token(
        self,
        *,
        user_id: str,
        role: str,
        session_id: str,
        family_id: str,
    ) -> tuple[str, str]:
        now = utc_now()
        jti = secrets.token_urlsafe(24)
        payload = {
            "sub": user_id,
            "role": role,
            "sid": session_id,
            "fam": family_id,
            "typ": "refresh",
            "jti": jti,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(days=self.settings.refresh_token_expire_days)).timestamp()),
        }
        token = jwt.encode(payload, self.settings.jwt_secret_key, algorithm=self.settings.jwt_algorithm)
        return token, jti

    def decode_token(self, token: str, expected_type: str) -> dict[str, Any]:
        try:
            payload = jwt.decode(
                token,
                self.settings.jwt_secret_key,
                algorithms=[self.settings.jwt_algorithm],
                options={"require": ["sub", "exp", "iat", "jti", "typ"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthenticationError("Token expired", code="TOKEN_EXPIRED") from exc
        except jwt.PyJWTError as exc:
            raise AuthenticationError("Invalid token", code="INVALID_TOKEN") from exc
        if payload.get("typ") != expected_type:
            raise AuthenticationError("Invalid token type", code="INVALID_TOKEN_TYPE")
        return payload


class RefreshTokenFamilyStore:
    """Tracks active refresh JTIs by family to detect reuse and revoke compromised chains."""

    def __init__(self, redis_client: Any | None = None) -> None:
        self._redis = redis_client
        self._mem_active: dict[str, str] = {}
        self._mem_revoked: set[str] = set()
        self._mem_locks: dict[int, asyncio.Lock] = {}

    def _get_mem_lock(self) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        lock = self._mem_locks.get(loop_id)
        if lock is None:
            lock = asyncio.Lock()
            self._mem_locks[loop_id] = lock
        return lock

    async def register_family(self, family_id: str, jti: str, ttl_seconds: int) -> None:
        if self._redis is not None:
            await self._redis.set(f"auth:fam:{family_id}", jti, ex=ttl_seconds)
            await self._redis.delete(f"auth:fam_revoked:{family_id}")
        else:
            async with self._get_mem_lock():
                self._mem_revoked.discard(family_id)
                self._mem_active[family_id] = jti

    async def rotate(
        self,
        family_id: str,
        presented_jti: str,
        new_jti: str,
        ttl_seconds: int,
        *,
        fallback_current_jti: str | None = None,
    ) -> bool:
        """Rotate active JTI. Returns False and revokes entire family if reuse detected."""
        if self._redis is not None:
            if await self._redis.get(f"auth:fam_revoked:{family_id}"):
                return False
            current = await self._redis.get(f"auth:fam:{family_id}")
            if current is None and fallback_current_jti is not None:
                current = fallback_current_jti
            if current is None or current != presented_jti:
                await self.revoke_family(family_id, ttl_seconds)
                return False
            await self._redis.set(f"auth:fam:{family_id}", new_jti, ex=ttl_seconds)
            return True

        async with self._get_mem_lock():
            if family_id in self._mem_revoked:
                return False
            current = self._mem_active.get(family_id)
            if current is None and fallback_current_jti is not None:
                # Re-seed in-memory active state after process restart using persisted UserSession.current_jti.
                current = fallback_current_jti
            if current is None or current != presented_jti:
                self._mem_active.pop(family_id, None)
                self._mem_revoked.add(family_id)
                return False
            self._mem_active[family_id] = new_jti
            return True

    async def revoke_family(self, family_id: str, ttl_seconds: int = 86400 * 7) -> None:
        if self._redis is not None:
            await self._redis.delete(f"auth:fam:{family_id}")
            await self._redis.set(f"auth:fam_revoked:{family_id}", "1", ex=ttl_seconds)
        else:
            async with self._get_mem_lock():
                self._mem_active.pop(family_id, None)
                self._mem_revoked.add(family_id)


class SlidingWindowRateLimiter:
    def __init__(self, redis_client: Any | None = None) -> None:
        self._redis = redis_client
        self._mem_buckets: dict[str, list[float]] = {}

    async def is_allowed(self, key: str, limit: int, window_seconds: int = 60) -> bool:
        now = time.time()
        if self._redis is not None:
            redis_key = f"rl:{key}"
            pipe = self._redis.pipeline()
            pipe.zremrangebyscore(redis_key, 0, now - window_seconds)
            pipe.zcard(redis_key)
            results = await pipe.execute()
            count = int(results[1])
            if count >= limit:
                return False
            add_pipe = self._redis.pipeline()
            add_pipe.zadd(redis_key, {f"{now}:{secrets.token_hex(4)}": now})
            add_pipe.expire(redis_key, window_seconds)
            await add_pipe.execute()
            return True

        bucket = [ts for ts in self._mem_buckets.get(key, []) if ts > now - window_seconds]
        if len(bucket) >= limit:
            self._mem_buckets[key] = bucket
            return False
        bucket.append(now)
        self._mem_buckets[key] = bucket
        return True
