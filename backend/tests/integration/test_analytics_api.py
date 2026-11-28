from __future__ import annotations

from httpx import AsyncClient


async def test_analytics_endpoints_end_to_end(client: AsyncClient) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "quant@aioptions.in",
            "username": "quant_trader",
            "full_name": "Quant Tester",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "quant_trader", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    ind = await client.get("/api/v1/analytics/indicators?symbol=NIFTY&timeframe=5m&limit=80", headers=headers)
    assert ind.status_code == 200
    ind_body = ind.json()
    assert ind_body["candle_count"] == 80
    assert ind_body["ema_9"] is not None
    assert ind_body["vwap"] is not None
    assert ind_body["rsi_14"] is not None

    greeks = await client.get("/api/v1/analytics/greeks?underlying=NIFTY", headers=headers)
    assert greeks.status_code == 200
    assert greeks.json()["pricing_model"] == "BSM_EUROPEAN"
    assert len(greeks.json()["strikes"]) >= 5

    vol = await client.get("/api/v1/analytics/volatility?underlying=NIFTY", headers=headers)
    assert vol.status_code == 200
    assert vol.json()["iv_history_status"] == "INSUFFICIENT_HISTORY"
    assert vol.json()["hv_20_pct"] is not None

    regime = await client.get("/api/v1/analytics/market-regime?symbol=NIFTY&timeframe=5m", headers=headers)
    assert regime.status_code == 200
    assert regime.json()["regime"] in {
        "BULLISH_TREND",
        "BEARISH_TREND",
        "SIDEWAYS_RANGE",
        "HIGH_VOLATILITY",
    }

    liq = await client.get("/api/v1/analytics/liquidity?symbol=NIFTY", headers=headers)
    assert liq.status_code == 200
    assert float(liq.json()["liquidity_score"]) > 50.0
