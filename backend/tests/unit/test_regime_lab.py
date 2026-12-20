"""Regime Lab v1: classifier, ATR percentile, suitability matrix, snapshots."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.core.time_utils import utc_now
from app.models.analytics import IndicatorSnapshot
from app.models.backtest import BacktestRun, BacktestTrade
from app.models.market import Instrument
from app.models.shadow import ShadowCandidate
from app.models.strategy import StrategyTemplate, StrategyVersion
from app.regimes.lab import (
    LAB_BUCKETS,
    RegimeLabInputs,
    build_suitability_matrix,
    classify_regime_lab,
    compute_atr_percentile,
    get_regime_history,
    percentile_of,
    record_regime_lab_snapshot,
)


def _top(result: dict) -> str:
    return max(result["probabilities"], key=lambda b: result["probabilities"][b])


# ---------------------------------------------------------------- percentile


def test_percentile_of_ranks_against_history() -> None:
    history = [float(x) for x in range(1, 101)]
    assert percentile_of(50.0, history) == 50.0
    assert percentile_of(100.0, history) == 100.0
    assert percentile_of(0.5, history) == 0.0


@pytest.mark.asyncio
async def test_atr_percentile_insufficient_history(db_session) -> None:
    pct, status = await compute_atr_percentile(db_session, instrument_id=uuid.uuid4(), timeframe="5m", current_atr=12.0)
    assert pct is None
    assert status == "INSUFFICIENT_HISTORY"


@pytest.mark.asyncio
async def test_atr_percentile_valid_with_history(db_session) -> None:
    inst = Instrument(
        exchange="NSE",
        token="26000",
        trading_symbol="NIFTY",
        underlying_name="NIFTY",
        instrument_type="INDEX",
    )
    db_session.add(inst)
    await db_session.flush()
    base_ts = utc_now() - timedelta(days=2)
    for i in range(40):
        db_session.add(
            IndicatorSnapshot(
                snapshot_ts=base_ts + timedelta(minutes=5 * i),
                instrument_id=inst.id,
                timeframe="5m",
                atr_14=Decimal(str(10 + i)),
            )
        )
    await db_session.commit()
    pct, status = await compute_atr_percentile(db_session, instrument_id=inst.id, timeframe="5m", current_atr=45.0)
    assert status == "VALID"
    assert pct == pytest.approx(90.0)  # 36 of 40 history values <= 45


# ---------------------------------------------------------------- classifier


def test_strong_uptrend_classifies_trend_up() -> None:
    result = classify_regime_lab(
        RegimeLabInputs(
            base_regime="BULLISH_TREND",
            bias="BULLISH",
            trend_strength=78.0,
            adx_14=32.0,
            plus_di=34.0,
            minus_di=12.0,
            choppiness=40.0,
            atr_pctile=55.0,
            iv_percentile=45.0,
            vrp_pct=1.0,
            breadth_score=55.0,
            breadth_provenance="LIVE",
            vix_level=13.5,
            vix_change_pct=0.4,
            gex_net_cr=-12.0,
            gex_dealer_regime="NEGATIVE_GAMMA_ACCELERATION",
            days_until_event=6,
        )
    )
    assert result["lab_regime"] == "TREND_UP"
    assert result["platform_regime"] == "BULLISH_TREND"
    assert result["bias"] == "BULLISH"
    assert result["probabilities"]["TREND_UP"] > 0.5
    assert result["drivers"]


def test_range_day_classifies_range() -> None:
    result = classify_regime_lab(
        RegimeLabInputs(
            base_regime="SIDEWAYS_RANGE",
            bias="NEUTRAL",
            trend_strength=25.0,
            adx_14=12.0,
            plus_di=18.0,
            minus_di=17.0,
            choppiness=65.0,
            atr_pctile=30.0,
            iv_percentile=35.0,
            vrp_pct=2.0,
            breadth_score=4.0,
            breadth_provenance="LIVE",
            vix_level=12.5,
            vix_change_pct=-0.5,
            gex_net_cr=9.0,
            gex_dealer_regime="POSITIVE_GAMMA_PINNING",
            days_until_event=5,
        )
    )
    assert result["lab_regime"] == "RANGE"
    assert result["platform_regime"] == "SIDEWAYS_RANGE"
    assert result["bias"] == "NEUTRAL"


def test_high_vol_day_classifies_high_vol() -> None:
    result = classify_regime_lab(
        RegimeLabInputs(
            base_regime="SIDEWAYS_RANGE",
            bias="NEUTRAL",
            trend_strength=30.0,
            adx_14=16.0,
            choppiness=50.0,
            atr_pctile=92.0,
            iv_percentile=85.0,
            vrp_pct=-3.5,
            breadth_score=-8.0,
            breadth_provenance="LIVE",
            vix_level=21.0,
            vix_change_pct=6.5,
            gex_net_cr=-4.0,
            days_until_event=4,
        )
    )
    assert result["lab_regime"] == "HIGH_VOL"
    assert result["platform_regime"] == "HIGH_VOLATILITY"
    assert result["probabilities"]["HIGH_VOL"] > 0.4


def test_event_day_classifies_event_with_directional_lean() -> None:
    result = classify_regime_lab(
        RegimeLabInputs(
            base_regime="BULLISH_TREND",
            bias="BULLISH",
            trend_strength=60.0,
            adx_14=28.0,
            plus_di=30.0,
            minus_di=14.0,
            choppiness=42.0,
            atr_pctile=60.0,
            iv_percentile=70.0,
            breadth_score=30.0,
            breadth_provenance="LIVE",
            vix_level=15.0,
            vix_change_pct=1.0,
            gex_net_cr=-6.0,
            days_until_event=0,
            event_risk_active=True,
            event_titles=["RBI MPC decision"],
        )
    )
    assert result["lab_regime"] == "EVENT"
    # EVENT maps back to the directional platform base for evidence joins.
    assert result["platform_regime"] == "BULLISH_TREND"
    assert result["directional_lean"] == "TREND_UP"
    assert result["bias"] == "BULLISH"
    assert any(d["input"] == "directional_lean" for d in result["drivers"])


def test_event_platform_mapping_falls_back_to_high_vol_when_hot() -> None:
    result = classify_regime_lab(
        RegimeLabInputs(
            base_regime="SIDEWAYS_RANGE",
            bias="NEUTRAL",
            adx_14=14.0,
            choppiness=58.0,
            atr_pctile=88.0,
            iv_percentile=82.0,
            vix_level=19.5,
            days_until_event=1,
            event_risk_active=True,
        )
    )
    assert result["lab_regime"] == "EVENT"
    assert result["platform_regime"] == "HIGH_VOLATILITY"


def test_insufficient_data_returns_null_probabilities() -> None:
    result = classify_regime_lab(RegimeLabInputs(base_regime="INSUFFICIENT_DATA"))
    assert result["status"] == "INSUFFICIENT_DATA"
    assert result["lab_regime"] == "INSUFFICIENT_DATA"
    assert result["platform_regime"] == "INSUFFICIENT_DATA"
    assert all(v is None for v in result["probabilities"].values())
    assert result["calibrated"] is False
    assert result["model_version"] == "regime-lab-v1"


def test_probabilities_sum_to_one_and_stay_tempered() -> None:
    result = classify_regime_lab(
        RegimeLabInputs(
            base_regime="BEARISH_TREND",
            bias="BEARISH",
            trend_strength=66.0,
            adx_14=29.0,
            plus_di=11.0,
            minus_di=31.0,
            choppiness=44.0,
            atr_pctile=62.0,
            iv_percentile=58.0,
            vrp_pct=-1.0,
            breadth_score=-48.0,
            breadth_provenance="LIVE",
            vix_level=16.0,
            vix_change_pct=2.0,
            gex_net_cr=-8.0,
            gex_dealer_regime="NEGATIVE_GAMMA_ACCELERATION",
            spot_vs_flip="BELOW",
            days_until_event=7,
        )
    )
    probs = result["probabilities"]
    assert set(probs) == set(LAB_BUCKETS)
    assert abs(sum(probs.values()) - 1.0) < 1e-6
    assert _top(result) == "TREND_DOWN"
    # Tempered: no bucket is impossible, none is a near-certainty.
    assert all(0.02 < p < 0.95 for p in probs.values())


def test_unavailable_inputs_are_listed_not_scored() -> None:
    result = classify_regime_lab(
        RegimeLabInputs(
            base_regime="BULLISH_TREND",
            bias="BULLISH",
            trend_strength=55.0,
            adx_14=26.0,
            plus_di=28.0,
            minus_di=15.0,
            breadth_score=60.0,
            breadth_provenance="UNAVAILABLE",  # breadth without provenance is not scored
        )
    )
    assert "breadth_score" in result["unavailable_inputs"]
    assert "atr_pctile" in result["unavailable_inputs"]
    assert not any(d["input"] == "breadth_score" for d in result["drivers"])


# ---------------------------------------------------------------- suitability


def _shadow_row(
    *,
    strategy: str,
    regime: str,
    net: str,
    r: str | None,
    event: bool = False,
) -> ShadowCandidate:
    return ShadowCandidate(
        candidate_ref=f"ref-{uuid.uuid4().hex[:8]}",
        underlying_name="NIFTY",
        strategy_code=strategy,
        market_regime=regime,
        decision="TAKEN",
        entry_ts=utc_now() - timedelta(days=1),
        status="SETTLED",
        net_pnl_inr=Decimal(net),
        r_multiple=Decimal(r) if r is not None else None,
        features={"intel_event_risk_active": True} if event else {},
    )


@pytest.mark.asyncio
async def test_suitability_matrix_shadow_cells(db_session) -> None:
    # 30 settled bullish rows: 20 wins at +1R, 10 losses at -0.5R.
    for i in range(30):
        win = i < 20
        db_session.add(
            _shadow_row(
                strategy="LONG_CALL_MOMENTUM",
                regime="BULLISH_TREND",
                net="100" if win else "-50",
                r="1" if win else "-0.5",
            )
        )
    # 5 range rows: below the n>=30 bar.
    for _ in range(5):
        db_session.add(_shadow_row(strategy="LONG_CALL_MOMENTUM", regime="SIDEWAYS_RANGE", net="10", r="0.2"))
    # 3 event-flagged rows bucket as EVENT despite a bullish platform regime.
    for _ in range(3):
        db_session.add(
            _shadow_row(strategy="LONG_CALL_MOMENTUM", regime="BULLISH_TREND", net="-20", r="-0.4", event=True)
        )
    # 2 rows with an unmapped regime are excluded and counted.
    for _ in range(2):
        db_session.add(_shadow_row(strategy="LONG_CALL_MOMENTUM", regime="UNKNOWN", net="5", r="0.1"))
    await db_session.commit()

    matrix = await build_suitability_matrix(db_session)
    assert matrix["buckets"] == list(LAB_BUCKETS)
    assert matrix["excluded_unknown_regime"] == 2
    assert matrix["shadow_settled_total"] == 40

    strat = next(s for s in matrix["strategies"] if s["strategy_code"] == "LONG_CALL_MOMENTUM")
    up = strat["cells"]["TREND_UP"]
    assert up["n"] == 30
    assert up["n_with_r"] == 30
    assert up["data_status"] == "OK"
    assert up["expectancy_r"] == pytest.approx(0.5)  # (20*1 - 10*0.5)/30
    assert up["expectancy_inr"] == pytest.approx(50.0)
    assert up["win_rate"] == pytest.approx(20 / 30, abs=1e-4)
    assert up["profit_factor_r"] == pytest.approx(4.0)

    range_cell = strat["cells"]["RANGE"]
    assert range_cell["n"] == 5
    assert range_cell["data_status"] == "INSUFFICIENT_DATA"
    assert range_cell["expectancy_r"] == pytest.approx(0.2)  # shown but flagged

    event_cell = strat["cells"]["EVENT"]
    assert event_cell["n"] == 3
    assert event_cell["expectancy_r"] == pytest.approx(-0.4)

    empty = strat["cells"]["HIGH_VOL"]
    assert empty["n"] == 0
    assert empty["expectancy_r"] is None
    assert empty["data_status"] == "INSUFFICIENT_DATA"

    # Catalog strategies with no evidence still appear, honestly empty.
    assert any(s["strategy_code"] == "LONG_PUT_MOMENTUM" for s in matrix["strategies"])


@pytest.mark.asyncio
async def test_suitability_matrix_backtest_cells_flag_synthetic(db_session) -> None:
    template = StrategyTemplate(
        strategy_code="LONG_CALL_MOMENTUM",
        name="Long Call Momentum",
        category="BUYING",
        trading_style="INTRADAY",
        description="test",
    )
    db_session.add(template)
    await db_session.flush()
    version = StrategyVersion(template_id=template.id, version="1.0.0")
    db_session.add(version)
    await db_session.flush()

    run = BacktestRun(
        strategy_version_id=version.id,
        underlying_name="NIFTY",
        data_source="SYNTHETIC",
        dataset_version="v1",
        software_version="test",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 2, 1),
        status="COMPLETED",
        is_synthetic=True,
    )
    orphan_run = BacktestRun(
        strategy_version_id=None,
        underlying_name="NIFTY",
        data_source="RECORDED",
        dataset_version="v1",
        software_version="test",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 2, 1),
        status="COMPLETED",
        is_synthetic=False,
    )
    db_session.add_all([run, orphan_run])
    await db_session.flush()

    def _trade(run_id: uuid.UUID, net: str) -> BacktestTrade:
        return BacktestTrade(
            backtest_run_id=run_id,
            trading_symbol="NIFTY26000CE",
            side="BUY",
            quantity=50,
            entry_ts=utc_now() - timedelta(days=3),
            exit_ts=utc_now() - timedelta(days=3),
            entry_price=Decimal("100"),
            exit_price=Decimal("110"),
            gross_pnl_inr=Decimal(net),
            charges_inr=Decimal("0"),
            slippage_inr=Decimal("0"),
            net_pnl_inr=Decimal(net),
            market_regime="BULLISH_TREND",
            exit_reason="TARGET",
        )

    db_session.add_all([_trade(run.id, "100"), _trade(run.id, "-50"), _trade(orphan_run.id, "25")])
    await db_session.commit()

    matrix = await build_suitability_matrix(db_session)
    strat = next(s for s in matrix["strategies"] if s["strategy_code"] == "LONG_CALL_MOMENTUM")
    cell = strat["backtest_cells"]["TREND_UP"]
    assert cell["n"] == 2
    assert cell["n_synthetic"] == 2
    assert cell["expectancy_inr"] == pytest.approx(25.0)
    assert cell["expectancy_r"] is None  # backtest trades record no R multiple
    assert cell["n_with_r"] == 0
    assert matrix["backtest_synthetic_trades"] == 2
    assert matrix["backtest_unknown_strategy_trades"] == 1

    unknown = next(s for s in matrix["strategies"] if s["strategy_code"] == "UNKNOWN_STRATEGY")
    assert unknown["backtest_cells"]["TREND_UP"]["n"] == 1


# ---------------------------------------------------------------- snapshots


@pytest.mark.asyncio
async def test_record_snapshot_throttles_and_history_reads_back(db_session) -> None:
    inputs = RegimeLabInputs(
        base_regime="BULLISH_TREND",
        bias="BULLISH",
        trend_strength=70.0,
        adx_14=30.0,
        plus_di=32.0,
        minus_di=13.0,
        choppiness=41.0,
        days_until_event=5,
    )
    first = await record_regime_lab_snapshot(db_session, underlying="NIFTY", inputs=inputs, source="API", commit=True)
    assert first is not None
    assert first.lab_regime == "TREND_UP"
    assert first.model_version == "regime-lab-v1"

    second = await record_regime_lab_snapshot(db_session, underlying="NIFTY", inputs=inputs, source="SCAN", commit=True)
    assert second is not None
    assert second.id == first.id  # throttled: existing snapshot returned

    history = await get_regime_history(db_session, underlying="NIFTY", days=7)
    assert history["count"] == 1
    assert history["snapshots"][0]["lab_regime"] == "TREND_UP"
    assert history["note"] is None

    empty = await get_regime_history(db_session, underlying="BANKNIFTY", days=7)
    assert empty["count"] == 0
    assert "No recorded snapshots yet" in (empty["note"] or "")


# --------------------------------------------------------------------- API


async def _bootstrap(client) -> dict[str, str]:
    res = await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "username": "regime_trader",
            "email": "regime_trader@example.com",
            "password": "RegimePass123!",
            "full_name": "Regime Trader",
        },
    )
    assert res.status_code == 201, res.text
    login = await client.post("/api/v1/auth/login", json={"identifier": "regime_trader", "password": "RegimePass123!"})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


@pytest.mark.asyncio
async def test_regime_lab_api_requires_auth(client) -> None:
    res = await client.get("/api/v1/tools/regime/suitability")
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_regime_lab_api_suitability_and_history(client) -> None:
    headers = await _bootstrap(client)

    res = await client.get("/api/v1/tools/regime/suitability", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["buckets"] == list(LAB_BUCKETS)
    assert body["min_cell_n"] == 30
    assert body["shadow_settled_total"] == 0
    assert body["excluded_unknown_regime"] == 0
    assert len(body["strategies"]) > 0
    first = body["strategies"][0]
    assert first["cells"]["TREND_UP"]["data_status"] == "INSUFFICIENT_DATA"
    assert first["cells"]["TREND_UP"]["expectancy_r"] is None

    res = await client.get("/api/v1/tools/regime/history?underlying=NIFTY&days=7", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["count"] == 0
    assert "No recorded snapshots yet" in body["note"]


@pytest.mark.asyncio
async def test_regime_lab_api_current(client) -> None:
    headers = await _bootstrap(client)
    res = await client.get("/api/v1/tools/regime/current?underlying=NIFTY", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["underlying"] == "NIFTY"
    assert body["model_version"] == "regime-lab-v1"
    assert body["calibrated"] is False
    assert set(body["probabilities"]) == set(LAB_BUCKETS)
    if body["status"] == "OK":
        assert abs(sum(body["probabilities"].values()) - 1.0) < 1e-6
        assert body["snapshot_ts"] is not None
        # The visit recorded a snapshot visible in history.
        hist = await client.get("/api/v1/tools/regime/history?underlying=NIFTY", headers=headers)
        assert hist.json()["count"] >= 1
