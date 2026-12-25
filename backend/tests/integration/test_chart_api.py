"""Live-chart API: candles cursor, indicators, prefs/drawings ownership,
overlays honest-nulls, panels, strike data, next-candle endpoints,
migration round-trip."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.market import Instrument, OptionContractHistory
from app.models.market_intel import FiiDiiSnapshot, MarketEventEntry


async def _bootstrap(client: AsyncClient, username: str = "chart_trader") -> dict[str, str]:
    res = await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "username": username,
            "email": f"{username}@example.com",
            "password": "ChartPass123!",
            "full_name": "Chart Trader",
        },
    )
    assert res.status_code == 201, res.text
    login = await client.post("/api/v1/auth/login", json={"identifier": username, "password": "ChartPass123!"})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _second_user(client: AsyncClient, admin_headers: dict[str, str]) -> dict[str, str]:
    res = await client.post(
        "/api/v1/auth/users",
        headers=admin_headers,
        json={
            "username": "chart_other",
            "email": "chart_other@example.com",
            "password": "ChartPass123!",
            "full_name": "Chart Other",
            "role": "TRADER",
        },
    )
    assert res.status_code == 201, res.text
    login = await client.post("/api/v1/auth/login", json={"identifier": "chart_other", "password": "ChartPass123!"})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def test_candles_before_cursor_pagination(client: AsyncClient) -> None:
    headers = await _bootstrap(client)
    first = await client.get(
        "/api/v1/market/candles", headers=headers, params={"symbol": "NIFTY", "timeframe": "5m", "limit": 50}
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert len(body["candles"]) == 50
    assert body["has_more"] is True
    cursor = body["candles"][0]["candle_ts_utc"]
    page = await client.get(
        "/api/v1/market/candles",
        headers=headers,
        params={"symbol": "NIFTY", "timeframe": "5m", "limit": 50, "before": cursor},
    )
    assert page.status_code == 200, page.text
    page_body = page.json()
    assert page_body["candles"], "scroll-back page must not be empty with mock history"
    assert all(c["candle_ts_utc"] < cursor for c in page_body["candles"])
    times = [c["candle_ts_utc"] for c in page_body["candles"]]
    assert times == sorted(times)


async def test_indicators_endpoint_series_shapes(client: AsyncClient) -> None:
    headers = await _bootstrap(client)
    res = await client.get(
        "/api/v1/market/indicators",
        headers=headers,
        params={
            "symbol": "NIFTY",
            "timeframe": "5m",
            "limit": 100,
            "set": (
                "ema:9,sma:50,rsi:14,macd:12:26:9,supertrend:10:3,bollinger:20:2,"
                "vwap,vwap_bands:1:2,atr:14,volume_ma:20"
            ),
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["symbol"] == "NIFTY"
    assert body["provenance"]
    series = body["series"]
    assert series["ema:9"] and "value" in series["ema:9"][-1]
    assert set(series["macd:12:26:9"]) == {"macd", "signal", "histogram"}
    assert set(series["bollinger:20:2"]) == {"upper", "middle", "lower"}
    assert set(series["vwap_bands:1:2"]) == {"vwap", "upper1", "lower1", "upper2", "lower2"}
    assert series["supertrend:10:3"][-1]["direction"] in {"BULLISH", "BEARISH"}
    bad = await client.get("/api/v1/market/indicators", headers=headers, params={"set": "ema:1"})
    assert bad.status_code == 422


async def test_chart_prefs_and_drawings_ownership(client: AsyncClient) -> None:
    headers = await _bootstrap(client)
    other = await _second_user(client, headers)

    empty = await client.get("/api/v1/market/chart-prefs", headers=headers)
    assert empty.json() == {"prefs": {}, "exists": False}
    saved = await client.put(
        "/api/v1/market/chart-prefs",
        headers=headers,
        json={"prefs": {"chart_type": "heikin_ashi", "indicators": ["ema:9"], "panes": ["rsi"]}},
    )
    assert saved.status_code == 200, saved.text
    # Other user sees their own (empty) prefs, not the owner's.
    other_prefs = await client.get("/api/v1/market/chart-prefs", headers=other)
    assert other_prefs.json()["prefs"] == {}

    created = await client.post(
        "/api/v1/market/drawings",
        headers=headers,
        json={
            "symbol": "NIFTY",
            "timeframe": "5m",
            "kind": "fibonacci",
            "points": [
                {"time": "2026-12-24T04:00:00+00:00", "price": 25400},
                {"time": "2026-12-24T06:00:00+00:00", "price": 25600},
            ],
            "style": {"color": "#f59e0b"},
        },
    )
    assert created.status_code == 201, created.text
    drawing = created.json()
    assert drawing["fib_levels"][3] == {"level": 0.5, "price": 25500.0}

    listed = await client.get("/api/v1/market/drawings", headers=headers, params={"symbol": "NIFTY", "timeframe": "5m"})
    assert len(listed.json()["drawings"]) == 1
    other_listed = await client.get(
        "/api/v1/market/drawings", headers=other, params={"symbol": "NIFTY", "timeframe": "5m"}
    )
    assert other_listed.json()["drawings"] == []

    # Cross-user update/delete: 404 (existence not leaked).
    payload = {
        "symbol": "NIFTY",
        "timeframe": "5m",
        "kind": "hline",
        "points": [{"time": "2026-12-24T04:00:00+00:00", "price": 25500}],
    }
    assert (
        await client.put(f"/api/v1/market/drawings/{drawing['id']}", headers=other, json=payload)
    ).status_code == 404
    assert (await client.delete(f"/api/v1/market/drawings/{drawing['id']}", headers=other)).status_code == 404

    # Validation: trendline needs exactly 2 points; unknown kind rejected.
    bad = await client.post(
        "/api/v1/market/drawings",
        headers=headers,
        json={"symbol": "NIFTY", "timeframe": "5m", "kind": "trendline", "points": payload["points"]},
    )
    assert bad.status_code == 422
    bad_kind = await client.post(
        "/api/v1/market/drawings",
        headers=headers,
        json={"symbol": "NIFTY", "timeframe": "5m", "kind": "scribble", "points": payload["points"]},
    )
    assert bad_kind.status_code == 422

    updated = await client.put(f"/api/v1/market/drawings/{drawing['id']}", headers=headers, json=payload)
    assert updated.status_code == 200 and updated.json()["kind"] == "hline"
    deleted = await client.delete(f"/api/v1/market/drawings/{drawing['id']}", headers=headers)
    assert deleted.json()["deleted"] is True


async def test_overlays_honest_nulls_non_index_and_index_shape(client: AsyncClient) -> None:
    headers = await _bootstrap(client)
    non_index = await client.get("/api/v1/market/chart-overlays", headers=headers, params={"symbol": "RELIANCE"})
    assert non_index.status_code == 200, non_index.text
    body = non_index.json()
    assert body["oi_walls"] == []
    assert body["max_pain"] is None
    assert body["gamma_flip"] is None
    assert "NON_INDEX_SYMBOL" in body["options_reason"]

    index = await client.get("/api/v1/market/chart-overlays", headers=headers, params={"symbol": "NIFTY"})
    assert index.status_code == 200, index.text
    body = index.json()
    for key in (
        "as_of",
        "stale_seconds",
        "oi_walls",
        "max_pain",
        "gamma_flip",
        "pcr_series",
        "ivp",
        "expiry",
        "position_markers",
        "event_markers",
    ):
        assert key in body
    assert body["expiry"]["date"] is not None


async def test_live_panels(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await _bootstrap(client)
    db_session.add(
        FiiDiiSnapshot(
            trade_date=date(2026, 12, 23),
            fii_net_cash_inr=Decimal("-1234.50"),
            dii_net_cash_inr=Decimal("987.25"),
            fii_idx_fut_long_contracts=100000,
            fii_idx_fut_short_contracts=140000,
            fii_idx_fut_net_contracts=-40000,
            participant_oi_source="NSE_ARCHIVE",
            net_bias="BEARISH",
        )
    )
    db_session.add(
        MarketEventEntry(
            title="RBI MPC decision",
            category="RBI",
            event_date=date.today() + timedelta(days=5),
            start_time_ist="10:00",
            affected_symbols=["NIFTY"],
            source="MANUAL",
        )
    )
    await db_session.commit()

    breadth = await client.get("/api/v1/market/breadth", headers=headers)
    assert breadth.status_code == 200, breadth.text
    assert breadth.json()["status"] in {"AVAILABLE", "UNAVAILABLE"}
    if breadth.json()["status"] == "AVAILABLE":
        assert len(breadth.json()["tiles"]) >= 20

    movers = await client.get("/api/v1/market/movers", headers=headers)
    assert movers.status_code == 200, movers.text
    if movers.json()["status"] == "AVAILABLE":
        assert movers.json()["gainers"][0]["change_pct"] >= movers.json()["losers"][0]["change_pct"]

    vix = await client.get("/api/v1/market/vix", headers=headers)
    assert vix.status_code == 200, vix.text
    assert "regime_line" in vix.json()

    fii = await client.get("/api/v1/market/fii-dii", headers=headers)
    assert fii.status_code == 200, fii.text
    assert fii.json()["end_of_day"] is True
    assert fii.json()["as_of_date"] == "2026-12-23"
    assert fii.json()["participant_oi"]["fii_idx_fut_net_contracts"] == -40000

    events = await client.get("/api/v1/market/events/upcoming", headers=headers)
    assert events.status_code == 200, events.text
    kinds = {e["kind"] for e in events.json()["events"]}
    assert "rbi" in kinds


async def test_strike_candles_and_ladder(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await _bootstrap(client)
    # Sync instruments via an existing endpoint, then seed recorded bars.
    await client.get("/api/v1/market/instruments", headers=headers, params={"underlying": "NIFTY", "limit": 5})
    inst = await db_session.scalar(select(Instrument).where(Instrument.underlying_name == "NIFTY").limit(1))
    assert inst is not None
    expiry = date(2026, 12, 29)
    start = datetime(2026, 12, 24, 3, 45, tzinfo=UTC)
    for i in range(30):
        db_session.add(
            OptionContractHistory(
                bar_ts=start + timedelta(minutes=i),
                instrument_id=inst.id,
                underlying_name="NIFTY",
                expiry_date=expiry,
                strike_price=Decimal("25500"),
                option_type="CE",
                timeframe="1m",
                open_price=Decimal("100"),
                high_price=Decimal("105"),
                low_price=Decimal("98"),
                close_price=Decimal("103"),
                volume=1000,
                volume_delta=100,
                open_interest=500000,
                data_source="RECORDER",
                provenance="LIVE",
            )
        )
    await db_session.commit()

    res = await client.get(
        "/api/v1/market/strike-candles",
        headers=headers,
        params={
            "underlying": "NIFTY",
            "expiry": expiry.isoformat(),
            "strike": "25500",
            "option_type": "CE",
            "timeframe": "5m",
            "limit": 50,
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "AVAILABLE"
    assert len(res.json()["candles"]) == 6  # 30 x 1m aggregated to 5m

    missing = await client.get(
        "/api/v1/market/strike-candles",
        headers=headers,
        params={
            "underlying": "NIFTY",
            "expiry": expiry.isoformat(),
            "strike": "24000",
            "option_type": "PE",
            "timeframe": "5m",
        },
    )
    assert missing.json()["status"] == "UNAVAILABLE"
    assert missing.json()["candles"] == []

    ladder = await client.get("/api/v1/market/strike-ladder", headers=headers, params={"underlying": "NIFTY"})
    assert ladder.status_code == 200, ladder.text
    if ladder.json()["status"] == "AVAILABLE":
        assert ladder.json()["strikes"]
        assert set(ladder.json()["strikes"][0]["ce"]) == {"oi", "oi_change", "ltp"}


async def test_next_candle_endpoints(client: AsyncClient) -> None:
    headers = await _bootstrap(client)
    refused_1m = await client.get(
        "/api/v1/market/next-candle", headers=headers, params={"symbol": "NIFTY", "timeframe": "1m"}
    )
    assert refused_1m.status_code == 422
    assert "1m" in refused_1m.text

    generated = await client.post(
        "/api/v1/market/next-candle/generate",
        headers=headers,
        json={"symbol": "NIFTY", "timeframe": "5m"},
    )
    assert generated.status_code == 200, generated.text
    body = generated.json()
    assert body["never_auto_trades"] is True
    if body["status"] == "PENDING":
        pred = body["prediction"]
        assert pred["p_up"] + pred["p_flat"] + pred["p_down"] == pytest.approx(1.0, abs=1e-3)
        assert pred["range_band"][0] < pred["range_band"][1]
        assert pred["calibrated"] is False
        # Idempotent: second generate returns the same immutable row.
        again = await client.post(
            "/api/v1/market/next-candle/generate",
            headers=headers,
            json={"symbol": "NIFTY", "timeframe": "5m"},
        )
        assert again.json()["prediction"]["id"] == pred["id"]
    else:
        assert body["status"] == "REFUSED"
        assert body["refusal_reason"]

    fetched = await client.get(
        "/api/v1/market/next-candle", headers=headers, params={"symbol": "NIFTY", "timeframe": "5m"}
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["track_record"]["scored_count"] >= 0
    assert fetched.json()["track_record"]["calibrated"] is False

    history = await client.get(
        "/api/v1/market/next-candle/history", headers=headers, params={"symbol": "NIFTY", "timeframe": "5m"}
    )
    assert history.status_code == 200
    assert history.json()["count"] == len(history.json()["predictions"])

    train = await client.post(
        "/api/v1/market/next-candle/train",
        headers=headers,
        json={"symbol": "NIFTY", "timeframe": "5m"},
    )
    assert train.status_code == 200, train.text
    assert train.json()["status"] in {"INSUFFICIENT_HISTORY", "NO_SKILL", "TRAINED"}


def test_migration_0026_round_trip(tmp_path) -> None:  # noqa: ANN001
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    db_path = tmp_path / "chart_migration.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    assert ScriptDirectory.from_config(cfg).get_heads() == ["20261224_0026"]

    command.upgrade(cfg, "head")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    tables = set(inspect(engine).get_table_names())
    assert {
        "chart_prefs",
        "chart_drawings",
        "next_candle_predictions",
        "next_candle_calibration_states",
    } <= tables
    engine.dispose()

    command.downgrade(cfg, "20261222_0024")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    tables = set(inspect(engine).get_table_names())
    assert "next_candle_predictions" not in tables
    assert "chart_prefs" not in tables
    engine.dispose()

    command.upgrade(cfg, "head")
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    assert "next_candle_predictions" in set(inspect(engine).get_table_names())
    engine.dispose()
