from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from httpx import AsyncClient
from starlette.testclient import TestClient

from app.core.time_utils import UTC
from app.main import create_app
from app.websocket.hub import ws_hub


async def _auth_headers(client: AsyncClient) -> dict[str, str]:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "trader@aioptions.in",
            "username": "trader_one",
            "full_name": "Trader One",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "trader_one", "password": "StrongPassword#2026"},
    )
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def test_market_indices_watchlist_candles_and_option_chain(client: AsyncClient) -> None:
    headers = await _auth_headers(client)

    sync_res = await client.post("/api/v1/market/instruments/sync", headers=headers)
    assert sync_res.status_code == 200
    assert sync_res.json()["synced_count"] > 20

    indices = await client.get("/api/v1/market/indices", headers=headers)
    assert indices.status_code == 200
    names = {item["underlying_name"] for item in indices.json()}
    assert {"NIFTY", "BANKNIFTY", "FINNIFTY"}.issubset(names)

    watchlist = await client.get("/api/v1/market/watchlist", headers=headers)
    assert watchlist.status_code == 200
    assert len(watchlist.json()) >= 3

    candles = await client.get("/api/v1/market/candles?symbol=NIFTY&timeframe=5m&limit=40", headers=headers)
    assert candles.status_code == 200
    assert len(candles.json()["candles"]) == 40

    chain = await client.get("/api/v1/market/options/chain?underlying=NIFTY", headers=headers)
    assert chain.status_code == 200
    chain_body = chain.json()
    assert chain_body["underlying_name"] == "NIFTY"
    assert len(chain_body["strikes"]) >= 5
    assert chain_body["pcr_oi"] is not None

    overview = await client.get("/api/v1/dashboard/overview", headers=headers)
    assert overview.status_code == 200
    assert overview.json()["total_capital_inr"] == "50000.00"
    assert overview.json()["live_execution_enabled"] is False


async def test_authenticated_websocket_isolation(client: AsyncClient, db_session) -> None:
    headers = await _auth_headers(client)
    token = headers["Authorization"].split(" ", 1)[1]
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.database.session import get_db_session
    from app.models.user import User

    ws_user = await db_session.scalar(select(User).where(User.username == "trader_one"))
    assert ws_user is not None
    own_channel = f"user:{ws_user.id}:orders"
    other_channel = "user:00000000-0000-0000-0000-000000000001:orders"

    app = create_app()
    _factory = async_sessionmaker(bind=db_session.bind, expire_on_commit=False)

    async def _override_db():
        async with _factory() as _s:
            yield _s

    app.dependency_overrides[get_db_session] = _override_db

    with TestClient(app) as tc:
        # Unauthenticated websocket must fail
        try:
            with tc.websocket_connect("/ws/v1/stream"):
                raise AssertionError("Unauthenticated WS should not stay open")
        except Exception:
            pass

        with tc.websocket_connect(f"/ws/v1/stream?token={token}") as ws:
            hello = ws.receive_json()
            assert hello["event_type"] == "CONNECTED"

            ws.send_json(
                {
                    "action": "subscribe",
                    "channels": ["market:quotes", own_channel, other_channel],
                }
            )
            sub_ack = ws.receive_json()
            assert sub_ack["event_type"] == "SUBSCRIBED"
            assert "market:quotes" in sub_ack["accepted"]
            assert own_channel in sub_ack["accepted"]
            # Must block subscribing to another user's private channel
            assert other_channel in sub_ack["rejected"]

            ws.send_json({"action": "ping"})
            pong = ws.receive_json()
            assert pong["event_type"] == "pong"

            ws.send_json({"action": "subscribe_options", "underlying": "NIFTY", "expiry_date": "2026-12-08"})
            opt_ack = ws.receive_json()
            assert opt_ack["event_type"] == "OPTIONS_SUBSCRIBED"
            assert opt_ack["underlying"] == "NIFTY"
            assert ("NIFTY", "2026-12-08") in ws_hub.get_subscribed_option_targets()

            # Decimal + datetime payloads must serialize cleanly without stalling writer_loop
            await ws_hub.broadcast(
                "market:quotes",
                "INDEX_QUOTE",
                {
                    "underlying_name": "NIFTY",
                    "ltp": Decimal("25890.25"),
                    "quote_ts_utc": datetime(2026, 12, 1, 7, 30, tzinfo=UTC),
                },
            )
            pushed = ws.receive_json()
            assert pushed["channel"] == "market:quotes"
            assert pushed["event_type"] == "INDEX_QUOTE"
            assert pushed["payload"]["ltp"] == "25890.25"
