"""Tomorrow Market Predictor integration: as-of, immutability, API, migration (0026, down_revision 0025).

Scenario clock: Thu 24 Dec 2026 evening -> target Mon 28 Dec 2026
(Fri 25 Dec is the Christmas NSE holiday). Future-dated rows for the
target session are seeded *before* generation to prove they are
excluded from features, then used as the realised outcome at scoring.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import IST
from app.models.advanced_tools import RegimeLabSnapshot
from app.models.market import Instrument, MarketCandle, OptionChainSnapshot
from app.models.market_intel import FiiDiiSnapshot, MarketEventEntry
from app.models.predictor import PredictorForecast, PredictorScore
from app.models.system import NotificationDelivery, NotificationEvent
from app.predictor import service as predictor_service
from app.predictor.service import run_forecast, settle_due_forecasts, track_record

THU = date(2026, 12, 24)
MON = date(2026, 12, 28)
REF_CLOSE = Decimal("25562.55")
OUTCOME = {  # Mon 28 Dec realised OHLC vs REF_CLOSE: gap +0.5%, close +0.8%
    "open": Decimal("25690.36"),
    "high": Decimal("25720.00"),
    "low": Decimal("25650.00"),
    "close": Decimal("25767.05"),
}


def _ist_dt(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=IST).astimezone(UTC)


async def _seed(db: AsyncSession) -> Instrument:
    inst = Instrument(
        exchange="NSE",
        token="26000",
        trading_symbol="NIFTY",
        underlying_name="NIFTY",
        instrument_type="INDEX",
    )
    db.add(inst)
    await db.flush()

    # 15 daily bars ending Thu 24 Dec (weekdays), gentle uptrend.
    close = Decimal("25200")
    day = THU
    bars: list[tuple[date, Decimal]] = []
    while len(bars) < 15:
        if day.weekday() < 5 and day != date(2026, 12, 25):
            bars.append((day, close))
            close -= Decimal("25")
        day -= timedelta(days=1)
    bars.reverse()
    bars[-1] = (THU, REF_CLOSE)
    for bar_day, bar_close in bars:
        db.add(
            MarketCandle(
                candle_ts=_ist_dt(bar_day, 15, 30),
                instrument_id=inst.id,
                timeframe="1D",
                open_price=bar_close - Decimal("40"),
                high_price=bar_close + Decimal("90"),
                low_price=bar_close - Decimal("110"),
                close_price=bar_close,
                volume=100000,
                provenance="LIVE",
            )
        )
    # Future target-session bar: must be excluded from Thu-evening
    # features; it is the realised outcome used at settlement.
    db.add(
        MarketCandle(
            candle_ts=_ist_dt(MON, 15, 30),
            instrument_id=inst.id,
            timeframe="1D",
            open_price=OUTCOME["open"],
            high_price=OUTCOME["high"],
            low_price=OUTCOME["low"],
            close_price=OUTCOME["close"],
            volume=100000,
            provenance="LIVE",
        )
    )

    regime_probs = {
        "TREND_UP": 0.45,
        "TREND_DOWN": 0.10,
        "RANGE": 0.30,
        "HIGH_VOL": 0.10,
        "EVENT": 0.05,
    }
    db.add(
        RegimeLabSnapshot(
            underlying_name="NIFTY",
            snapshot_ts=_ist_dt(THU, 15, 40),
            timeframe="5m",
            lab_regime="TREND_UP",
            platform_regime="BULLISH_TREND",
            bias="BULLISH",
            probabilities=regime_probs,
            inputs={
                "base_regime": "BULLISH_TREND",
                "bias": "BULLISH",
                "atr_pctile": 55.0,
                "iv_percentile": 45.0,
                "vrp_pct": 1.0,
                "breadth_score": 35.0,
                "breadth_provenance": "LIVE",
                "vix_level": 13.5,
                "vix_change_pct": 1.0,
                "gex_net_cr": 12.0,
                "gex_dealer_regime": "POSITIVE_GAMMA_PINNING",
                "spot_vs_flip": "ABOVE",
            },
            drivers=[],
            model_version="regime-lab-v1",
            source="API",
        )
    )
    # Future regime snapshot (target morning): must be excluded on Thu.
    db.add(
        RegimeLabSnapshot(
            underlying_name="NIFTY",
            snapshot_ts=_ist_dt(MON, 8, 0),
            timeframe="5m",
            lab_regime="TREND_DOWN",
            platform_regime="BEARISH_TREND",
            bias="BEARISH",
            probabilities={"TREND_UP": 0.05, "TREND_DOWN": 0.70, "RANGE": 0.1, "HIGH_VOL": 0.1, "EVENT": 0.05},
            inputs={"base_regime": "BEARISH_TREND", "bias": "BEARISH"},
            drivers=[],
            model_version="regime-lab-v1",
            source="API",
        )
    )

    strikes = []
    for strike in range(25050, 26100, 50):
        leg = {
            "open_interest": 500000,
            "lot_size": 65,
            "gamma": "0.0004",
            "iv": "13.0",
            "iv_status": "VALID",
        }
        strikes.append({"strike_price": str(strike), "CE": dict(leg), "PE": dict(leg)})
    db.add(
        OptionChainSnapshot(
            snapshot_ts=_ist_dt(THU, 15, 40),
            underlying_instrument_id=inst.id,
            underlying_name="NIFTY",
            expiry_date=date(2026, 12, 29),
            spot_price=REF_CLOSE,
            atm_strike=Decimal("25550"),
            pcr_oi=Decimal("1.10"),
            chain_payload={"strikes": strikes, "atm_iv": "13.0", "pcr_oi": "1.10"},
            provenance="LIVE",
        )
    )

    fii = FiiDiiSnapshot(
        trade_date=date(2026, 12, 23),
        fii_net_cash_inr=Decimal("12000000000"),  # +₹1,200 crore
        dii_net_cash_inr=Decimal("8000000000"),
        fii_idx_fut_long_contracts=140000,
        fii_idx_fut_short_contracts=100000,
        fii_idx_fut_net_contracts=40000,
        fii_idx_opt_net_bullish_contracts=25000,
        participant_oi_source="NSE",
        net_bias="BULLISH",
    )
    fii.created_at = _ist_dt(THU, 9, 0)
    fii.updated_at = _ist_dt(THU, 9, 0)
    db.add(fii)
    # Future FII row dated the target session: must be excluded.
    future_fii = FiiDiiSnapshot(
        trade_date=MON,
        fii_net_cash_inr=Decimal("-90000000000"),
        dii_net_cash_inr=Decimal("0"),
        net_bias="BEARISH",
    )
    future_fii.created_at = _ist_dt(THU, 9, 0)
    future_fii.updated_at = _ist_dt(THU, 9, 0)
    db.add(future_fii)

    event = MarketEventEntry(
        title="Test macro release",
        category="MACRO",
        event_date=MON,
        impact_level="HIGH",
        block_new_trades=False,
        affected_symbols=["ALL"],
        source="MANUAL",
        is_active=True,
    )
    event.created_at = _ist_dt(THU, 9, 0)
    event.updated_at = _ist_dt(THU, 9, 0)
    db.add(event)
    await db.commit()
    return inst


def _feature(row: PredictorForecast, name: str) -> dict:
    return next(f for f in row.feature_snapshot if f["name"] == name)


@pytest.mark.asyncio
async def test_evening_forecast_as_of_and_immutability(db_session: AsyncSession) -> None:
    await _seed(db_session)
    row = await run_forecast(db_session, kind="evening", now=_ist_dt(THU, 16, 5), notify=False)

    assert row.target_date == MON  # Fri 25 Dec holiday -> Mon 28 Dec
    assert row.kind == "evening"
    assert float(row.reference_close) == float(REF_CLOSE)  # future bar excluded
    assert row.regime == "TREND_UP"  # Thu snapshot, not the future Mon one
    assert row.regime_probabilities["TREND_UP"] == pytest.approx(0.45)
    assert sum(row.direction.values()) == pytest.approx(1.0, abs=1e-6)
    assert sum(row.gap.values()) == pytest.approx(1.0, abs=1e-6)
    assert row.calibrated is False
    assert row.explanation_source == "deterministic"  # NIM unconfigured in tests
    assert len(row.drivers) == 3

    gift = _feature(row, "gift_nifty_change_pct")
    assert gift == {"name": "gift_nifty_change_pct", "value": None, "status": "unavailable", "as_of": None}
    assert _feature(row, "fii_net_cash_cr")["value"] == pytest.approx(1200.0)
    assert _feature(row, "event_on_target_day")["value"] == "Test macro release"
    assert _feature(row, "reference_close")["status"] == "ok"

    # Immutability: mutate underlying data, re-run -> same stored row.
    candle = await db_session.scalar(select(MarketCandle).where(MarketCandle.candle_ts == _ist_dt(THU, 15, 30)))
    candle.close_price = Decimal("24000")
    await db_session.commit()
    again = await run_forecast(db_session, kind="evening", now=_ist_dt(THU, 17, 0), notify=False)
    assert again.id == row.id
    assert float(again.reference_close) == float(REF_CLOSE)
    count = await db_session.scalar(select(func.count(PredictorForecast.id)))
    assert count == 1


@pytest.mark.asyncio
async def test_morning_version_and_scoring_settlement(db_session: AsyncSession) -> None:
    await _seed(db_session)
    evening = await run_forecast(db_session, kind="evening", now=_ist_dt(THU, 16, 5), notify=False)
    morning = await run_forecast(db_session, kind="morning", now=_ist_dt(MON, 8, 45), notify=False)
    assert morning.target_date == MON
    assert morning.id != evening.id
    # Morning refresh legitimately sees the Mon 08:00 regime snapshot
    # (as-of before the open) that the Thu evening run had to exclude.
    assert morning.regime == "TREND_DOWN"

    # Before the close nothing settles.
    early = await settle_due_forecasts(db_session, now=_ist_dt(MON, 12, 0))
    assert early == {"scored": 0, "unscored": 0}

    settled = await settle_due_forecasts(db_session, now=_ist_dt(MON, 16, 5))
    assert settled == {"scored": 2, "unscored": 0}
    scores = (await db_session.scalars(select(PredictorScore))).all()
    assert len(scores) == 2
    for score in scores:
        assert score.status == "SCORED"
        assert score.actual["change_pct"] == pytest.approx(0.8, abs=0.01)
        assert score.actual["gap_pct"] == pytest.approx(0.5, abs=0.01)
        forecast = evening if score.forecast_id == evening.id else morning
        argmax = max(forecast.gap, key=lambda k: forecast.gap[k])
        assert score.gap_correct is (argmax == "up")  # realised gap class is up
        assert 0.0 <= float(score.brier_direction) <= 2.0

    record = await track_record(db_session)
    assert record["scored_sessions"] == 1  # evening+morning = one session
    assert record["calibrated"] is False
    assert record["calibration_threshold"] == 60
    expected_gap_acc = sum(1 for f in (evening, morning) if max(f.gap, key=lambda k: f.gap[k]) == "up") / 2
    assert record["gap_accuracy"] == pytest.approx(expected_gap_acc)


@pytest.mark.asyncio
async def test_settlement_without_outcome_stays_unscored_with_reason(
    db_session: AsyncSession,
) -> None:
    await _seed(db_session)
    await run_forecast(db_session, kind="evening", now=_ist_dt(THU, 16, 5), notify=False)
    # Remove the outcome bar: settlement must not guess.
    outcome = await db_session.scalar(select(MarketCandle).where(MarketCandle.candle_ts == _ist_dt(MON, 15, 30)))
    await db_session.delete(outcome)
    await db_session.commit()
    settled = await settle_due_forecasts(db_session, now=_ist_dt(MON, 16, 5))
    assert settled == {"scored": 0, "unscored": 1}
    score = await db_session.scalar(select(PredictorScore))
    assert score.status == "UNSCORED"
    assert score.reason == "outcome_ohlc_unavailable"
    record = await track_record(db_session)
    assert record["scored_sessions"] == 0
    assert record["brier_direction_avg"] is None


class _GroundedNIM:
    async def chat_completion(self, **kwargs: object) -> SimpleNamespace:
        facts = kwargs["user_payload"]  # type: ignore[index]
        up = facts["direction_pct"]["up"]
        return SimpleNamespace(
            model_id="fake-nim",
            parsed_json={
                "summary": f"The model puts Nifty up {up}% for the target session.",
                "drivers": ["Regime leans up", "Breadth is positive", "Flows support upside"],
            },
        )


class _UngroundedNIM:
    async def chat_completion(self, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            model_id="fake-nim",
            parsed_json={
                "summary": "Nifty will definitely reach 987654 tomorrow.",
                "drivers": ["Certain upside", "Guaranteed move", "No risk at all"],
            },
        )


@pytest.mark.asyncio
async def test_nim_grounding_suppression(db_session: AsyncSession) -> None:
    await _seed(db_session)
    grounded = await run_forecast(
        db_session,
        kind="evening",
        now=_ist_dt(THU, 16, 5),
        nim_client=_GroundedNIM(),
        notify=False,
    )
    assert grounded.explanation_source == "nim"
    assert grounded.drivers[0] == "Regime leans up"

    ungrounded = await run_forecast(
        db_session,
        kind="morning",
        now=_ist_dt(MON, 8, 45),
        nim_client=_UngroundedNIM(),
        notify=False,
    )
    assert ungrounded.explanation_source == "deterministic"
    assert "987654" not in (ungrounded.explanation or "")


async def _bootstrap(client: AsyncClient) -> dict[str, str]:
    res = await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "username": "predictor_trader",
            "email": "predictor_trader@example.com",
            "password": "PredictorPass123!",
            "full_name": "Predictor Trader",
        },
    )
    assert res.status_code == 201, res.text
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "predictor_trader", "password": "PredictorPass123!"},
    )
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


@pytest.mark.asyncio
async def test_predictor_api_auth_and_contract(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Auth required on every endpoint (Regime Lab precedent).
    assert (await client.get("/api/v1/predictor/latest")).status_code == 401
    assert (await client.get("/api/v1/predictor/history")).status_code == 401
    assert (await client.post("/api/v1/predictor/run", json={"kind": "evening"})).status_code == 401

    headers = await _bootstrap(client)
    await _seed(db_session)
    fixed_now = _ist_dt(THU, 16, 5)
    monkeypatch.setattr(predictor_service, "utc_now", lambda: fixed_now)

    empty = await client.get("/api/v1/predictor/latest", headers=headers)
    assert empty.status_code == 200, empty.text
    body = empty.json()
    assert body["forecast"] is None
    assert body["next_session_date"] == "2026-12-28"
    assert body["market_open_today"] is True  # Thu 24 Dec is a trading day
    assert body["track_record"]["calibration_threshold"] == 60

    run = await client.post("/api/v1/predictor/run", json={"kind": "evening"}, headers=headers)
    assert run.status_code == 200, run.text
    forecast = run.json()
    assert forecast["target_date"] == "2026-12-28"
    assert forecast["kind"] == "evening"
    assert set(forecast["direction"]) == {"up", "flat", "down"}
    assert sum(forecast["direction"].values()) == pytest.approx(1.0, abs=1e-6)
    assert set(forecast["range"]) == {"low", "high", "confidence"}
    assert forecast["calibrated"] is False
    assert forecast["explanation_source"] in {"nim", "deterministic"}
    assert len(forecast["drivers"]) == 3
    assert forecast["features"]

    # Idempotent: second run returns the same stored forecast.
    rerun = await client.post("/api/v1/predictor/run", json={"kind": "evening"}, headers=headers)
    assert rerun.json()["id"] == forecast["id"]

    latest = await client.get("/api/v1/predictor/latest", headers=headers)
    assert latest.json()["forecast"]["id"] == forecast["id"]

    history = await client.get("/api/v1/predictor/history?limit=30", headers=headers)
    items = history.json()["items"]
    assert len(items) == 1
    assert items[0]["score"] is None

    # Telegram outbox: queued honestly even though unconfigured in tests.
    event = await db_session.scalar(
        select(NotificationEvent).where(NotificationEvent.event_type == "PREDICTOR_FORECAST")
    )
    assert event is not None
    delivery = await db_session.scalar(select(NotificationDelivery).where(NotificationDelivery.event_id == event.id))
    assert delivery is not None
    assert delivery.channel == "telegram"
    assert delivery.status == "PENDING"


def test_migration_round_trip(tmp_path) -> None:  # noqa: ANN001
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    db_path = tmp_path / "predictor_migration.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    assert ScriptDirectory.from_config(cfg).get_heads() == ["20261224_0027"]

    command.upgrade(cfg, "head")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    tables = set(inspect(engine).get_table_names())
    assert {"predictor_forecasts", "predictor_scores"} <= tables

    command.downgrade(cfg, "20261222_0024")
    tables = set(inspect(engine).get_table_names())
    assert not ({"predictor_forecasts", "predictor_scores"} & tables)
    assert "generator_runs" in tables  # only predictor tables dropped

    command.upgrade(cfg, "head")
    tables = set(inspect(engine).get_table_names())
    assert {"predictor_forecasts", "predictor_scores"} <= tables
    engine.dispose()
