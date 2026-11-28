from __future__ import annotations

import pyotp
from alembic import command
from alembic.config import Config
from httpx import AsyncClient


async def test_health_readiness_and_security_headers(client: AsyncClient) -> None:
    health_res = await client.get("/api/v1/system/health")
    assert health_res.status_code == 200
    body = health_res.json()
    assert body["status"] == "ok"
    assert body["live_execution_enabled"] is False
    assert health_res.headers["X-Content-Type-Options"] == "nosniff"
    assert health_res.headers["X-Frame-Options"] == "DENY"
    assert "X-Correlation-ID" in health_res.headers

    ready_res = await client.get("/api/v1/system/readiness")
    assert ready_res.status_code == 200
    assert ready_res.json()["database"] == "ok"

    metrics_res = await client.get("/metrics")
    assert metrics_res.status_code == 200
    assert "http_requests_total" in metrics_res.text


async def test_bootstrap_login_refresh_mfa_and_rbac_flow(client: AsyncClient) -> None:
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

    # 5. Re-login and setup MFA
    login_res_2 = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "admin@aioptions.in", "password": "AdminStrongPassword#2026"},
    )
    headers_2 = {"Authorization": f"Bearer {login_res_2.json()['access_token']}"}

    mfa_setup = await client.post("/api/v1/auth/mfa/setup", headers=headers_2)
    assert mfa_setup.status_code == 200
    secret = mfa_setup.json()["secret"]
    totp_code = pyotp.TOTP(secret).now()

    mfa_verify = await client.post(
        "/api/v1/auth/mfa/verify",
        json={"code": totp_code},
        headers=headers_2,
    )
    assert mfa_verify.status_code == 200
    assert mfa_verify.json()["mfa_enabled"] is True

    # Login without MFA code must now fail with MFA_REQUIRED
    no_mfa_login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "admin_trader", "password": "AdminStrongPassword#2026"},
    )
    assert no_mfa_login.status_code == 401
    assert no_mfa_login.json()["error"]["code"] == "MFA_REQUIRED"

    # Login with valid MFA code succeeds
    mfa_login = await client.post(
        "/api/v1/auth/login",
        json={
            "identifier": "admin_trader",
            "password": "AdminStrongPassword#2026",
            "mfa_code": pyotp.TOTP(secret).now(),
        },
    )
    assert mfa_login.status_code == 200

    # 6. Create VIEWER user and verify RBAC blocks VIEWER from /system/logs
    create_viewer = await client.post(
        "/api/v1/auth/users",
        headers=headers_2,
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
    logs_admin = await client.get("/api/v1/system/logs", headers=headers_2)
    assert logs_admin.status_code == 200
    assert len(logs_admin.json()) >= 2


def test_alembic_upgrade_and_downgrade_on_sqlite(tmp_path) -> None:
    db_path = tmp_path / "alembic_test.db"
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    command.upgrade(alembic_cfg, "head")
    command.downgrade(alembic_cfg, "base")
    command.upgrade(alembic_cfg, "head")
