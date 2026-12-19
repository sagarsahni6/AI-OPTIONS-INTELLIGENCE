"""Phase C backend unlocks: shadow candidates/validation, positions enrichment,
square-off-all, orders WS, scanner votes, condor adjustment block, feasibility.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pyotp
from sqlalchemy import select

from app.ai.orchestration.pipeline import MultiAgentOrchestrator
from app.ai.schemas.analysis import AgentOutputEnvelope
from app.api.v1.approvals import _adjustment_block
from app.greeks.bsm import bsm_price_and_greeks
from app.models.market import Instrument, OptionChainSnapshot
from app.models.paper import PaperAccount, PaperPosition
from app.models.risk import RiskProfile
from app.models.shadow import ShadowCandidate
from app.models.strategy import StrategyTemplate, StrategyVersion
from app.models.trading import Position, TradeProposal, TradeSignal
from app.models.user import User
from app.notifications.scanner import _votes_from_result
from app.shadow.service import compute_validation_block
from app.websocket import hub as ws_hub_module

PASSWORD = "PhaseCPass123!"


async def _bootstrap(client, username: str) -> dict[str, str]:
    res = await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "username": username,
            "email": f"{username}@example.com",
            "password": PASSWORD,
            "full_name": "Phase C Trader",
        },
    )
    assert res.status_code == 201, res.text
    login = await client.post("/api/v1/auth/login", json={"identifier": username, "password": PASSWORD})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _mfa_headers(client, username: str) -> tuple[dict[str, str], str]:
    headers = await _bootstrap(client, username)
    setup = await client.post("/api/v1/auth/mfa/setup", headers=headers, json={})
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]
    verify = await client.post(
        "/api/v1/auth/mfa/verify", headers=headers, json={"code": pyotp.TOTP(secret).now()}
    )
    assert verify.status_code == 200, verify.text
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": username, "password": PASSWORD, "mfa_code": pyotp.TOTP(secret).now()},
    )
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}, secret


async def _user_id(db_session, username: str) -> uuid.UUID:
    user = await db_session.scalar(select(User).where(User.username == username))
    assert user is not None
    return user.id


def _shadow_row(**overrides) -> ShadowCandidate:
    base = {
        "candidate_ref": f"ref-{uuid.uuid4().hex[:8]}",
        "source": "PAPER",
        "underlying_name": "NIFTY",
        "strategy_code": "IRON_CONDOR",
        "market_regime": "SIDEWAYS_RANGE",
        "direction": "NEUTRAL",
        "decision": "TAKEN",
        "executed": False,
        "veto_reasons": [],
        "entry_rule_failures": [],
        "expected_value_inr": Decimal("120.50"),
        "prob_of_profit_pct": Decimal("62.00"),
        "max_loss_per_lot_inr": Decimal("2300.00"),
        "max_profit_per_lot_inr": Decimal("900.00"),
        "reward_to_risk": Decimal("0.3913"),
        "suggested_lots": 1,
        "capital_inr": Decimal("50000.00"),
        "spot_price": Decimal("24500.00"),
        "features": {},
        "legs": [],
        "entry_ts": datetime(2026, 12, 21, 4, 0, tzinfo=UTC),
        "status": "OPEN",
        "settlement_marks": {},
        "mark_path": [],
    }
    base.update(overrides)
    return ShadowCandidate(**base)


async def test_shadow_candidates_filters_pagination_and_scoping(client, db_session) -> None:
    headers = await _bootstrap(client, "shadow_c_trader")
    uid = await _user_id(db_session, "shadow_c_trader")
    other_uid = uuid.uuid4()
    base_ts = datetime(2026, 12, 21, 4, 0, tzinfo=UTC)
    rows = [
        _shadow_row(user_id=uid, entry_ts=base_ts, decision="TAKEN", status="SETTLED",
                    net_pnl_inr=Decimal("450.00"), r_multiple=Decimal("0.1957"),
                    exit_ts=base_ts + timedelta(hours=2), executed=True),
        _shadow_row(user_id=uid, entry_ts=base_ts + timedelta(hours=1), decision="VETOED",
                    veto_reasons=["COST_COVERAGE_TOO_LOW"], strategy_code="BULL_PUT_SPREAD"),
        _shadow_row(user_id=None, entry_ts=base_ts + timedelta(hours=2), decision="WAIT",
                    underlying_name="BANKNIFTY"),
        _shadow_row(user_id=other_uid, entry_ts=base_ts + timedelta(hours=3), decision="TAKEN"),
    ]
    db_session.add_all(rows)
    await db_session.commit()

    res = await client.get("/api/v1/strategies/shadow/candidates", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] == 3  # other user's row excluded
    assert body["limit"] == 50 and body["offset"] == 0
    assert [i["decision"] for i in body["items"]] == ["WAIT", "VETOED", "TAKEN"]  # entry_ts desc
    settled = body["items"][2]
    assert settled["net_pnl_inr"] == "450.00"
    assert settled["r_multiple"] == "0.1957"
    assert settled["expected_value_inr"] == "120.50"
    assert settled["executed"] is True

    res = await client.get("/api/v1/strategies/shadow/candidates?decision=VETOED", headers=headers)
    assert res.json()["total"] == 1
    assert res.json()["items"][0]["veto_reasons"] == ["COST_COVERAGE_TOO_LOW"]

    res = await client.get(
        "/api/v1/strategies/shadow/candidates?strategy_code=bull_put_spread&status=OPEN", headers=headers
    )
    assert res.json()["total"] == 1

    res = await client.get("/api/v1/strategies/shadow/candidates?underlying=BANKNIFTY", headers=headers)
    assert res.json()["total"] == 1
    assert res.json()["items"][0]["underlying_name"] == "BANKNIFTY"

    res = await client.get("/api/v1/strategies/shadow/candidates?limit=2&offset=2", headers=headers)
    body = res.json()
    assert body["total"] == 3 and len(body["items"]) == 1 and body["items"][0]["decision"] == "TAKEN"


def test_validation_block_gates_math() -> None:
    day1 = datetime(2026, 12, 21, 4, 0, tzinfo=UTC)  # 09:30 IST
    day2 = datetime(2026, 12, 22, 4, 0, tzinfo=UTC)
    rows = [
        _shadow_row(status="SETTLED", executed=True, entry_ts=day1, exit_ts=day1 + timedelta(hours=2),
                    r_multiple=Decimal("1.0"), net_pnl_inr=Decimal("1000.00")),
        _shadow_row(status="SETTLED", executed=True, entry_ts=day1, exit_ts=day1 + timedelta(hours=3),
                    r_multiple=Decimal("-2.0"), net_pnl_inr=Decimal("-2000.00")),
        _shadow_row(status="SETTLED", executed=True, entry_ts=day2, exit_ts=day2 + timedelta(hours=2),
                    r_multiple=Decimal("0.5"), net_pnl_inr=Decimal("500.00")),
        # Settled but never executed: not a paper trade; its day (day2) is
        # already a paper day via the executed row above.
        _shadow_row(status="SETTLED", executed=False, decision="VETOED", entry_ts=day2,
                    exit_ts=day2 + timedelta(hours=1), r_multiple=Decimal("-1.0"),
                    net_pnl_inr=Decimal("-800.00")),
    ]
    # H4: expectancy/DD come from TradeJournal realized PnL joined on
    # candidate_ref; R = journal PnL / (max_loss 2300 x 1 lot).
    journal = {
        rows[0].candidate_ref: (Decimal("1000.00"), rows[0].exit_ts),
        rows[1].candidate_ref: (Decimal("-2000.00"), rows[1].exit_ts),
        rows[2].candidate_ref: (Decimal("500.00"), rows[2].exit_ts),
    }
    block = compute_validation_block(rows, journal_pnl_by_candidate_ref=journal)
    assert block["shadow_days"] == 2
    assert block["settled_trades"] == 3
    assert block["journal_linked_trades"] == 3
    assert block["settled_total"] == 4
    assert block["net_expectancy_r"] == -0.0725
    assert block["net_expectancy_inr"] == -166.67
    assert block["max_drawdown_r"] == 0.8696
    # Equity proxy: 50000 -> 51000 -> 49000 -> 49500; worst DD 2000/51000.
    assert block["max_drawdown_pct"] == 3.9216
    assert block["gates"]["days"] == {"current": 2, "required": 42, "met": False}
    assert block["gates"]["trades"] == {"current": 3, "required": 50, "met": False}
    assert block["gates"]["expectancy_positive"] is False
    assert block["gates"]["drawdown_ok"] is True
    assert block["all_gates_met"] is False


def test_validation_block_fails_closed_without_capital_base() -> None:
    day1 = datetime(2026, 12, 21, 4, 0, tzinfo=UTC)
    rows = [
        _shadow_row(status="SETTLED", executed=True, entry_ts=day1, exit_ts=day1 + timedelta(hours=1),
                    r_multiple=Decimal("1.0"), net_pnl_inr=Decimal("100.00"), capital_inr=None),
    ]
    block = compute_validation_block(rows)
    assert block["max_drawdown_pct"] is None
    assert block["gates"]["drawdown_ok"] is False
    assert block["drawdown_note"] is not None
    empty = compute_validation_block([])
    assert empty["net_expectancy_r"] is None
    assert empty["all_gates_met"] is False


async def test_shadow_summary_includes_validation(client, db_session) -> None:
    headers = await _bootstrap(client, "shadow_val_trader")
    uid = await _user_id(db_session, "shadow_val_trader")
    day1 = datetime(2026, 12, 21, 4, 0, tzinfo=UTC)
    db_session.add(
        _shadow_row(user_id=uid, status="SETTLED", executed=True, entry_ts=day1,
                    exit_ts=day1 + timedelta(hours=1), r_multiple=Decimal("0.5"),
                    net_pnl_inr=Decimal("250.00"))
    )
    await db_session.commit()
    res = await client.get("/api/v1/strategies/shadow/summary", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total_candidates"] == 1
    assert body["validation"]["settled_trades"] == 1
    assert body["validation"]["gates"]["trades"]["required"] == 50


async def _seed_paper_positions(db_session, uid: uuid.UUID, count: int = 2) -> list[PaperPosition]:
    account = await db_session.scalar(select(PaperAccount).where(PaperAccount.user_id == uid))
    if account is None:
        account = PaperAccount(user_id=uid)
        db_session.add(account)
        await db_session.flush()
    positions = []
    for i in range(count):
        pos = PaperPosition(
            paper_account_id=account.id,
            underlying_name="NIFTY",
            strategy_code="IRON_CONDOR",
            exchange="NFO",
            holding_mode="INTRADAY",
            trading_symbol=f"NIFTY26DEC2450{i}CE",
            symbol_token=f"tok-{i}",
            expiry_date=date(2026, 12, 29),
            side="BUY",
            quantity=25,
            lot_size=25,
            average_entry_price=Decimal("100.00"),
            current_price=Decimal("110.00"),
            stop_loss_price=Decimal("70.00"),
            target_price=Decimal("150.00"),
            reserved_margin_inr=Decimal("2500.00"),
            unrealized_pnl_inr=Decimal("250.00"),
            status="OPEN",
        )
        db_session.add(pos)
        positions.append(pos)
    await db_session.commit()
    return positions


async def test_square_off_preview_and_paper_happy_path(client, db_session) -> None:
    headers, secret = await _mfa_headers(client, "squareoff_trader")
    uid = await _user_id(db_session, "squareoff_trader")
    positions = await _seed_paper_positions(db_session, uid, count=2)

    preview = await client.get("/api/v1/trading/square-off-all/preview", headers=headers)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["count"] == 2
    assert body["total_unrealized_pnl_inr"] == "500.00"
    assert body["snapshot_hash"]
    assert all(p["holding_mode"] == "PAPER" for p in body["positions"])

    # confirm=false is rejected before any exit.
    res = await client.post(
        "/api/v1/trading/square-off-all",
        headers=headers,
        json={"snapshot_hash": body["snapshot_hash"], "mfa_code": pyotp.TOTP(secret).now(), "confirm": False},
    )
    assert res.status_code == 422, res.text

    res = await client.post(
        "/api/v1/trading/square-off-all",
        headers=headers,
        json={"snapshot_hash": body["snapshot_hash"], "mfa_code": pyotp.TOTP(secret).now(), "confirm": True},
    )
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["exited_count"] == 2
    assert out["failed_count"] == 0
    assert {r["status"] for r in out["results"]} == {"EXITED"}

    position_ids = [p.id for p in positions]
    db_session.expire_all()
    for pid in position_ids:
        refreshed = await db_session.get(PaperPosition, pid)
        assert refreshed is not None and refreshed.status == "CLOSED"

    # Same hash again: positions changed -> 409, zero further exits.
    res = await client.post(
        "/api/v1/trading/square-off-all",
        headers=headers,
        json={"snapshot_hash": body["snapshot_hash"], "mfa_code": pyotp.TOTP(secret).now(), "confirm": True},
    )
    assert res.status_code == 409, res.text


async def test_square_off_mfa_required(client, db_session) -> None:
    # MFA required: plain (non-MFA) user is rejected.
    plain_headers = await _bootstrap(client, "squareoff_plain")
    plain_uid = await _user_id(db_session, "squareoff_plain")
    await _seed_paper_positions(db_session, plain_uid, count=1)
    preview = await client.get("/api/v1/trading/square-off-all/preview", headers=plain_headers)
    assert preview.status_code == 200, preview.text
    res = await client.post(
        "/api/v1/trading/square-off-all",
        headers=plain_headers,
        json={"snapshot_hash": preview.json()["snapshot_hash"], "confirm": True},
    )
    assert res.status_code == 403, res.text
    assert res.json()["error"]["code"] == "MFA_SETUP_REQUIRED"


async def test_square_off_hash_mismatch_zero_exits(client, db_session) -> None:
    # Hash mismatch: preview, then mutate state, then POST -> 409 + zero exits.
    headers, secret = await _mfa_headers(client, "squareoff_stale")
    uid = await _user_id(db_session, "squareoff_stale")
    positions = await _seed_paper_positions(db_session, uid, count=1)
    preview = await client.get("/api/v1/trading/square-off-all/preview", headers=headers)
    snapshot_hash = preview.json()["snapshot_hash"]
    positions[0].quantity = 50
    await db_session.commit()
    res = await client.post(
        "/api/v1/trading/square-off-all",
        headers=headers,
        json={"snapshot_hash": snapshot_hash, "mfa_code": pyotp.TOTP(secret).now(), "confirm": True},
    )
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "SNAPSHOT_HASH_MISMATCH"
    stale_id = positions[0].id
    db_session.expire_all()
    refreshed = await db_session.get(PaperPosition, stale_id)
    assert refreshed is not None and refreshed.status == "OPEN"


async def test_square_off_partial_failure_reporting(client, db_session, monkeypatch) -> None:
    headers, secret = await _mfa_headers(client, "squareoff_partial")
    uid = await _user_id(db_session, "squareoff_partial")
    positions = await _seed_paper_positions(db_session, uid, count=2)
    failing_id = positions[0].id

    from app.paper_trading.engine import PaperTradingEngine

    original_exit = PaperTradingEngine.exit_position

    async def _flaky_exit(self, db, *, user_id, position_id, **kwargs):
        if position_id == failing_id:
            raise RuntimeError("simulated paper exit failure")
        return await original_exit(self, db, user_id=user_id, position_id=position_id, **kwargs)

    monkeypatch.setattr(PaperTradingEngine, "exit_position", _flaky_exit)

    preview = await client.get("/api/v1/trading/square-off-all/preview", headers=headers)
    res = await client.post(
        "/api/v1/trading/square-off-all",
        headers=headers,
        json={
            "snapshot_hash": preview.json()["snapshot_hash"],
            "mfa_code": pyotp.TOTP(secret).now(),
            "confirm": True,
        },
    )
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["exited_count"] == 1
    assert out["failed_count"] == 1
    by_id = {r["position_id"]: r for r in out["results"]}
    assert by_id[str(failing_id)]["status"] == "FAILED"
    assert "simulated paper exit failure" in by_id[str(failing_id)]["detail"]
    survivor_id = positions[1].id
    db_session.expire_all()
    survivor = await db_session.get(PaperPosition, survivor_id)
    assert survivor is not None and survivor.status == "CLOSED"
    failed = await db_session.get(PaperPosition, failing_id)
    assert failed is not None and failed.status == "OPEN"


async def test_positions_enrichment_null_safety_and_greeks(client, db_session) -> None:
    headers = await _bootstrap(client, "positions_c_trader")
    uid = await _user_id(db_session, "positions_c_trader")

    # Position without instrument/spot: enrichment fields present but null.
    bare = Position(
        user_id=uid,
        underlying_name="NIFTY",
        strategy_code="LONG_CALL_MOMENTUM",
        trading_symbol="NIFTY26DEC24500CE",
        symbol_token="missing-token",
        side="BUY",
        quantity=25,
        average_entry_price=Decimal("100.00"),
        current_price=Decimal("110.00"),
        stop_loss_price=Decimal("70.00"),
        target_price=Decimal("150.00"),
        status="OPEN",
    )
    db_session.add(bare)

    # Position with instrument + recorded spot: Greeks/IV computed from a
    # BSM-consistent market price so IV genuinely solves.
    expiry = date.today() + timedelta(days=14)
    theo, *_ = bsm_price_and_greeks(
        spot=24500.0, strike=24500.0, t_years=14 / 365.0, volatility=0.12, option_type="CE"
    )
    inst = Instrument(
        exchange="NFO",
        token="tok-ce-24500",
        trading_symbol="NIFTY07JAN24500CE",
        underlying_name="NIFTY",
        instrument_type="OPTIDX",
        option_type="CE",
        expiry_date=expiry,
        strike_price=Decimal("24500.00"),
        lot_size=25,
        is_active=True,
    )
    db_session.add(inst)
    await db_session.flush()
    db_session.add(
        OptionChainSnapshot(
            snapshot_ts=datetime(2026, 12, 24, 4, 0, tzinfo=UTC),
            underlying_instrument_id=inst.id,
            underlying_name="NIFTY",
            expiry_date=expiry,
            spot_price=Decimal("24500.00"),
            atm_strike=Decimal("24500.00"),
            chain_payload={},
        )
    )
    enriched = Position(
        user_id=uid,
        underlying_name="NIFTY",
        strategy_code="LONG_CALL_MOMENTUM",
        trading_symbol="NIFTY07JAN24500CE",
        symbol_token="tok-ce-24500",
        side="BUY",
        quantity=25,
        average_entry_price=Decimal("100.00"),
        current_price=Decimal(str(round(theo, 2))),
        stop_loss_price=Decimal("70.00"),
        target_price=Decimal("150.00"),
        status="OPEN",
    )
    db_session.add(enriched)
    await db_session.commit()

    res = await client.get("/api/v1/trading/positions", headers=headers)
    assert res.status_code == 200, res.text
    by_id = {p["id"]: p for p in res.json()}
    bare_out = by_id[str(bare.id)]
    assert bare_out["expiry_date"] is None
    assert bare_out["delta"] is None and bare_out["iv_pct"] is None
    assert bare_out["margin_inr"] == "2500.00"  # long premium paid

    rich_out = by_id[str(enriched.id)]
    assert rich_out["expiry_date"] == expiry.isoformat()
    assert rich_out["delta"] is not None and rich_out["delta"] > 0
    assert rich_out["theta"] is not None and rich_out["theta"] < 0
    assert rich_out["iv_pct"] is not None and 8.0 < rich_out["iv_pct"] < 16.0


async def test_feasibility_shape_and_budget_math(client, db_session) -> None:
    headers = await _bootstrap(client, "feasibility_trader")
    uid = await _user_id(db_session, "feasibility_trader")

    # Chain + instrument inputs for planning estimates.
    inst = Instrument(
        exchange="NFO",
        token="tok-nifty-idx",
        trading_symbol="NIFTY",
        underlying_name="NIFTY",
        instrument_type="OPTIDX",
        option_type="CE",
        expiry_date=date(2027, 1, 7),
        strike_price=Decimal("24500.00"),
        lot_size=25,
        is_active=True,
    )
    db_session.add(inst)
    await db_session.flush()
    db_session.add(
        OptionChainSnapshot(
            snapshot_ts=datetime(2026, 12, 24, 4, 0, tzinfo=UTC),
            underlying_instrument_id=inst.id,
            underlying_name="NIFTY",
            expiry_date=date(2027, 1, 7),
            spot_price=Decimal("24500.00"),
            atm_strike=Decimal("24500.00"),
            chain_payload={
                "atm_iv": 12.0,
                "strikes": [{"strike_price": "24450"}, {"strike_price": "24500"}, {"strike_price": "24550"}],
            },
        )
    )
    # Observed engine max loss for IRON_CONDOR via a recorded signal.
    tpl = StrategyTemplate(
        strategy_code="IRON_CONDOR", name="Iron Condor", category="DEFINED_RISK_SELLING",
        trading_style="INTRADAY", is_defined_risk=True, is_enabled=True, description="test",
    )
    db_session.add(tpl)
    await db_session.flush()
    ver = StrategyVersion(template_id=tpl.id, version="1.0.0", is_active=True)
    db_session.add(ver)
    await db_session.flush()
    db_session.add(
        TradeSignal(
            strategy_version_id=ver.id,
            underlying_name="NIFTY",
            direction="NEUTRAL",
            status="NEW",
            quality_score=Decimal("70.00"),
            data_timestamp=datetime(2026, 12, 24, 4, 0, tzinfo=UTC),
            signal_payload={"strategy_code": "IRON_CONDOR", "max_loss_per_lot_inr": "800.00"},
        )
    )
    # Capital/risk: 200k at 2% -> 4000 budget.
    profile = await db_session.scalar(select(RiskProfile).where(RiskProfile.user_id == uid))
    if profile is None:
        profile = RiskProfile(user_id=uid)
        db_session.add(profile)
    profile.capital_inr = Decimal("200000.00")
    profile.risk_per_trade_pct = Decimal("2.00")
    profile.max_risk_per_trade_pct = Decimal("2.00")
    await db_session.commit()

    res = await client.get("/api/v1/risk/feasibility", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["capital_inr"] == "200000.00"
    assert body["risk_budget_inr"] == "4000.00"
    assert float(body["max_risk_per_trade_pct"]) == 2.0
    items = {i["strategy_code"]: i for i in body["items"]}
    assert len(items) >= 20

    condor = items["IRON_CONDOR"]
    assert condor["estimate_basis"] == "observed_engine_max_loss"
    assert condor["min_lot_max_loss_inr"] == "800.00"
    assert condor["feasible_lots"] == 5
    assert condor["feasible"] is True

    spread = items["BULL_PUT_SPREAD"]
    assert spread["estimate_basis"] == "width_upper_bound_estimate"
    assert spread["min_lot_max_loss_inr"] == "2500.00"  # 2x50pt x 25 lot
    assert spread["feasible_lots"] == 1

    futures = items["FUTURES_MOMENTUM"]
    assert futures["min_lot_max_loss_inr"] is None
    assert futures["feasible"] is False
    assert "estimate unavailable" in futures["reason"]


async def test_feasibility_small_account_25k_routing(client, db_session) -> None:
    headers = await _bootstrap(client, "feasibility_small")
    uid = await _user_id(db_session, "feasibility_small")
    profile = await db_session.scalar(select(RiskProfile).where(RiskProfile.user_id == uid))
    if profile is None:
        profile = RiskProfile(user_id=uid)
        db_session.add(profile)
    profile.capital_inr = Decimal("25000.00")
    profile.profile_tier = "SMALL_ACCOUNT"
    profile.risk_per_trade_pct = Decimal("2.00")
    profile.max_risk_per_trade_pct = Decimal("2.00")
    await db_session.commit()
    res = await client.get("/api/v1/risk/feasibility", headers=headers)
    assert res.status_code == 200, res.text
    items = {i["strategy_code"]: i for i in res.json()["items"]}
    assert items["IRON_CONDOR"]["feasible"] is False
    assert "SMALL_ACCOUNT routing" in items["IRON_CONDOR"]["reason"]
    assert items["IRON_CONDOR"]["feasible_lots"] == 0


async def test_orders_ws_publish_contract(monkeypatch) -> None:
    captured: list[tuple[str, str, dict]] = []

    async def _fake_publish(channel, event_type, payload):
        captured.append((channel, event_type, payload))

    monkeypatch.setattr(ws_hub_module, "publish_ws_event", _fake_publish)
    user_id = uuid.uuid4()
    order_id = uuid.uuid4()
    await ws_hub_module.publish_order_update(
        user_id, order_id=order_id, status="SUBMITTED", trading_symbol="NIFTY26DEC24500CE"
    )
    assert len(captured) == 1
    channel, event_type, payload = captured[0]
    assert channel == f"user:{user_id}:orders"
    assert event_type == "ORDER_UPDATE"
    assert payload["type"] == "order_update"
    assert payload["order_id"] == str(order_id)
    assert payload["status"] == "SUBMITTED"
    assert payload["trading_symbol"] == "NIFTY26DEC24500CE"
    assert payload["updated_at"]

    async def _boom(channel, event_type, payload):
        raise RuntimeError("ws down")

    monkeypatch.setattr(ws_hub_module, "publish_ws_event", _boom)
    # Best-effort: publishing failures never raise into trading paths.
    await ws_hub_module.publish_order_update(
        user_id, order_id=order_id, status="FILLED", trading_symbol="NIFTY26DEC24500CE"
    )


def test_agent_votes_serialization() -> None:
    envelopes = {
        "technical": AgentOutputEnvelope(
            agent_key="technical", summary="Trend is bullish above VWAP.", bias="BULLISH", confidence=80
        ),
        "risk": AgentOutputEnvelope(
            agent_key="risk", summary="Risk checks pass with caution.", bias="NEUTRAL", confidence=60
        ),
        "options_chain": AgentOutputEnvelope(
            agent_key="options_chain", summary="Put writing dominates the chain.", bias="BEARISH", confidence=55
        ),
    }
    votes = MultiAgentOrchestrator.build_agent_votes(envelopes)
    by_key = {v["agent_key"]: v for v in votes}
    assert by_key["technical"] == {
        "agent_key": "technical",
        "recommendation": "BULLISH",
        "confidence": 80,
        "score": 80.0,
        "recommended_strategy_code": None,
        "panel_bloc": False,
    }
    assert by_key["options_chain"]["score"] == -55.0
    assert by_key["risk"]["score"] == 0.0

    # Scanner fallback derives votes from raw agent_outputs payloads.
    derived, effective = _votes_from_result(
        {
            "agent_outputs": {"technical": {"bias": "BULLISH", "confidence": 70}},
            "consensus": {"effective_independent_votes": 2.5},
        }
    )
    assert derived[0]["agent_key"] == "technical" and derived[0]["score"] == 70.0
    assert effective == 2.5


def _proposal(snapshot: dict) -> TradeProposal:
    return TradeProposal(
        user_id=uuid.uuid4(),
        strategy_version_id=uuid.uuid4(),
        execution_mode="PAPER",
        underlying_name="NIFTY",
        trading_symbol="NIFTY26DEC24500CE",
        expiry_date=date(2026, 12, 29),
        strike_price=Decimal("24500.00"),
        option_type="CE",
        side="BUY",
        quantity=25,
        order_type="LIMIT",
        proposed_entry_price=Decimal("100.00"),
        stop_loss_price=Decimal("70.00"),
        target_price=Decimal("150.00"),
        max_loss_inr=Decimal("750.00"),
        estimated_margin_inr=Decimal("2500.00"),
        reward_to_risk=Decimal("1.50"),
        legs_payload=[],
        analysis_snapshot=snapshot,
        data_timestamp=datetime(2026, 12, 24, 4, 0, tzinfo=UTC),
        expires_at=datetime(2026, 12, 24, 5, 0, tzinfo=UTC),
        binding_hash="hash",
        status="PROPOSED",
    )


def test_adjustment_block_serialization() -> None:
    stored = {
        "rule": "ROLL_TESTED_SIDE",
        "basket_id": "b-1",
        "tested_strike": "24600.00",
        "tested_option_type": "CE",
        "short_delta": 0.31,
        "roll_credit_inr": "450.00",
        "original_credit_inr": "1800.00",
        "max_loss_before_inr": "3200.00",
        "max_loss_after_inr": "2900.00",
        "rolls_used": 0,
        "max_rolls": 1,
        "new_strikes": ["24700.00", "24800.00"],
    }
    assert _adjustment_block(_proposal({"adjustment": stored})) == stored

    legacy = _adjustment_block(
        _proposal({"adjustment_rule": "ROLL_TESTED_SIDE", "source_basket_id": "b-2", "trigger_reason": "X"})
    )
    assert legacy is not None
    assert legacy["basket_id"] == "b-2"
    assert legacy["tested_strike"] is None
    assert legacy["max_rolls"] == 1

    assert _adjustment_block(_proposal({"strategy_code": "IRON_CONDOR"})) is None
