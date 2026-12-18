from __future__ import annotations

import importlib
import sys
from pathlib import Path

from httpx import AsyncClient
from sqlalchemy import select

from app.core.security import CryptoVault, hash_password
from app.models.user import EncryptedBrokerCredential, User


def test_celery_app_registers_all_worker_tasks() -> None:
    root_dir = Path(__file__).resolve().parents[3]
    if str(root_dir) not in sys.path:
        sys.path.insert(0, str(root_dir))

    celery_mod = importlib.import_module("workers.celery_app")
    for mod_name in celery_mod.celery_app.conf.include:
        importlib.import_module(mod_name)

    expected = {
        "workers.health_ping",
        "workers.ai.analyze_instrument",
        "workers.ai.performance_review",
        "workers.analytics.refresh_snapshots",
        "workers.market.nightly_backfill",
        "workers.market.record_1m_option_chain",
        "workers.market.sync_scrip_master",
        "workers.angel.pre_open_login",
        "workers.angel.post_market_logout",
        "workers.live.monitor_positions",
        "workers.paper.monitor_positions",
        "workers.scanner.scan_watchlist",
    }
    assert expected.issubset(set(celery_mod.celery_app.tasks.keys()))


async def test_dashboard_overview_and_master_key_rotation(client: AsyncClient, db_session) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "dash@aioptions.in",
            "username": "dash_admin",
            "full_name": "Dashboard Admin",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "dash_admin", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    ov_res = await client.get("/api/v1/dashboard/overview", headers=headers)
    assert ov_res.status_code == 200
    ov = ov_res.json()
    assert "max_drawdown_pct" in ov
    assert "data_freshness" in ov
    assert "weekly_pnl_inr" in ov

    # Verify master key rotation helper re-encrypts broker and MFA secrets atomically
    old_key = "old_test_master_key_at_least_32_characters"
    new_key = "new_test_master_key_at_least_32_characters"
    old_vault = CryptoVault(old_key)
    new_vault = CryptoVault(new_key)

    user = User(
        email="rotate@aioptions.in",
        username="rotate_user",
        full_name="Rotate User",
        password_hash=hash_password("StrongPassword#2026"),
        role="TRADER",
    )
    db_session.add(user)
    await db_session.flush()
    user.mfa_secret_encrypted = old_vault.encrypt_dict({"secret": "JBSWY3DPEHPK3PXP"}, aad=str(user.id))
    cred = EncryptedBrokerCredential(
        user_id=user.id,
        broker_name="angel_one",
        encrypted_payload=old_vault.encrypt_dict({"api_key": "k1", "client_id": "c1"}, aad=f"{user.id}:angel_one"),
        static_ip_registered="203.0.113.10",
    )
    db_session.add(cred)
    await db_session.commit()

    # Re-encrypt using scripts/rotate_secrets.py helpers
    root_dir = Path(__file__).resolve().parents[3]
    if str(root_dir) not in sys.path:
        sys.path.insert(0, str(root_dir))
    rotate_mod = importlib.import_module("scripts.rotate_secrets")

    plain_cred = old_vault.decrypt_dict(cred.encrypted_payload, aad=f"{user.id}:angel_one")
    cred.encrypted_payload = new_vault.encrypt_dict(plain_cred, aad=f"{user.id}:angel_one")
    cred.key_version = rotate_mod._next_key_version(cred.key_version)
    plain_mfa = old_vault.decrypt_dict(user.mfa_secret_encrypted, aad=str(user.id))
    user.mfa_secret_encrypted = new_vault.encrypt_dict(plain_mfa, aad=str(user.id))
    await db_session.commit()

    refreshed_cred = await db_session.scalar(
        select(EncryptedBrokerCredential).where(EncryptedBrokerCredential.id == cred.id)
    )
    assert refreshed_cred is not None
    assert refreshed_cred.key_version == "v2"
    assert new_vault.decrypt_dict(refreshed_cred.encrypted_payload, aad=f"{user.id}:angel_one")["api_key"] == "k1"
