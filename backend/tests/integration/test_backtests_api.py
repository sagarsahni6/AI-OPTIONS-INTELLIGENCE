from __future__ import annotations

from httpx import AsyncClient


async def test_backtest_run_persistence_and_metrics_api(client: AsyncClient) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "bt@aioptions.in",
            "username": "bt_trader",
            "full_name": "Backtest Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "bt_trader", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    create_res = await client.post(
        "/api/v1/backtests",
        headers=headers,
        json={
            "strategy_code": "LONG_CALL_MOMENTUM",
            "underlying_name": "NIFTY",
            "start_date": "2026-11-02",
            "end_date": "2026-11-11",
            "initial_capital_inr": "50000.00",
        },
    )
    assert create_res.status_code == 200
    bt_body = create_res.json()
    bt_id = bt_body["id"]
    assert bt_body["status"] == "COMPLETED"
    assert bt_body["data_source"] == "SYNTHETIC_BSM_REPLAY"

    detail_res = await client.get(f"/api/v1/backtests/{bt_id}", headers=headers)
    assert detail_res.status_code == 200
    assert detail_res.json()["reports"]["monte_carlo"]["iterations"] >= 100

    trades_res = await client.get(f"/api/v1/backtests/{bt_id}/trades", headers=headers)
    assert trades_res.status_code == 200
    metrics_res = await client.get(f"/api/v1/backtests/{bt_id}/metrics", headers=headers)
    assert metrics_res.status_code == 200
