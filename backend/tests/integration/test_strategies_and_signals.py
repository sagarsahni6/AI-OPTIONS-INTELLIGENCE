from __future__ import annotations

from httpx import AsyncClient


async def test_strategy_catalog_generation_and_signals_lifecycle(client: AsyncClient) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "strat@aioptions.in",
            "username": "strat_trader",
            "full_name": "Strategy Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "strat_trader", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    list_res = await client.get("/api/v1/strategies", headers=headers)
    assert list_res.status_code == 200
    strategies = list_res.json()
    assert len(strategies) == 28
    assert any(s.get("strategy_code") == "EXPIRY_GAMMA_BLAST" for s in strategies)

    gen_res = await client.post(
        "/api/v1/strategies/generate",
        headers=headers,
        json={"underlying": "NIFTY", "timeframe": "5m"},
    )
    assert gen_res.status_code == 200
    body = gen_res.json()
    assert len(body["candidates"]) >= 1
    first_cand = body["candidates"][0]
    spec_by_code = {s["strategy_code"]: s for s in strategies}
    assert first_cand["strategy_version"] == spec_by_code[first_cand["strategy_code"]]["active_version"]

    signals_res = await client.get("/api/v1/signals", headers=headers)
    assert signals_res.status_code == 200
    signals = signals_res.json()
    assert len(signals) >= 1

    sig_id = signals[0]["id"]
    val_res = await client.post(f"/api/v1/signals/{sig_id}/validate", headers=headers)
    assert val_res.status_code == 200
    assert val_res.json()["status"] == "VALIDATED"

    dis_res = await client.post(f"/api/v1/signals/{sig_id}/dismiss", headers=headers)
    assert dis_res.status_code == 200
    assert dis_res.json()["status"] == "DISMISSED"

    bt_res = await client.post(
        "/api/v1/strategies/LONG_CALL_MOMENTUM/backtest",
        headers=headers,
        json={"underlying_name": "NIFTY", "data_source_mode": "SYNTHETIC", "allow_synthetic": True},
    )
    assert bt_res.status_code == 200
    bt_body = bt_res.json()
    assert bt_body["strategy_code"] == "LONG_CALL_MOMENTUM"
    assert bt_body["status"] == "COMPLETED"
    assert "metrics" in bt_body
