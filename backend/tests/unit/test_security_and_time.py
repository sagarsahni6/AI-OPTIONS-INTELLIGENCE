from __future__ import annotations

from datetime import UTC, datetime

import fakeredis.aioredis
import pyotp
import pytest
from cryptography.exceptions import InvalidTag

from app.core.config import apply_runtime_overrides, get_settings
from app.core.exceptions import AuthenticationError
from app.core.logging import redact_sensitive_data
from app.core.market_session import get_nse_market_status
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


async def test_refresh_token_family_survives_in_memory_restart_with_db_fallback() -> None:
    store = RefreshTokenFamilyStore(redis_client=None)
    await store.register_family("fam-restart", "jti-1", ttl_seconds=600)

    # Simulate backend restart wiping in-memory active map
    restarted_store = RefreshTokenFamilyStore(redis_client=None)
    # Without DB fallback, unknown family stays rejected
    assert await restarted_store.rotate("fam-restart", "jti-1", "jti-2", ttl_seconds=600) is False

    # With active DB fallback matching presented JTI, a fresh restarted store accepts rotation once
    restarted_store_2 = RefreshTokenFamilyStore(redis_client=None)
    assert (
        await restarted_store_2.rotate(
            "fam-restart",
            "jti-1",
            "jti-2",
            ttl_seconds=600,
            fallback_current_jti="jti-1",
        )
        is True
    )
    # Replaying old jti-1 afterwards still fails and revokes family
    assert (
        await restarted_store_2.rotate(
            "fam-restart",
            "jti-1",
            "jti-3",
            ttl_seconds=600,
            fallback_current_jti="jti-2",
        )
        is False
    )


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


def test_nse_market_session_states_holidays_buffer_and_override() -> None:
    from app.core.time_utils import IST

    orig = get_settings()
    orig_override = orig.after_hours_testing_override
    orig_live = orig.live_execution_enabled
    orig_hol = orig.nse_custom_holidays
    try:
        apply_runtime_overrides(
            after_hours_testing_override=False,
            live_execution_enabled=False,
            nse_custom_holidays="",
        )
        # Regular OPEN (2026-12-08 10:15 IST)
        open_st = get_nse_market_status(datetime(2026, 12, 8, 10, 15, tzinfo=IST))
        assert open_st.state == "OPEN"
        assert open_st.is_open is True
        assert open_st.workers_active is True
        assert open_st.paused_services == []

        # PRE_OPEN (09:05 IST): streaming ready, scanner/auto-trade paused
        pre_st = get_nse_market_status(datetime(2026, 12, 8, 9, 5, tzinfo=IST))
        assert pre_st.state == "PRE_OPEN"
        assert pre_st.is_open is False
        assert pre_st.streaming_active is True
        assert pre_st.scanner_active is False

        # 15:32 IST is still OPEN under Dec 2026 F&O hours (09:15-15:45 IST)
        mid_late_st = get_nse_market_status(datetime(2026, 12, 8, 15, 32, tzinfo=IST))
        assert mid_late_st.state == "OPEN"
        assert mid_late_st.is_open is True

        # Post-close 5m buffer (15:47 IST in 15:45-15:50 window): monitors/streaming flush active, scanner stopped
        buf_st = get_nse_market_status(datetime(2026, 12, 8, 15, 47, tzinfo=IST))
        assert buf_st.state == "CLOSED"
        assert buf_st.is_post_close_buffer is True
        assert buf_st.monitors_active is True
        assert buf_st.streaming_active is True
        assert buf_st.scanner_active is False

        # After 15:35 IST (17:20 IST): all background loops stopped
        closed_st = get_nse_market_status(datetime(2026, 12, 8, 17, 20, tzinfo=IST))
        assert closed_st.state == "CLOSED"
        assert closed_st.workers_active is False
        assert closed_st.monitors_active is False
        assert closed_st.streaming_active is False
        assert "smartwebsocket_v2" in closed_st.paused_services

        # Weekend & built-in Christmas holiday
        wk_st = get_nse_market_status(datetime(2026, 12, 12, 11, 0, tzinfo=IST))
        assert wk_st.state == "WEEKEND" and wk_st.workers_active is False
        hol_st = get_nse_market_status(datetime(2026, 12, 25, 11, 0, tzinfo=IST))
        assert hol_st.state == "HOLIDAY" and hol_st.holiday_name == "Christmas"

        # Custom holiday and after-hours override (blocked when live execution active)
        cust_st = get_nse_market_status(
            datetime(2026, 12, 8, 11, 0, tzinfo=IST),
            custom_holidays=["2026-12-08"],
        )
        assert cust_st.state == "HOLIDAY" and cust_st.workers_active is False

        ovr_st = get_nse_market_status(
            datetime(2026, 12, 8, 17, 20, tzinfo=IST),
            after_hours_override=True,
        )
        assert ovr_st.after_hours_override is True and ovr_st.workers_active is True

        apply_runtime_overrides(live_execution_enabled=True)
        live_ovr = get_nse_market_status(
            datetime(2026, 12, 8, 17, 20, tzinfo=IST),
            after_hours_override=True,
        )
        assert live_ovr.after_hours_override is False and live_ovr.workers_active is False
    finally:
        apply_runtime_overrides(
            after_hours_testing_override=orig_override,
            live_execution_enabled=orig_live,
            nse_custom_holidays=orig_hol,
        )
