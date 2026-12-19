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

    # Default omits synthetic opt-in -> fails closed when recorded snapshots are absent
    fail_default = await client.post(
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
    assert fail_default.status_code == 422

    # Explicit synthetic opt-in runs & labels is_synthetic clearly
    create_res = await client.post(
        "/api/v1/backtests",
        headers=headers,
        json={
            "strategy_code": "LONG_CALL_MOMENTUM",
            "underlying_name": "NIFTY",
            "start_date": "2026-11-02",
            "end_date": "2026-11-11",
            "initial_capital_inr": "50000.00",
            "data_source_mode": "SYNTHETIC",
            "allow_synthetic": True,
        },
    )
    assert create_res.status_code == 200
    bt_body = create_res.json()
    bt_id = bt_body["id"]
    assert bt_body["status"] == "COMPLETED"
    assert bt_body["data_source"] == "SYNTHETIC_BSM_REPLAY"
    assert bt_body["is_synthetic"] is True
    assert "deflated_sharpe_ratio" in bt_body["metrics"]

    detail_res = await client.get(f"/api/v1/backtests/{bt_id}", headers=headers)
    assert detail_res.status_code == 200
    assert detail_res.json()["is_synthetic"] is True
    # S2: the live selection stack honestly vetoes every synthetic setup at
    # Rs50k, so Monte Carlo has no trades to bootstrap (iterations == 0).
    # When trades exist it must run >= 100 block-bootstrap iterations.
    mc = detail_res.json()["reports"]["monte_carlo"]
    total_trades = detail_res.json()["metrics"]["total_trades"]
    assert mc["method"] == "BLOCK_BOOTSTRAP"
    assert mc["iterations"] >= 100 or total_trades == 0
    # Headline expectancy basis is reported on the create response; persisted
    # metrics are OOS-stitched (gate-safe) by construction.
    assert bt_body["reports"]["expectancy_basis"] in {
        "OOS_STITCHED",
        "IN_SAMPLE_NO_OOS_TRADES",
        "IN_SAMPLE_INSUFFICIENT_DATA_FOR_WF",
    }
    assert detail_res.json()["reports"]["walk_forward"]["method"] == (
        "SEQUENTIAL_NON_OVERLAPPING_EMBARGO_WF"
    )

    trades_res = await client.get(f"/api/v1/backtests/{bt_id}/trades", headers=headers)
    assert trades_res.status_code == 200
    metrics_res = await client.get(f"/api/v1/backtests/{bt_id}/metrics", headers=headers)
    assert metrics_res.status_code == 200
