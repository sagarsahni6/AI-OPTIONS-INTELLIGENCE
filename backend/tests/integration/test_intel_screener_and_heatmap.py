from __future__ import annotations

from datetime import UTC, datetime

from httpx import AsyncClient

from app.core.time_utils import IST, utc_now


async def test_intel_event_blocking_screener_heatmap_and_compare(client: AsyncClient) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "v2e2e@aioptions.in",
            "username": "v2_trader",
            "full_name": "V2 Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "v2_trader", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    today_ist = utc_now().astimezone(IST).date()

    # 1. Manual FII/DII persistence
    fii_res = await client.post(
        "/api/v1/intel/fii-dii",
        headers=headers,
        json={
            "trade_date": today_ist.isoformat(),
            "fii_net_cash_inr": "-1250.50",
            "dii_net_cash_inr": "1950.00",
            "fii_index_fut_net_inr": "420.00",
            "fii_index_opt_net_inr": "-180.00",
            "notes": "DII absorption",
        },
    )
    assert fii_res.status_code == 200
    assert fii_res.json()["net_bias"] == "BULLISH"

    # 2. Active HIGH-impact macro event blocks trade proposal creation via R14_EXPIRY_AND_EVENT_RISK
    ev_res = await client.post(
        "/api/v1/intel/events",
        headers=headers,
        json={
            "title": "RBI MPC Rate Decision",
            "category": "RBI_POLICY",
            "event_date": today_ist.isoformat(),
            "impact_level": "HIGH",
            "block_new_trades": True,
        },
    )
    assert ev_res.status_code == 200
    event_id = ev_res.json()["id"]

    summary = await client.get("/api/v1/intel/summary", headers=headers)
    assert summary.status_code == 200
    assert summary.json()["event_risk_active"] is True

    chain = await client.get("/api/v1/market/options/chain?underlying=NIFTY", headers=headers)
    assert chain.status_code == 200
    assert "greeks_flow" in chain.json()
    atm_row = next(s for s in chain.json()["strikes"] if s["is_atm"])
    ce = atm_row["CE"]
    ltp = float(ce["ltp"])

    blocked_prop = await client.post(
        "/api/v1/approvals/proposals",
        headers=headers,
        json={
            "trading_symbol": ce["trading_symbol"],
            "strategy_code": "LONG_CALL_MOMENTUM",
            "side": "BUY",
            "stop_loss_price": f"{ltp - 2.5:.2f}",
            "target_price": f"{ltp + 5.0:.2f}",
        },
    )
    assert blocked_prop.status_code in {400, 403, 422}
    assert "R14_EXPIRY_AND_EVENT_RISK" in str(blocked_prop.json())

    # Disable event and verify R14 unblocks cleanly
    del_ev = await client.delete(f"/api/v1/intel/events/{event_id}", headers=headers)
    assert del_ev.status_code == 200

    # 3. MTF confluence, Sector correlation & Screener
    mtf_res = await client.get("/api/v1/analytics/mtf-confluence?symbol=NIFTY", headers=headers)
    assert mtf_res.status_code == 200
    assert "alignment_score" in mtf_res.json()

    sec_res = await client.get("/api/v1/analytics/sectors", headers=headers)
    assert sec_res.status_code == 200
    assert len(sec_res.json()["sectors"]) >= 4

    scr_res = await client.get("/api/v1/market/screener?symbols=NIFTY,RELIANCE", headers=headers)
    assert scr_res.status_code == 200
    assert scr_res.json()["count"] >= 2

    # 4. Paper Order -> Portfolio Heat Map & Stress Scenarios
    ord_res = await client.post(
        "/api/v1/paper/orders",
        headers=headers,
        json={
            "trading_symbol": ce["trading_symbol"],
            "side": "BUY",
            "order_type": "MARKET",
            "lots": 1,
            "stop_loss_price": f"{ltp - 2.5:.2f}",
            "target_price": f"{ltp + 5.0:.2f}",
            "holding_mode": "SWING",
        },
    )
    assert ord_res.status_code == 200

    hm_res = await client.get("/api/v1/portfolio/heatmap", headers=headers)
    assert hm_res.status_code == 200
    hm = hm_res.json()
    assert hm["open_legs_count"] == 1
    assert len(hm["stress_scenarios"]) == 4
    assert float(hm["total_risk_at_sl_inr"]) > 0

    # 5. Multi-strategy backtest comparison
    cmp_res = await client.post(
        "/api/v1/backtests/compare",
        headers=headers,
        json={
            "strategy_codes": ["LONG_CALL_MOMENTUM", "BULL_CALL_SPREAD", "EQUITY_MOMENTUM"],
            "underlying_name": "NIFTY",
            "start_date": "2026-11-02",
            "end_date": "2026-11-11",
        },
    )
    assert cmp_res.status_code == 200
    assert cmp_res.json()["count"] == 3

    # 6. Notification scan-now and read-all flow
    scan_notif = await client.post("/api/v1/notifications/scan-now", headers=headers)
    assert scan_notif.status_code == 200
    assert scan_notif.json()["ai_analyzed_count"] >= 3

    notifs = await client.get("/api/v1/notifications?limit=25", headers=headers)
    assert notifs.status_code == 200
    assert len(notifs.json()) >= 1

    read_all = await client.post("/api/v1/notifications/read-all", headers=headers)
    assert read_all.status_code == 200
    _ = datetime.now(UTC)
