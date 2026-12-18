"""Regression: concurrent first calls for a brand-new user must not 500.

The dashboard fires heatmap + cockpit + overview together on first load. Both
heatmap and cockpit lazily create the unique-per-user RiskProfile; racing
inserts used to roll back the whole session, expiring ``current_user`` and
surfacing later as ``MissingGreenlet`` (500) on a plain attribute read.
"""

from __future__ import annotations

import asyncio

from httpx import AsyncClient


async def _bootstrap_and_login(client: AsyncClient) -> str:
    resp = await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "race@example.com",
            "username": "race_user",
            "full_name": "Race User",
            "password": "Race-Pass-123!",
        },
    )
    assert resp.status_code == 201, resp.text
    resp = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "race@example.com", "password": "Race-Pass-123!"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


async def test_concurrent_first_calls_for_new_user_do_not_500(client: AsyncClient) -> None:
    token = await _bootstrap_and_login(client)
    headers = {"Authorization": f"Bearer {token}"}
    paths = [
        "/api/v1/portfolio/heatmap",
        "/api/v1/risk/cockpit",
        "/api/v1/dashboard/overview",
        "/api/v1/risk/status",
    ] * 3
    responses = await asyncio.gather(*(client.get(p, headers=headers) for p in paths))
    failures = [(p, r.status_code, r.text[:300]) for p, r in zip(paths, responses, strict=True) if r.status_code != 200]
    assert failures == []
