from __future__ import annotations

from alembic import command
from alembic.config import Config
from httpx import AsyncClient


async def test_health_readiness_and_security_headers(client: AsyncClient) -> None:
    # Unauthenticated health is minimal liveness only: no trading-mode or
    # recorder reconnaissance detail (Track 4 H2).
    health_res = await client.get("/api/v1/system/health")
    assert health_res.status_code == 200
    body = health_res.json()
    assert body == {"status": "ok"}
    assert health_res.headers["X-Content-Type-Options"] == "nosniff"
    assert health_res.headers["X-Frame-Options"] == "DENY"
    assert "Content-Security-Policy" in health_res.headers
    assert "X-Correlation-ID" in health_res.headers

    healthz_res = await client.get("/api/v1/system/healthz")
    assert healthz_res.status_code == 200
    assert healthz_res.json() == {"status": "ok"}

    ready_res = await client.get("/api/v1/system/readiness")
    assert ready_res.status_code == 200
    assert ready_res.json() == {"ready": True}

    # Detailed payloads require a valid session.
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "health_admin@aioptions.in",
            "username": "health_admin",
            "full_name": "Health Admin",
            "password": "AdminStrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "health_admin", "password": "AdminStrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    detailed = await client.get("/api/v1/system/health", headers=headers)
    assert detailed.status_code == 200
    assert detailed.json()["live_execution_enabled"] is False
    assert "market_session" in detailed.json()
    detailed_ready = await client.get("/api/v1/system/readiness", headers=headers)
    assert detailed_ready.status_code == 200
    assert detailed_ready.json()["database"] == "ok"

    metrics_res = await client.get("/metrics")
    assert metrics_res.status_code == 200
    assert "http_requests_total" in metrics_res.text


async def test_setup_status_reflects_bootstrap_state(client: AsyncClient) -> None:
    # Fresh database: bootstrap is available, no auth required.
    before = await client.get("/api/v1/auth/setup-status")
    assert before.status_code == 200
    assert before.json() == {"initialized": False, "bootstrap_available": True}

    boot_res = await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "admin@aioptions.in",
            "username": "admin_trader",
            "full_name": "Primary Admin",
            "password": "AdminStrongPassword#2026",
        },
    )
    assert boot_res.status_code == 201

    after = await client.get("/api/v1/auth/setup-status")
    assert after.status_code == 200
    assert after.json() == {"initialized": True, "bootstrap_available": False}


async def test_bootstrap_login_refresh_and_rbac_flow(client: AsyncClient) -> None:
    # 1. Bootstrap first ADMIN user
    boot_res = await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "admin@aioptions.in",
            "username": "admin_trader",
            "full_name": "Primary Admin",
            "password": "AdminStrongPassword#2026",
        },
    )
    assert boot_res.status_code == 201
    assert boot_res.json()["role"] == "ADMIN"

    # Second bootstrap must be blocked
    boot_again = await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "attacker@aioptions.in",
            "username": "attacker",
            "full_name": "Attacker",
            "password": "AttackerPassword#2026",
        },
    )
    assert boot_again.status_code == 409

    # 2. Login
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "admin_trader", "password": "AdminStrongPassword#2026"},
    )
    assert login_res.status_code == 200
    tokens = login_res.json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    # 3. Verify /me and non-secret config
    me_res = await client.get("/api/v1/auth/me", headers=headers)
    assert me_res.status_code == 200
    assert me_res.json()["username"] == "admin_trader"

    cfg_res = await client.get("/api/v1/system/configuration", headers=headers)
    assert cfg_res.status_code == 200
    assert cfg_res.json()["initial_capital_inr"] == "50000.00"
    assert "jwt_secret_key" not in cfg_res.json()

    # 4. Refresh rotation and reuse rejection
    refresh_res = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert refresh_res.status_code == 200
    rotated = refresh_res.json()
    assert rotated["refresh_token"] != tokens["refresh_token"]

    reuse_res = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert reuse_res.status_code == 401

    # 4b. Simulate in-memory refresh store reset (backend restart without Redis) and verify valid session recovers
    login_restart = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "admin_trader", "password": "AdminStrongPassword#2026"},
    )
    assert login_restart.status_code == 200
    restart_tokens = login_restart.json()

    from app.auth.dependencies import _fallback_refresh_store

    _fallback_refresh_store._mem_active.clear()
    _fallback_refresh_store._mem_revoked.clear()

    survived_res = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": restart_tokens["refresh_token"]},
    )
    assert survived_res.status_code == 200
    assert survived_res.json()["refresh_token"] != restart_tokens["refresh_token"]

    # Superseded token after restart recovery must still trigger reuse detection -> 401
    replayed_after_restart = await client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": restart_tokens["refresh_token"]},
    )
    assert replayed_after_restart.status_code == 401

    # 5. Re-login is password-only (user MFA fully removed)
    login_res_2 = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "admin@aioptions.in", "password": "AdminStrongPassword#2026"},
    )
    assert login_res_2.status_code == 200
    admin_headers = {"Authorization": f"Bearer {login_res_2.json()['access_token']}"}
    assert "mfa_enabled" not in (await client.get("/api/v1/auth/me", headers=admin_headers)).json()
    assert "mfa_required" not in login_res_2.json()

    # 6. Create VIEWER user and verify RBAC blocks VIEWER from /system/logs
    create_viewer = await client.post(
        "/api/v1/auth/users",
        headers=admin_headers,
        json={
            "email": "viewer@aioptions.in",
            "username": "viewer1",
            "full_name": "Read Only Viewer",
            "password": "ViewerStrongPassword#2026",
            "role": "VIEWER",
        },
    )
    assert create_viewer.status_code == 201

    viewer_login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "viewer1", "password": "ViewerStrongPassword#2026"},
    )
    viewer_headers = {"Authorization": f"Bearer {viewer_login.json()['access_token']}"}
    logs_forbidden = await client.get("/api/v1/system/logs", headers=viewer_headers)
    assert logs_forbidden.status_code == 403

    # Admin can inspect audit logs
    logs_admin = await client.get("/api/v1/system/logs", headers=admin_headers)
    assert logs_admin.status_code == 200
    assert len(logs_admin.json()) >= 2


