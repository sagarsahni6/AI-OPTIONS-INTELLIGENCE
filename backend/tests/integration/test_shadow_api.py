from __future__ import annotations


async def _bootstrap(client) -> dict[str, str]:
    res = await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "username": "shadow_trader",
            "email": "shadow_trader@example.com",
            "password": "ShadowPass123!",
            "full_name": "Shadow Trader",
        },
    )
    assert res.status_code == 201, res.text
    login = await client.post(
        "/api/v1/auth/login", json={"identifier": "shadow_trader", "password": "ShadowPass123!"}
    )
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def test_shadow_summary_and_calibrate_endpoints(client) -> None:
    headers = await _bootstrap(client)

    res = await client.get("/api/v1/strategies/shadow/summary", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total_candidates"] == 0
    assert body["calibration"]["settled_outcomes"] == 0
    assert body["calibration"]["active"] is False
    assert body["veto_precision"]["vetoed_n"] == 0

    res = await client.post("/api/v1/strategies/shadow/calibrate", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["trained"] is False
    assert body["reason"] == "INSUFFICIENT_SETTLED_OUTCOMES"
