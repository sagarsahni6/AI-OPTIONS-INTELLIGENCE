"""Integration tests for the Advanced POP Strategy Generator API.

The option chain is a synthetic fixture (NIFTY spot 25562.55, strikes
25050-25950) whose short-strike zone trades rich versus the smooth
reported-IV surface, so defined-risk credit structures carry genuine
positive managed EV after costs. Realized vol is seeded well below IV via
1D candles. Everything runs against the mock broker from conftest.
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerQuote
from app.brokers.factory import get_broker_adapter
from app.core.config import DataProvenance
from app.core.time_utils import IST, utc_now
from app.generator.service import explain_candidate
from app.market_data.ingestion.service import MarketDataService
from app.models.generator import GeneratorRun
from app.models.market import Instrument, MarketCandle
from app.models.shadow import ShadowCandidate
from app.models.strategy import StrategyCandidate
from app.models.trading import TradeProposal
from app.models.user import User
from app.risk.kill_switch import get_or_create_risk_profile

SPOT = Decimal("25562.55")
LOT_SIZE = 65
GENERATE_BODY = {
    "underlying": "NIFTY",
    "pop_target_pct": 30,
    "profit_target_pct": 1,
    "max_loss_pct": 3,
    "capital_inr": 1000000,
    "source": "LIVE",
}


def _next_tuesday(today: date) -> date:
    days = (1 - today.weekday()) % 7
    if days < 1:
        days += 7
    return today + timedelta(days=days)


def _bsm(spot: float, strike: float, t_years: float, vol: float, opt: str, rate: float = 0.068) -> float:
    if t_years <= 0 or vol <= 0:
        return max(0.0, spot - strike) if opt == "CE" else max(0.0, strike - spot)
    sq = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * vol * vol) * t_years) / (vol * sq)
    d2 = d1 - vol * sq

    def nd(x: float) -> float:
        return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

    disc = math.exp(-rate * t_years)
    if opt == "CE":
        return max(0.0, spot * nd(d1) - strike * disc * nd(d2))
    return max(0.0, strike * disc * (1 - nd(d2)) - spot * (1 - nd(d1)))


def _build_chain(age_seconds: int = 0) -> dict:
    now = utc_now() - timedelta(seconds=age_seconds)
    expiry = _next_tuesday(utc_now().astimezone(IST).date())
    expiry_dt = datetime.combine(expiry, time(15, 30), tzinfo=IST).astimezone(UTC)
    t_years = max((expiry_dt - now).total_seconds(), 3600) / (365.0 * 24 * 3600)
    exp_label = expiry.strftime("%d%b%y").upper()
    rows = []
    for strike in range(25050, 26000, 50):
        dist = abs(strike - float(SPOT))
        iv = 15.0 + 4.0 * min(1.0, dist / 500.0)
        # Short-strike zone (~250 pts away) trades rich vs the smooth
        # reported-IV surface; far wings trade fair.
        rich_w = math.exp(-(((dist - 250.0) / 180.0) ** 2))
        row: dict = {"strike_price": str(strike), "is_atm": strike == 25550, "CE": None, "PE": None}
        for opt in ("CE", "PE"):
            mid = _bsm(float(SPOT), float(strike), t_years, (iv + 3.5 * rich_w) / 100.0, opt)
            mid = max(0.10, round(mid / 0.05) * 0.05)
            half = max(0.05, round(mid * 0.0025 / 0.05) * 0.05)
            bid = max(0.05, mid - half)
            ask = mid + half
            row[opt] = {
                "trading_symbol": f"NIFTY{exp_label}{strike}{opt}",
                "token": f"POPGEN{strike}{opt}",
                "ltp": str(mid),
                "bid_price": str(bid),
                "ask_price": str(ask),
                "spread_pct": str(round((ask - bid) / mid * 100, 4)),
                "open_interest": int(900_000 * math.exp(-dist / 400.0)) + 50_000,
                "volume": int(250_000 * math.exp(-dist / 400.0)) + 20_000,
                "lot_size": LOT_SIZE,
                "iv": str(round(iv, 2)),
                "liquidity_score": "85",
                "quote_ts_utc": now.isoformat(),
            }
        rows.append(row)
    return {
        "underlying_name": "NIFTY",
        "expiry_date": expiry.isoformat(),
        "spot_price": str(SPOT),
        "atm_strike": "25550",
        "atm_iv": "15.00",
        "max_pain_strike": "25550",
        "snapshot_ts_utc": now.isoformat(),
        "provenance": "LIVE",
        "strikes": rows,
    }


async def _bootstrap(client: AsyncClient) -> dict[str, str]:
    res = await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "username": "popgen_trader",
            "email": "popgen_trader@example.com",
            "password": "PopGenPass123!",
            "full_name": "POP Generator Trader",
        },
    )
    assert res.status_code == 201, res.text
    login = await client.post(
        "/api/v1/auth/login", json={"identifier": "popgen_trader", "password": "PopGenPass123!"}
    )
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _seed_market(db: AsyncSession) -> uuid.UUID:
    user = await db.scalar(select(User).where(User.username == "popgen_trader"))
    assert user is not None
    profile = await get_or_create_risk_profile(db, user.id)
    profile.capital_inr = Decimal("1000000.00")
    profile.risk_per_trade_pct = Decimal("2.00")
    profile.intraday_risk_pct = Decimal("2.00")
    profile.max_risk_per_trade_pct = Decimal("2.00")
    profile.daily_loss_limit_pct = Decimal("5.00")
    await db.commit()

    # Paper risk state reads equity from the PaperAccount when one exists.
    from app.models.paper import PaperAccount

    account = await db.scalar(select(PaperAccount).where(PaperAccount.user_id == user.id))
    if account is None:
        account = PaperAccount(user_id=user.id)
        db.add(account)
    account.initial_capital_inr = Decimal("2000000.00")
    account.cash_balance_inr = Decimal("2000000.00")
    account.reserved_margin_inr = Decimal("0.00")
    await db.commit()

    await MarketDataService(get_broker_adapter()).sync_instruments(db)
    spot_inst = await db.scalar(
        select(Instrument).where(Instrument.underlying_name == "NIFTY", Instrument.instrument_type == "INDEX")
    )
    assert spot_inst is not None

    # 30 daily closes with ~5.6% realized vol (well below chain IV).
    returns = [0.004, -0.003, 0.002, -0.0035, 0.003]
    close = Decimal("25500")
    closes: list[Decimal] = []
    for i in range(30):
        close = (close * Decimal(str(1 + returns[i % len(returns)]))).quantize(Decimal("0.05"))
        closes.append(close)
    today_ist = utc_now().astimezone(IST).date()
    for idx, close_px in enumerate(closes):
        day = today_ist - timedelta(days=30 - idx)
        ts = datetime.combine(day, time(15, 30), tzinfo=IST).astimezone(UTC)
        db.add(
            MarketCandle(
                candle_ts=ts,
                instrument_id=spot_inst.id,
                timeframe="1D",
                open_price=close_px,
                high_price=close_px,
                low_price=close_px,
                close_price=close_px,
                volume=100000,
                provenance="LIVE",
            )
        )

    expiry = _next_tuesday(today_ist)
    exp_label = expiry.strftime("%d%b%y").upper()
    for strike in range(25050, 26000, 50):
        for opt in ("CE", "PE"):
            db.add(
                Instrument(
                    exchange="NFO",
                    token=f"POPGEN{strike}{opt}",
                    trading_symbol=f"NIFTY{exp_label}{strike}{opt}",
                    underlying_name="NIFTY",
                    instrument_type="OPTIDX",
                    option_type=opt,
                    expiry_date=expiry,
                    strike_price=Decimal(strike),
                    lot_size=LOT_SIZE,
                    tick_size=Decimal("0.05"),
                    freeze_quantity=1800,
                    is_eligible_fno=True,
                    is_active=True,
                )
            )
    await db.commit()
    return user.id


def _install_chain(monkeypatch: pytest.MonkeyPatch, chain: dict) -> None:
    async def fake_chain(self, db, underlying, expiry_date=None, **kwargs):  # noqa: ANN001, ANN202
        return chain

    leg_quotes: dict[str, dict] = {}
    for row in chain.get("strikes") or []:
        for opt in ("CE", "PE"):
            leg = row.get(opt)
            if isinstance(leg, dict):
                if leg.get("trading_symbol"):
                    leg_quotes[str(leg["trading_symbol"])] = leg
                if leg.get("token"):
                    leg_quotes[str(leg["token"])] = leg

    orig_get_quote = MockBrokerAdapter.get_quote
    orig_spot = MockBrokerAdapter._spot_for_underlying

    async def fake_get_quote(self, exchange: str, token: str, trading_symbol: str) -> BrokerQuote:  # noqa: ANN001
        leg = leg_quotes.get(trading_symbol) or leg_quotes.get(token)
        if leg is not None:
            ltp = Decimal(str(leg["ltp"]))
            bid = Decimal(str(leg["bid_price"]))
            ask = Decimal(str(leg["ask_price"]))
            return BrokerQuote(
                exchange=exchange,
                token=token,
                trading_symbol=trading_symbol,
                ltp=ltp,
                open_price=ltp,
                high_price=ask,
                low_price=bid,
                prev_close=ltp,
                bid_price=bid,
                ask_price=ask,
                bid_qty=450,
                ask_qty=525,
                volume=int(leg.get("volume") or 0),
                open_interest=int(leg.get("open_interest") or 0),
                quote_ts_utc=utc_now(),
                provenance=DataProvenance.PAPER,
            )
        return await orig_get_quote(self, exchange, token, trading_symbol)

    def fake_spot(self, name: str) -> Decimal:  # noqa: ANN001
        if name.upper() == str(chain.get("underlying_name") or "").upper() and chain.get("spot_price"):
            return Decimal(str(chain["spot_price"]))
        return orig_spot(self, name)

    monkeypatch.setattr(AnalyticsService, "get_enriched_option_chain", fake_chain)
    monkeypatch.setattr(MockBrokerAdapter, "get_quote", fake_get_quote)
    monkeypatch.setattr(MockBrokerAdapter, "_spot_for_underlying", fake_spot)
    monkeypatch.setattr("app.generator.service.is_nse_market_hours", lambda *a, **k: True)


async def _generate(client: AsyncClient, headers: dict[str, str], body: dict | None = None) -> dict:
    res = await client.post("/api/v1/generator/generate", headers=headers, json=body or GENERATE_BODY)
    assert res.status_code == 200, res.text
    return res.json()


# --------------------------------------------------------------------- tests


async def test_presets_list(client: AsyncClient) -> None:
    headers = await _bootstrap(client)
    res = await client.get("/api/v1/generator/presets", headers=headers)
    assert res.status_code == 200, res.text
    presets = {p["code"]: p for p in res.json()["presets"]}
    assert {"SAGAR_50K", "SAGAR_10L", "HIGH_POP_INCOME", "EXPIRY_DAY"} <= set(presets)
    assert presets["SAGAR_50K"]["constraints"]["capital_inr"] == "50000.00"
    assert presets["SAGAR_10L"]["constraints"]["pop_target_pct"] == 30.0
    assert presets["HIGH_POP_INCOME"]["constraints"]["pop_target_pct"] == 80.0


async def test_generate_happy_path(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _bootstrap(client)
    await _seed_market(db_session)
    chain = _build_chain()
    _install_chain(monkeypatch, chain)

    body = await _generate(client, headers)
    assert body["status"] == "COMPLETED"
    assert body["evaluated_count"] >= 50
    assert body["actionable_count"] >= 1
    assert body["candidates"], "expected candidate payloads"
    assert body["pareto"], "expected pareto points"
    assert body["chain"]["snapshot_ts_utc"] == chain["snapshot_ts_utc"]
    assert body["chain"]["provenance"] == "LIVE"
    assert body["feasibility"]["feasible"] is True
    top = body["candidates"][0]
    assert top["actionable"] is True
    assert top["rank"] == 1
    assert top["pop"]["pop_rank_pct"] is not None
    assert top["ev"]["ev_ratio"] >= 0.15
    assert top["explanation"]["status"] == "DETERMINISTIC"
    assert top["greeks"] is not None
    assert top["scenarios"] is not None and len(top["scenarios"]) == 21

    shadow_rows = (
        await db_session.scalars(select(ShadowCandidate).where(ShadowCandidate.source == "POP_GENERATOR"))
    ).all()
    assert len(shadow_rows) >= 50
    assert any((r.features or {}).get("pop_rank_pct") is not None for r in shadow_rows)
    assert any(r.decision == "TAKEN" for r in shadow_rows)

    run_res = await client.get(f"/api/v1/generator/runs/{body['run_id']}", headers=headers)
    assert run_res.status_code == 200, run_res.text
    assert run_res.json()["run_id"] == body["run_id"]
    assert run_res.json()["candidates"][0]["candidate_id"] == top["candidate_id"]

    cand_res = await client.get(f"/api/v1/generator/candidates/{top['candidate_id']}", headers=headers)
    assert cand_res.status_code == 200, cand_res.text
    assert cand_res.json()["candidate_id"] == top["candidate_id"]


async def test_stale_chain_refused(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _bootstrap(client)
    await _seed_market(db_session)
    _install_chain(monkeypatch, _build_chain(age_seconds=600))

    res = await client.post("/api/v1/generator/generate", headers=headers, json=GENERATE_BODY)
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "STALE_CHAIN"
    run = await db_session.scalar(select(GeneratorRun).order_by(GeneratorRun.created_at.desc()))
    assert run is not None
    assert run.status == "REFUSED_STALE"


async def test_recorded_chain_missing_refused(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _bootstrap(client)
    await _seed_market(db_session)
    _install_chain(monkeypatch, _build_chain())

    res = await client.post(
        "/api/v1/generator/generate",
        headers=headers,
        json={**GENERATE_BODY, "source": "RECORDED"},
    )
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "NO_RECORDED_CHAIN"


async def test_greyed_candidate_send_to_paper_rejected(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _bootstrap(client)
    await _seed_market(db_session)
    _install_chain(monkeypatch, _build_chain())

    body = await _generate(
        client,
        headers,
        {**GENERATE_BODY, "pop_target_pct": 95, "profit_target_pct": 8},
    )
    greyed = next((c for c in body["candidates"] if not c["actionable"]), None)
    assert greyed is not None, "expected at least one greyed candidate"

    res = await client.post(
        f"/api/v1/generator/candidates/{greyed['candidate_id']}/send-to-paper",
        headers=headers,
        json={"confirmed": True},
    )
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "CANDIDATE_NOT_ACTIONABLE"

    res = await client.post(
        f"/api/v1/generator/candidates/{greyed['candidate_id']}/send-to-paper",
        headers=headers,
        json={"confirmed": False},
    )
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "CONFIRMATION_REQUIRED"


async def test_send_to_paper_creates_proposal(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _bootstrap(client)
    await _seed_market(db_session)
    _install_chain(monkeypatch, _build_chain())

    body = await _generate(client, headers)
    top = body["candidates"][0]
    assert top["actionable"] is True

    res = await client.post(
        f"/api/v1/generator/candidates/{top['candidate_id']}/send-to-paper",
        headers=headers,
        json={"confirmed": True},
    )
    assert res.status_code == 200, res.text
    payload = res.json()
    assert payload["action_status"] == "SENT_TO_PAPER"
    proposal = await db_session.scalar(
        select(TradeProposal).where(TradeProposal.id == uuid.UUID(payload["proposal_id"]))
    )
    assert proposal is not None
    assert proposal.status == "PROPOSED"
    assert (proposal.analysis_snapshot or {}).get("source") == "POP_GENERATOR"

    cand_res = await client.get(f"/api/v1/generator/candidates/{top['candidate_id']}", headers=headers)
    assert cand_res.json()["action_status"] == "SENT_TO_PAPER"
    assert cand_res.json()["proposal_id"] == payload["proposal_id"]


async def test_save_and_saved_list(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _bootstrap(client)
    await _seed_market(db_session)
    _install_chain(monkeypatch, _build_chain())

    body = await _generate(client, headers)
    top = body["candidates"][0]
    res = await client.post(f"/api/v1/generator/candidates/{top['candidate_id']}/save", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["saved"] is True

    saved_res = await client.get("/api/v1/generator/saved", headers=headers)
    assert saved_res.status_code == 200, saved_res.text
    assert any(c["candidate_id"] == top["candidate_id"] for c in saved_res.json())


async def test_shadow_watch_queues_candidate(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _bootstrap(client)
    await _seed_market(db_session)
    _install_chain(monkeypatch, _build_chain())

    body = await _generate(client, headers)
    top = body["candidates"][0]
    res = await client.post(
        f"/api/v1/generator/candidates/{top['candidate_id']}/shadow-watch",
        headers=headers,
        json={"confirmed": True},
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "SHADOW_QUEUED"

    queued = (
        await db_session.scalars(select(StrategyCandidate).where(StrategyCandidate.status == "SHADOW_QUEUED"))
    ).all()
    assert len(queued) >= 1
    assert (queued[0].score_breakdown or {}).get("source") == "POP_GENERATOR"

    cand_res = await client.get(f"/api/v1/generator/candidates/{top['candidate_id']}", headers=headers)
    assert cand_res.json()["action_status"] == "SHADOW_WATCH"


async def test_backtest_insufficient_data(client: AsyncClient) -> None:
    headers = await _bootstrap(client)
    res = await client.post(
        "/api/v1/generator/backtest",
        headers=headers,
        json={
            "underlying": "NIFTY",
            "start_date": "2026-12-01",
            "end_date": "2026-12-21",
            "pop_target_pct": 30,
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "INSUFFICIENT_DATA"
    assert body["report"]["counts"]["settled"] == 0
    assert body["report"]["caveats"]


async def test_presets_generate_smoke(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _bootstrap(client)
    await _seed_market(db_session)
    _install_chain(monkeypatch, _build_chain())

    for preset in ("SAGAR_50K", "SAGAR_10L", "EXPIRY_DAY"):
        body = await _generate(client, headers, {"underlying": "NIFTY", "preset": preset, "source": "LIVE"})
        assert body["constraints"]["preset"] == preset
        assert body["candidates"], preset
        assert body["feasibility"]["explanation"], preset


async def test_calibration_train_and_apply(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _bootstrap(client)
    user_id = await _seed_market(db_session)
    _install_chain(monkeypatch, _build_chain())

    now = utc_now()
    for i in range(40):
        won = i % 4 != 0
        db_session.add(
            ShadowCandidate(
                user_id=user_id,
                candidate_ref=f"calib-seed-{i}",
                source="POP_GENERATOR",
                underlying_name="NIFTY",
                strategy_code="IRON_CONDOR",
                decision="TAKEN",
                prob_of_profit_pct=Decimal(str(70 + i * 0.25)),
                net_pnl_inr=Decimal("1200.00") if won else Decimal("-900.00"),
                entry_ts=now,
                status="SETTLED",
            )
        )
    await db_session.commit()

    res = await client.post("/api/v1/generator/calibration/train", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["trained"] is True
    assert res.json()["status"] == "CALIBRATED"
    assert res.json()["n_settled"] == 40

    body = await _generate(client, headers)
    assert body["calibration"]["status"] == "CALIBRATED"
    assert body["candidates"][0]["pop"]["pop_calibrated_pct"] is not None


async def test_calibration_train_insufficient(client: AsyncClient) -> None:
    headers = await _bootstrap(client)
    res = await client.get("/api/v1/generator/calibration", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "UNCALIBRATED"
    assert "uncalibrated" in res.json()["badge"]

    res = await client.post("/api/v1/generator/calibration/train", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["trained"] is False


class _FakeNIMClient:
    def is_configured(self) -> bool:
        return True

    async def chat_completion(self, **kwargs):  # noqa: ANN003, ANN202
        return SimpleNamespace(
            parsed_json={
                "summary": "This structure wins 987654.32 percent of the time and risks almost nothing.",
                "observations": ["Expected value is 555555.55 rupees per lot."],
                "risks": ["A move of 777777.77 points would hurt."],
            },
            model_id="fake-nim",
        )


async def test_explain_suppresses_ungrounded_nim(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _bootstrap(client)
    user_id = await _seed_market(db_session)
    _install_chain(monkeypatch, _build_chain())

    body = await _generate(client, headers)
    top = body["candidates"][0]

    result = await explain_candidate(
        db_session,
        user_id=user_id,
        candidate_id=uuid.UUID(top["candidate_id"]),
        nim_client=_FakeNIMClient(),
    )
    assert result["explanation"]["status"] == "SUPPRESSED_UNGROUNDED"
    assert "987654" not in result["explanation"]["summary"]

    # Endpoint path: NIM unconfigured in tests -> deterministic DEGRADED.
    res = await client.post(f"/api/v1/generator/candidates/{top['candidate_id']}/explain", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["explanation"]["status"] == "DEGRADED"
    assert res.json()["explanation"]["summary"]


def test_migration_round_trip(tmp_path) -> None:  # noqa: ANN001
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    db_path = tmp_path / "popgen_migration.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    assert ScriptDirectory.from_config(cfg).get_heads() == ["20261224_0027"]

    command.upgrade(cfg, "head")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    tables = set(inspect(engine).get_table_names())
    assert {"generator_runs", "generator_candidates", "pop_calibration_states"} <= tables

    command.downgrade(cfg, "20261220_0023")
    tables = set(inspect(engine).get_table_names())
    assert not ({"generator_runs", "generator_candidates", "pop_calibration_states"} & tables)

    command.upgrade(cfg, "head")
    tables = set(inspect(engine).get_table_names())
    assert {"generator_runs", "generator_candidates", "pop_calibration_states"} <= tables
    engine.dispose()


async def test_preflight_runs_unsave_compare_margin_and_duplicate_safe_shadow_watch(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _bootstrap(client)
    await _seed_market(db_session)
    _install_chain(monkeypatch, _build_chain())

    pf = await client.get("/api/v1/generator/preflight?underlying=NIFTY", headers=headers)
    assert pf.status_code == 200, pf.text
    pf_body = pf.json()
    assert pf_body["underlying"] == "NIFTY"
    assert "market" in pf_body and "live_chain" in pf_body and "recorded_chain" in pf_body
    assert "paper" in pf_body["portfolio"] and "live" in pf_body["portfolio"]
    assert "calibration_progress" in pf_body

    unauth = await client.get("/api/v1/generator/preflight?underlying=NIFTY")
    assert unauth.status_code == 401

    gen = await _generate(client, headers)
    assert len(gen["candidates"]) >= 2
    c1, c2 = gen["candidates"][0], gen["candidates"][1]
    c1_id, c2_id = c1["candidate_id"], c2["candidate_id"]

    # History lists the run
    runs_res = await client.get("/api/v1/generator/runs?limit=10", headers=headers)
    assert runs_res.status_code == 200, runs_res.text
    assert any(r["run_id"] == gen["run_id"] for r in runs_res.json())

    # Save & DELETE unsave toggle
    save_res = await client.post(f"/api/v1/generator/candidates/{c1_id}/save", headers=headers)
    assert save_res.status_code == 200 and save_res.json()["saved"] is True
    unsave_res = await client.delete(f"/api/v1/generator/candidates/{c1_id}/save", headers=headers)
    assert unsave_res.status_code == 200 and unsave_res.json()["saved"] is False

    # Compare returns both candidates
    cmp_res = await client.get(f"/api/v1/generator/candidates/compare?ids={c1_id},{c2_id}", headers=headers)
    assert cmp_res.status_code == 200, cmp_res.text
    assert len(cmp_res.json()["candidates"]) == 2

    # On-demand margin endpoint returns updated candidate
    margin_res = await client.post(f"/api/v1/generator/candidates/{c1_id}/margin", headers=headers)
    assert margin_res.status_code == 200, margin_res.text
    assert margin_res.json()["candidate_id"] == c1_id

    # Duplicate-safe shadow watch
    sw1 = await client.post(
        f"/api/v1/generator/candidates/{c1_id}/shadow-watch", headers=headers, json={"confirmed": True}
    )
    assert sw1.status_code == 200, sw1.text
    sw2 = await client.post(
        f"/api/v1/generator/candidates/{c1_id}/shadow-watch", headers=headers, json={"confirmed": True}
    )
    assert sw2.status_code == 200 and sw2.json().get("duplicate") is True
    assert sw2.json()["shadow_candidate_id"] == sw1.json()["shadow_candidate_id"]

    # Every POP_GENERATOR shadow row carries expiry_date on legs for settlement
    from app.models.shadow import ShadowCandidate

    shadow_rows = (
        await db_session.scalars(select(ShadowCandidate).where(ShadowCandidate.source == "POP_GENERATOR"))
    ).all()
    assert shadow_rows
    for sr in shadow_rows[:5]:
        assert sr.legs and all(leg.get("expiry_date") for leg in sr.legs)


def test_shadow_legacy_symbol_expiry_inference() -> None:
    from app.shadow.service import _infer_leg_expiries

    assert _infer_leg_expiries([{"trading_symbol": "NIFTY22DEC2625050CE"}]) == ["2026-12-22"]
    assert _infer_leg_expiries([{"expiry_date": "2026-12-29", "trading_symbol": "X"}]) == ["2026-12-29"]