def test_alembic_upgrade_and_downgrade_on_sqlite(tmp_path) -> None:
    db_path = tmp_path / "alembic_test.db"
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    command.upgrade(alembic_cfg, "head")
    command.downgrade(alembic_cfg, "base")
    command.upgrade(alembic_cfg, "head")


async def test_market_status_controls_and_health_session_payload(client: AsyncClient) -> None:
    from app.core.config import apply_runtime_overrides, get_settings

    orig = get_settings()
    orig_ovr = orig.after_hours_testing_override
    orig_hol = orig.nse_custom_holidays
    try:
        # Unauthenticated health no longer carries the session payload.
        health = await client.get("/api/v1/system/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        await client.post(
            "/api/v1/auth/bootstrap",
            json={
                "email": "mkt_ctrl@aioptions.in",
                "username": "mkt_ctrl_admin",
                "full_name": "Market Controls Admin",
                "password": "AdminStrongPassword#2026",
            },
        )
        login = await client.post(
            "/api/v1/auth/login",
            json={"identifier": "mkt_ctrl_admin", "password": "AdminStrongPassword#2026"},
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        put_res = await client.put(
            "/api/v1/system/market-controls",
            headers=headers,
            json={
                "after_hours_testing_override": True,
                "custom_holidays": ["2026-12-31", "bad-date", "2027-01-01"],
            },
        )
        assert put_res.status_code == 200
        data = put_res.json()
        assert data["after_hours_override"] is True
        assert data["custom_holidays"] == ["2026-12-31", "2027-01-01"]
        assert data["workers_active"] is True

        detailed_health = await client.get("/api/v1/system/health", headers=headers)
        assert detailed_health.status_code == 200
        assert "market_session" in detailed_health.json()
        assert detailed_health.json()["market_session"]["state"] in {
            "OPEN",
            "PRE_OPEN",
            "CLOSED",
            "WEEKEND",
            "HOLIDAY",
        }

        unauth_status = await client.get("/api/v1/system/market-status")
        assert unauth_status.status_code == 401
        status_res = await client.get("/api/v1/system/market-status", headers=headers)
        assert status_res.status_code == 200
        assert status_res.json()["after_hours_override"] is True
    finally:
        apply_runtime_overrides(
            after_hours_testing_override=orig_ovr,
            nse_custom_holidays=orig_hol,
        )


async def test_user_mfa_endpoints_removed_and_password_confirmation_enforced(client: AsyncClient) -> None:
    password = "AdminStrongPassword#2026"
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "nomfa@aioptions.in",
            "username": "nomfa_admin",
            "full_name": "No MFA Admin",
            "password": password,
        },
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "nomfa_admin", "password": password},
    )
    assert login_res.status_code == 200
    headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}

    # All removed user-MFA endpoints must return 404
    for path in (
        "/api/v1/auth/mfa/setup",
        "/api/v1/auth/mfa/verify",
        "/api/v1/auth/mfa/step-up",
        "/api/v1/auth/mfa/disable",
    ):
        res = await client.post(path, headers=headers, json={})
        assert res.status_code == 404, f"Expected 404 for {path}, got {res.status_code}"

    # Creating an ADMIN user requires X-Confirm-Password
    missing_pw = await client.post(
        "/api/v1/auth/users",
        headers=headers,
        json={
            "email": "admin2@aioptions.in",
            "username": "admin2",
            "full_name": "Second Admin",
            "password": "AnotherStrongPassword#2026",
            "role": "ADMIN",
        },
    )
    assert missing_pw.status_code == 403
    assert missing_pw.json()["error"]["code"] == "PASSWORD_CONFIRMATION_REQUIRED"

    wrong_pw = await client.post(
        "/api/v1/auth/users",
        headers={**headers, "X-Confirm-Password": "WrongPassword#999"},
        json={
            "email": "admin2@aioptions.in",
            "username": "admin2",
            "full_name": "Second Admin",
            "password": "AnotherStrongPassword#2026",
            "role": "ADMIN",
        },
    )
    assert wrong_pw.status_code == 403
    assert wrong_pw.json()["error"]["code"] == "INVALID_PASSWORD_CONFIRMATION"

    ok_pw = await client.post(
        "/api/v1/auth/users",
        headers={**headers, "X-Confirm-Password": password},
        json={
            "email": "admin2@aioptions.in",
            "username": "admin2",
            "full_name": "Second Admin",
            "password": "AnotherStrongPassword#2026",
            "role": "ADMIN",
        },
    )
    assert ok_pw.status_code == 201


async def test_cors_preflight_allows_confirm_password_header(client: AsyncClient) -> None:
    preflight = await client.options(
        "/api/v1/risk/limits",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "authorization,content-type,x-confirm-password",
        },
    )
    assert preflight.status_code == 200
    allowed = {
        h.strip().lower()
        for h in preflight.headers.get("access-control-allow-headers", "").split(",")
        if h.strip()
    }
    assert {"authorization", "content-type", "x-confirm-password"}.issubset(allowed)
    assert "x-mfa-code" not in allowed
