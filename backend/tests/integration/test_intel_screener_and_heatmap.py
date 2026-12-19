from __future__ import annotations

from datetime import UTC, datetime

from httpx import AsyncClient

from app.core.time_utils import IST, utc_now


async def test_intel_event_blocking_screener_heatmap_and_compare(client: AsyncClient, db_session) -> None:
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
    from decimal import Decimal

    from sqlalchemy import select

    # Premium-at-risk sizing: fund paper capital so 1 lot fits.
    from app.models.paper import PaperAccount
    from app.models.user import User
    from app.risk.kill_switch import get_or_create_risk_profile

    _fund_user = await db_session.scalar(select(User).where(User.username == "v2_trader"))
    _fund_profile = await get_or_create_risk_profile(db_session, _fund_user.id)
    _fund_profile.capital_inr = Decimal("2000000.00")
    _fund_profile.risk_per_trade_pct = Decimal("1.00")
    _fund_profile.max_risk_per_trade_pct = Decimal("1.00")
    _fund_profile.intraday_risk_pct = Decimal("1.00")
    _fund_acc = await db_session.scalar(select(PaperAccount).where(PaperAccount.user_id == _fund_user.id))
    if _fund_acc is None:
        _fund_acc = PaperAccount(user_id=_fund_user.id)
        db_session.add(_fund_acc)
    _fund_acc.initial_capital_inr = Decimal("2000000.00")
    _fund_acc.cash_balance_inr = Decimal("2000000.00")
    await db_session.commit()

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

    # 5. Multi-strategy backtest comparison (explicit synthetic opt-in)
    cmp_res = await client.post(
        "/api/v1/backtests/compare",
        headers=headers,
        json={
            "strategy_codes": ["LONG_CALL_MOMENTUM", "BULL_CALL_SPREAD", "EQUITY_MOMENTUM"],
            "underlying_name": "NIFTY",
            "start_date": "2026-11-02",
            "end_date": "2026-11-11",
            "data_source_mode": "SYNTHETIC",
            "allow_synthetic": True,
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


async def test_nse_fii_dii_auto_sync_and_manual_override_preservation(
    client: AsyncClient,
    db_session,
) -> None:
    import json
    from datetime import date
    from decimal import Decimal

    import httpx

    from app.intel.service import sync_nse_fii_dii

    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "nse_auto@aioptions.in",
            "username": "nse_auto",
            "full_name": "NSE Auto User",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "nse_auto", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    def nse_handler(request: httpx.Request) -> httpx.Response:
        if "fiidiiTradeReact" in str(request.url):
            return httpx.Response(
                200,
                content=json.dumps(
                    [
                        {
                            "buyValue": "30565.22",
                            "category": "DII",
                            "date": "08-Dec-2026",
                            "netValue": "14879.4",
                            "sellValue": "15685.82",
                        },
                        {
                            "buyValue": "18907.62",
                            "category": "FII/FPI",
                            "date": "08-Dec-2026",
                            "netValue": "-10230.39",
                            "sellValue": "29138.01",
                        },
                    ]
                ).encode("utf-8"),
            )
        if "fao_participant_oi_08122026.csv" in str(request.url):
            csv_body = (
                '"Participant wise Open Interest in Equity Derivatives as on Dec 08, 2026"\n'
                "Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short,"
                "Option Index Call Long,Option Index Put Long,Option Index Call Short,Option Index Put Short\n"
                "FII,45046,131534,3514719,2562148,508221,679632,545489,428531\n"
            )
            return httpx.Response(200, text=csv_body)
        return httpx.Response(404)

    transport = httpx.MockTransport(nse_handler)
    sync_out = await sync_nse_fii_dii(db_session, overwrite_manual=False, transport=transport)
    assert sync_out["synced"] is True
    assert sync_out["updated"] is True
    assert sync_out["trade_date"] == "2026-12-08"
    assert Decimal(sync_out["fii_net_cash_inr"]) == Decimal("-10230.39")
    assert Decimal(sync_out["dii_net_cash_inr"]) == Decimal("14879.40")
    assert sync_out["net_bias"] == "BULLISH"
    assert sync_out["participant_oi"]["fii_idx_fut_net_contracts"] == -86488
    assert "NSE Auto-Sync" in sync_out["notes"]

    # Manual override should be preserved when background overwrite_manual=False runs
    man = await client.post(
        "/api/v1/intel/fii-dii",
        headers=headers,
        json={
            "trade_date": date(2026, 12, 8).isoformat(),
            "fii_net_cash_inr": "-3500.00",
            "dii_net_cash_inr": "1200.00",
            "fii_index_fut_net_inr": "-400.00",
            "notes": "Custom trader figure",
        },
    )
    assert man.status_code == 200
    assert man.json()["source"] == "MANUAL"

    bg_skip = await sync_nse_fii_dii(db_session, overwrite_manual=False, transport=transport)
    assert bg_skip["synced"] is True
    assert bg_skip["updated"] is False
    assert bg_skip["skipped_manual_override"] is True
    assert Decimal(bg_skip["fii_net_cash_inr"]) == Decimal("-3500.00")

    # Forced sync replaces manual entry with official NSE numbers
    forced = await sync_nse_fii_dii(db_session, overwrite_manual=True, transport=transport)
    assert forced["updated"] is True
    assert Decimal(forced["fii_net_cash_inr"]) == Decimal("-10230.39")
    rows = await client.get("/api/v1/intel/fii-dii", headers=headers)
    assert rows.status_code == 200
    assert rows.json()[0]["source"] == "NSE_AUTO"
