"""SMALL_ACCOUNT tier must be reachable through the risk-limits API.

Regression coverage for the accuracy upgrade: the tier preset helpers and
the engine's tier selectivity existed, but no API/UI path could set
``profile_tier``, so a small-capital profile stayed on STANDARD 0.5%/trade
and sized 0 lots. Switching tier must load the server preset, require the
same confirmation/MFA as other raises, defer loosened values to the next
session, apply tier selectivity immediately, and supersede queued
next-session values for preset fields when switching back.
"""

from __future__ import annotations

import pyotp
from httpx import AsyncClient


async def _mfa_headers(client: AsyncClient) -> dict[str, str]:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "tier@aioptions.in",
            "username": "tier_trader",
            "full_name": "Tier Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "tier_trader", "password": "StrongPassword#2026"},
    )
    raw_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    mfa_setup = await client.post("/api/v1/auth/mfa/setup", headers=raw_headers, json={})
    assert mfa_setup.status_code == 200
    mfa_secret = mfa_setup.json()["secret"]
    assert (
        await client.post(
            "/api/v1/auth/mfa/verify",
            headers=raw_headers,
            json={"code": pyotp.TOTP(mfa_secret).now()},
        )
    ).status_code == 200
    mfa_login = await client.post(
        "/api/v1/auth/login",
        json={
            "identifier": "tier_trader",
            "password": "StrongPassword#2026",
            "mfa_code": pyotp.TOTP(mfa_secret).now(),
        },
    )
    assert mfa_login.status_code == 200
    return {"Authorization": f"Bearer {mfa_login.json()['access_token']}"}


async def test_small_account_tier_switch_defers_loosening_and_revert_supersedes(client: AsyncClient) -> None:
    headers = await _mfa_headers(client)

    limits = (await client.get("/api/v1/risk/limits", headers=headers)).json()
    assert limits["profile_tier"] == "STANDARD"
    assert limits["risk_per_trade_pct"].startswith("0.50")

    # Switch to SMALL_ACCOUNT. Client-sent preset numbers are deliberately
    # off-preset (4.99 / 9.99, both in valid ranges) — the server preset
    # must win over them.
    switched = await client.put(
        "/api/v1/risk/limits",
        headers=headers,
        json={
            **limits,
            "profile_tier": "SMALL_ACCOUNT",
            "risk_per_trade_pct": "4.99",
            "daily_loss_limit_pct": "9.99",
            "confirmed": True,
        },
    )
    assert switched.status_code == 200
    body = switched.json()
    assert body["profile_tier"] == "SMALL_ACCOUNT"
    assert body["tier_change"] == {"from": "STANDARD", "to": "SMALL_ACCOUNT"}
    # Loosened preset values (2.00 / 4.00 / 8.00) are deferred, not active.
    assert body["loosening_deferred"] is True
    assert body["risk_per_trade_pct"].startswith("0.50")
    assert body["daily_loss_limit_pct"].startswith("2.00")
    assert body["pending_risk_limits"]["risk_per_trade_pct"] == "2.00"
    assert body["pending_risk_limits"]["daily_loss_limit_pct"] == "4.00"
    assert body["pending_risk_limits"]["weekly_loss_limit_pct"] == "8.00"
    assert body["pending_limits_effective_date"] is not None

    status = (await client.get("/api/v1/risk/status", headers=headers)).json()
    assert status["profile_tier"] == "SMALL_ACCOUNT"

    # Switch back to STANDARD before the deferred values activate: the
    # queued loosening for preset fields must be superseded, not applied
    # under the STANDARD tier next session.
    reverted = await client.put(
        "/api/v1/risk/limits",
        headers=headers,
        json={**body, "profile_tier": "STANDARD", "confirmed": True},
    )
    assert reverted.status_code == 200
    reverted_body = reverted.json()
    # H-16(a): SMALL -> STANDARD removes selectivity, so the tier flag
    # itself is deferred to the next session; tighter STANDARD numerics
    # apply immediately and the queued preset loosening is superseded.
    assert reverted_body["profile_tier"] == "SMALL_ACCOUNT"
    assert reverted_body["tier_change"] == {"from": "SMALL_ACCOUNT", "to": "STANDARD"}
    assert reverted_body["risk_per_trade_pct"].startswith("0.50")
    pending = reverted_body["pending_risk_limits"] or {}
    assert pending.get("profile_tier") == "STANDARD"
    assert "risk_per_trade_pct" not in pending
    assert "daily_loss_limit_pct" not in pending


async def test_invalid_tier_rejected(client: AsyncClient) -> None:
    headers = await _mfa_headers(client)
    limits = (await client.get("/api/v1/risk/limits", headers=headers)).json()
    bad = await client.put(
        "/api/v1/risk/limits",
        headers=headers,
        json={**limits, "profile_tier": "YOLO", "confirmed": True},
    )
    assert bad.status_code == 422
