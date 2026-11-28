from __future__ import annotations

from datetime import UTC, datetime

import fakeredis.aioredis
import pyotp
import pytest
from cryptography.exceptions import InvalidTag

from app.core.exceptions import AuthenticationError
from app.core.logging import redact_sensitive_data
from app.core.security import (
    CryptoVault,
    JWTManager,
    RefreshTokenFamilyStore,
    TOTPManager,
    hash_password,
    verify_password,
)
from app.core.time_utils import is_nse_market_open, to_ist, to_utc


def test_argon2_password_hashing_and_verification() -> None:
    hashed = hash_password("StrongTr@dingPass2026!")
    assert hashed.startswith("$argon2id$")
    valid, _ = verify_password("StrongTr@dingPass2026!", hashed)
    assert valid is True
    invalid, _ = verify_password("WrongPassword", hashed)
    assert invalid is False


def test_crypto_vault_roundtrip_and_aad_binding() -> None:
    vault = CryptoVault("super_secret_master_key_for_testing_purposes")
    payload = {"api_key": "angel-key", "client_id": "A12345", "totp_secret": "JBSWY3DPEHPK3PXP"}
    ciphertext = vault.encrypt_dict(payload, aad="user-123")
    assert ciphertext.startswith("v1:")
    assert "angel-key" not in ciphertext

    decrypted = vault.decrypt_dict(ciphertext, aad="user-123")
    assert decrypted == payload

    with pytest.raises(InvalidTag):
        vault.decrypt_dict(ciphertext, aad="wrong-user")


def test_totp_generation_and_verification() -> None:
    secret = TOTPManager.generate_secret()
    code = pyotp.TOTP(secret).now()
    assert TOTPManager.verify(secret, code) is True
    assert TOTPManager.verify(secret, "000000") is False or code == "000000"
    assert TOTPManager.verify(secret, "bad") is False


async def test_refresh_token_family_rotation_and_reuse_detection() -> None:
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = RefreshTokenFamilyStore(redis_client=fake_redis)

    await store.register_family("fam-1", "jti-1", ttl_seconds=600)
    assert await store.rotate("fam-1", "jti-1", "jti-2", ttl_seconds=600) is True
    # Replaying old jti-1 must fail AND revoke entire family
    assert await store.rotate("fam-1", "jti-1", "jti-3", ttl_seconds=600) is False
    assert await store.rotate("fam-1", "jti-2", "jti-4", ttl_seconds=600) is False


def test_jwt_access_and_refresh_type_isolation() -> None:
    mgr = JWTManager()
    access, _ = mgr.create_access_token(user_id="u1", role="TRADER", session_id="s1", mfa_verified=True)
    refresh, _ = mgr.create_refresh_token(user_id="u1", role="TRADER", session_id="s1", family_id="f1")

    claims = mgr.decode_token(access, expected_type="access")
    assert claims["sub"] == "u1"
    assert claims["mfa"] is True

    with pytest.raises(AuthenticationError):
        mgr.decode_token(access, expected_type="refresh")
    with pytest.raises(AuthenticationError):
        mgr.decode_token(refresh, expected_type="access")


def test_ist_utc_conversion_and_nse_hours() -> None:
    # 04:00 UTC == 09:30 IST (Friday 2026-11-27 -> Market Open)
    dt_utc = datetime(2026, 11, 27, 4, 0, tzinfo=UTC)
    dt_ist = to_ist(dt_utc)
    assert dt_ist.hour == 9 and dt_ist.minute == 30
    assert to_utc(dt_ist) == dt_utc
    assert is_nse_market_open(dt_utc) is True

    # 10:15 UTC == 15:45 IST -> Market Closed
    after_close_utc = datetime(2026, 11, 27, 10, 15, tzinfo=UTC)
    assert is_nse_market_open(after_close_utc) is False

    # Saturday 09:30 IST -> Market Closed
    weekend_utc = datetime(2026, 11, 28, 4, 0, tzinfo=UTC)
    assert is_nse_market_open(weekend_utc) is False


def test_sensitive_log_redaction() -> None:
    raw = {
        "user": "trader1",
        "password": "secret-password",
        "headers": {"Authorization": "Bearer abc.def", "X-Correlation-ID": "cid-1"},
        "nested": [{"api_key": "nvapi-123"}],
    }
    redacted = redact_sensitive_data(raw)
    assert redacted["password"] == "***REDACTED***"
    assert redacted["headers"]["Authorization"] == "***REDACTED***"
    assert redacted["headers"]["X-Correlation-ID"] == "cid-1"
    assert redacted["nested"][0]["api_key"] == "***REDACTED***"
