from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pyotp
from httpx import AsyncClient

from app.core.time_utils import IST
from app.models.risk import RiskProfile
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput


def _base_input(user_id: uuid.UUID, now_utc: datetime) -> RiskEvaluationInput:
    return RiskEvaluationInput(
        user_id=user_id,
        execution_mode="PAPER",
        underlying_name="NIFTY",
        trading_symbol="NIFTY03DEC2624500CE",
        instrument_active=True,
        is_eligible_fno=True,
        expiry_date=(now_utc.astimezone(IST).date() + timedelta(days=5)),
        lot_size=75,
        freeze_quantity=1800,
        side="BUY",
        is_defined_risk=True,
        is_multi_leg=False,
        entry_price=Decimal("100.00"),
        stop_loss_price=Decimal("97.00"),
        target_price=Decimal("108.00"),
        bid_price=Decimal("99.50"),
        ask_price=Decimal("100.50"),
        live_ltp=Decimal("100.00"),
        quote_ts_utc=now_utc,
        quote_provenance="PAPER",
        available_funds_inr=Decimal("50000.00"),
        required_margin_per_lot_inr=Decimal("7500.00"),
        margin_is_estimated=True,
        estimated_charges_per_lot_inr=Decimal("25.00"),
        now_utc=now_utc,
    )


def _default_profile(user_id: uuid.UUID) -> RiskProfile:
    return RiskProfile(
        user_id=user_id,
        capital_inr=Decimal("1000000.00"),
        # Premium-at-risk sizing (Track 2A H7): 1 lot = 100*75+25 = 7,525,
        # so the baseline budget must exceed that (1% of 1,000,000).
        risk_per_trade_pct=Decimal("1.00"),
        max_risk_per_trade_pct=Decimal("1.00"),
        daily_loss_limit_pct=Decimal("2.00"),
        weekly_loss_limit_pct=Decimal("4.00"),
        max_simultaneous_positions=2,
        consecutive_loss_pause_count=2,
        max_open_exposure_pct=Decimal("40.00"),
        allow_naked_short=False,
        allow_averaging_losers=False,
        max_bid_ask_spread_pct=Decimal("2.50"),
        kill_switch_active=False,
    )


def test_all_15_point_safety_rejections() -> None:
    uid = uuid.uuid4()
    now = datetime(2026, 11, 27, 5, 0, tzinfo=UTC)  # 10:30 IST Friday
    engine = DeterministicRiskEngine()
    profile = _default_profile(uid)

    # 1. Valid baseline passes (premium-at-risk 100*75 + 25 = 7,525 <= 10,000 budget -> 1 lot)
    ok_res = engine.evaluate(profile, _base_input(uid, now))
    assert ok_res.passed is True
    assert ok_res.computed_lots == 1
    assert ok_res.computed_quantity == 75

    # 2. Stale quote rejected
    stale = _base_input(uid, now)
    stale.quote_ts_utc = now - timedelta(seconds=15)
    assert "R03_DATA_FRESHNESS" in engine.evaluate(profile, stale).failed_rules

    # 3. Wide bid-ask spread rejected
    wide = _base_input(uid, now)
    wide.bid_price = Decimal("90.00")
    wide.ask_price = Decimal("110.00")
    assert "R04_BID_ASK_VALID" in engine.evaluate(profile, wide).failed_rules

    # 4. Invalid stop-loss & naked short rejected
    naked = _base_input(uid, now)
    naked.is_defined_risk = False
    naked.stop_loss_price = Decimal("105.00")
    assert "R05_ENTRY_PRICE_AND_RISK_STRUCTURE" in engine.evaluate(profile, naked).failed_rules

    # 5. Insufficient funds rejected
    broke = _base_input(uid, now)
    broke.available_funds_inr = Decimal("1000.00")
    assert "R08_CAPITAL_AVAILABLE" in engine.evaluate(profile, broke).failed_rules

    # 6. Daily loss lockout rejected
    daily_hit = _base_input(uid, now)
    daily_hit.today_realized_pnl_inr = Decimal("-18000.00")
    assert "R10_DAILY_LOSS_LIMIT" in engine.evaluate(profile, daily_hit).failed_rules

    # 7. Duplicate / averaging loser position rejected
    dup = _base_input(uid, now)
    dup.open_symbols = ["NIFTY03DEC2624500CE"]
    assert "R12_EXISTING_POSITIONS" in engine.evaluate(profile, dup).failed_rules

    # 8. Consecutive loss pause (2 losses) rejected
    paused = _base_input(uid, now)
    paused.consecutive_losses = 2
    assert "R13_CONSECUTIVE_LOSS_LIMIT" in engine.evaluate(profile, paused).failed_rules

    # 9. Late expiry-day cutoff rejected (15:00 IST on expiry day)
    exp_now = datetime(2026, 11, 27, 9, 30, tzinfo=UTC)  # 15:00 IST
    exp_req = _base_input(uid, exp_now)
    exp_req.expiry_date = exp_now.astimezone(IST).date()
    assert "R14_EXPIRY_AND_EVENT_RISK" in engine.evaluate(profile, exp_req).failed_rules

    # 10. Live mode blocked when compliance gate is False or margin is estimated
    live_req = _base_input(uid, now)
    live_req.execution_mode = "LIVE_APPROVAL_REQUIRED"
    live_req.compliance_gate_passed = False
    live_res = engine.evaluate(profile, live_req)
    assert "R09_MARGIN_CHECK" in live_res.failed_rules
    assert "R15_BROKER_KILL_SWITCH_COMPLIANCE" in live_res.failed_rules

    # 11. Kill switch active blocks everything
    profile.kill_switch_active = True
    assert "R15_BROKER_KILL_SWITCH_COMPLIANCE" in engine.evaluate(profile, _base_input(uid, now)).failed_rules


