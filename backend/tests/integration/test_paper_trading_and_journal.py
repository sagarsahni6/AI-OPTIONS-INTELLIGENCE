from __future__ import annotations

from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy import func, select

from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.core.exceptions import BrokerError
from app.models.trading import BrokerOrder, Position
from app.models.user import User
from app.paper_trading.engine import PaperTradingEngine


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

    # Premium-at-risk sizing: fund paper capital so 1 lot fits.
    from app.models.paper import PaperAccount
    from app.risk.kill_switch import get_or_create_risk_profile

    _fund_user = await db_session.scalar(select(User).where(User.username == "paper_trader"))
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
    assert reset_res.json()["cash_balance_inr"] == "2000000.00"


async def test_paper_live_overlay_falls_back_when_broker_raises_403(
    client: AsyncClient,
    db_session,
) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "paper403@aioptions.in",
            "username": "paper_403_trader",
            "full_name": "Paper 403 Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "paper_403_trader", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # Premium-at-risk sizing: fund paper capital so 1 lot fits.
    from app.models.paper import PaperAccount
    from app.risk.kill_switch import get_or_create_risk_profile

    _fund_user = await db_session.scalar(select(User).where(User.username == "paper_403_trader"))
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

    chain = await client.get("/api/v1/market/options/chain?underlying=NIFTY", headers=headers)
    assert chain.status_code == 200
    atm_row = next(s for s in chain.json()["strikes"] if s["is_atm"])
    ce = atm_row["CE"]
    ltp = float(ce["ltp"])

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

    class FailingQuoteBroker(MockBrokerAdapter):
        adapter_name = "angel_one"

        async def get_quotes_batch(self, items):
            raise BrokerError("SmartAPI HTTP 403", code="HTTP_403")

        async def get_quote(self, exchange: str, token: str, trading_symbol: str):
            raise BrokerError("SmartAPI HTTP 403", code="HTTP_403")

    user = await db_session.scalar(select(User).where(User.username == "paper_403_trader"))
    assert user is not None
    engine = PaperTradingEngine(FailingQuoteBroker())
    overlay = await engine.get_open_positions_live_overlay(db_session, user.id)
    assert len(overlay) == 1
    fallback_ltp, fallback_mtm = next(iter(overlay.values()))
    assert fallback_ltp > Decimal("0")
    assert isinstance(fallback_mtm, Decimal)
