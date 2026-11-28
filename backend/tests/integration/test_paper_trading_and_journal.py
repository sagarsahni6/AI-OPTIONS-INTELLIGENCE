from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import func, select

from app.models.trading import BrokerOrder, Position


async def test_paper_trading_isolation_execution_exit_and_journal(
    client: AsyncClient,
    db_session,
) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "paper@aioptions.in",
            "username": "paper_trader",
            "full_name": "Paper Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "paper_trader", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # Fetch an active NIFTY option symbol from option chain
    chain = await client.get("/api/v1/market/options/chain?underlying=NIFTY", headers=headers)
    assert chain.status_code == 200
    atm_row = next(s for s in chain.json()["strikes"] if s["is_atm"])
    ce = atm_row["CE"]
    ltp = float(ce["ltp"])

    # Tight stop loss (2.5 pts * 75 lot = 187.5 + 25 charges <= 250 budget -> 1 lot allowed)
    order_res = await client.post(
        "/api/v1/paper/orders",
        headers=headers,
        json={
            "trading_symbol": ce["trading_symbol"],
            "side": "BUY",
            "order_type": "MARKET",
            "lots": 1,
            "stop_loss_price": f"{ltp - 2.5:.2f}",
            "target_price": f"{ltp + 6.0:.2f}",
        },
    )
    assert order_res.status_code == 200
    assert order_res.json()["status"] == "FILLED"
    assert order_res.json()["provenance"] == "PAPER"

    # Strictly isolated: live broker_orders and positions must remain 0
    live_orders = await db_session.scalar(select(func.count()).select_from(BrokerOrder))
    live_positions = await db_session.scalar(select(func.count()).select_from(Position))
    assert live_orders == 0
    assert live_positions == 0

    pos_res = await client.get("/api/v1/paper/positions", headers=headers)
    assert pos_res.status_code == 200
    pos_list = pos_res.json()
    assert len(pos_list) == 1
    pos_id = pos_list[0]["id"]

    # Exit paper position and verify journal + notification
    exit_res = await client.post(f"/api/v1/paper/positions/{pos_id}/exit", headers=headers)
    assert exit_res.status_code == 200
    assert exit_res.json()["status"] == "CLOSED"

    journal_res = await client.get("/api/v1/journal", headers=headers)
    assert journal_res.status_code == 200
    assert len(journal_res.json()) == 1
    assert journal_res.json()[0]["execution_mode"] == "PAPER"

    notif_res = await client.get("/api/v1/notifications", headers=headers)
    assert notif_res.status_code == 200
    assert len(notif_res.json()) >= 1

    reset_res = await client.post("/api/v1/paper/reset", headers=headers)
    assert reset_res.status_code == 200
    assert reset_res.json()["cash_balance_inr"] == "50000.00"