async def test_risk_api_limits_confirmation_and_kill_switch(client: AsyncClient) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "risk@aioptions.in",
            "username": "risk_trader",
            "full_name": "Risk Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "risk_trader", "password": "StrongPassword#2026"},
    )
    raw_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    mfa_setup = await client.post("/api/v1/auth/mfa/setup", headers=raw_headers, json={})
    assert mfa_setup.status_code == 200
    mfa_secret = mfa_setup.json()["secret"]
    assert (
        await client.post(
            "/api/v1/auth/mfa/verify",
            headers=raw_headers,
            json={"code": pyotp.TOTP(mfa_secret).now()},
        )
    ).status_code == 200
    mfa_login = await client.post(
        "/api/v1/auth/login",
        json={
            "identifier": "risk_trader",
            "password": "StrongPassword#2026",
            "mfa_code": pyotp.TOTP(mfa_secret).now(),
        },
    )
    assert mfa_login.status_code == 200
    headers = {"Authorization": f"Bearer {mfa_login.json()['access_token']}"}

    limits_res = await client.get("/api/v1/risk/limits", headers=headers)
    assert limits_res.status_code == 200
    limits = limits_res.json()

    # Unconfirmed edit must fail
    unconf = await client.put("/api/v1/risk/limits", headers=headers, json={**limits, "confirmed": False})
    assert unconf.status_code == 422

    # Confirmed tightening applies immediately and writes audit log
    conf = await client.put(
        "/api/v1/risk/limits",
        headers=headers,
        json={**limits, "risk_per_trade_pct": "0.35", "confirmed": True},
    )
    assert conf.status_code == 200
    assert conf.json()["risk_per_trade_pct"].startswith("0.35")

    # Confirmed risk-limit loosening is deferred until next session (active stays 0.35)
    loosen = await client.put(
        "/api/v1/risk/limits",
        headers=headers,
        json={**conf.json(), "risk_per_trade_pct": "0.75", "confirmed": True},
    )
    assert loosen.status_code == 200
    loosen_body = loosen.json()
    assert loosen_body["loosening_deferred"] is True
    assert loosen_body["risk_per_trade_pct"].startswith("0.35")
    assert loosen_body["pending_risk_limits"]["risk_per_trade_pct"] == "0.75"
    assert loosen_body["pending_limits_effective_date"] is not None

    # Kill switch activation and deactivation
    ks_on = await client.post(
        "/api/v1/risk/kill-switch/activate",
        headers=headers,
        json={"reason": "Safety test trigger"},
    )
    assert ks_on.status_code == 200
    assert ks_on.json()["kill_switch_active"] is True

    ks_off = await client.post(
        "/api/v1/risk/kill-switch/deactivate",
        headers=headers,
        json={"reason": "Safety test cleared"},
    )
    assert ks_off.status_code == 200
    assert ks_off.json()["kill_switch_active"] is False
