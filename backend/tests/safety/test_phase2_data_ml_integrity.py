"""Phase 2 regression & safety tests: data pipeline, quality scoring, calendar blocking & ML governance."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.brokers.angel_one.websocket import NormalizedTick
from app.brokers.base import BrokerCandle, BrokerQuote, DepthLevel
from app.brokers.factory import get_broker_adapter
from app.core.config import DataProvenance, get_settings
from app.intel.service import (
    is_event_risk_active,
    load_economic_calendar_entries,
    sync_economic_events_calendar,
)
from app.market_data.backfill import backfill_historical_candles
from app.market_data.corporate_actions import (
    apply_corporate_actions_to_bars,
    apply_pending_corporate_actions,
    upsert_corporate_action,
)
from app.market_data.ingestion.service import MarketDataService
from app.market_data.ingestion.streamer import AngelOneLiveStreamer
from app.market_data.quality.scoring import compute_symbol_data_quality, score_quote_continuity_and_book
from app.market_data.recorder import record_market_history_snapshot
from app.market_data.tick_store import MAX_WS_TOKENS_PER_SESSION, AsyncTickBatchWriter, enforce_ws_token_budget
from app.ml.features import OPTIONS_FEATURE_NAMES
from app.ml.models import (
    compute_file_sha256,
    current_ml_library_versions,
    evaluate_promotion_gate,
    get_delivery_meta_model,
    get_options_meta_model,
    log_ml_shadow_prediction,
    sign_artifact_metadata,
)
from app.ml.trainer import (
    _purged_walk_forward_train,
    build_option_chain_outcome_dataset,
    evaluate_shadow_model_performance,
)
from app.models.analytics import GreeksSnapshot
from app.models.market import (
    CorporateAction,
    Instrument,
    MarketCandle,
    MarketTick,
    OptionChainSnapshot,
    OptionContractHistory,
)
from app.models.market_intel import MarketEventEntry
from app.models.ml import MLShadowPrediction
from app.models.risk import RiskProfile
from app.risk.engine import DeterministicRiskEngine, RiskEvaluationInput
from app.strategies.base import StrategyLegBlueprint
from app.strategies.registry import STRATEGY_BY_CODE
from app.strategies.scoring import QuantEdgeContext, score_strategy_candidate


async def _bootstrap_admin_headers(client: AsyncClient) -> dict[str, str]:
    uname = f"phase2_{uuid.uuid4().hex[:6]}"
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": f"{uname}@aioptions.in",
            "username": uname,
            "full_name": "Phase 2 Admin",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": uname, "password": "StrongPassword#2026"},
    )
    if login.status_code != 200:
        await client.post(
            "/api/v1/auth/bootstrap",
            json={
                "email": "phase2_default@aioptions.in",
                "username": "phase2_admin",
                "full_name": "Phase 2 Admin",
                "password": "StrongPassword#2026",
            },
        )
        login = await client.post(
            "/api/v1/auth/login",
            json={"identifier": "phase2_admin", "password": "StrongPassword#2026"},
        )
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def _sample_risk_input(
    user_id: uuid.UUID,
    now_utc: datetime,
    *,
    data_quality_score: Decimal | None = Decimal("92.00"),
    data_quality_issues: list[str] | None = None,
    require_data_quality_score: bool = True,
    event_risk_active: bool = False,
    bid_price: Decimal = Decimal("149.50"),
    ask_price: Decimal = Decimal("150.50"),
) -> RiskEvaluationInput:
    return RiskEvaluationInput(
        user_id=user_id,
        execution_mode="PAPER",
        underlying_name="NIFTY",
        trading_symbol="NIFTY02JAN25000CE",
        instrument_active=True,
        is_eligible_fno=True,
        expiry_date=(now_utc + timedelta(days=5)).date(),
        lot_size=65,
        freeze_quantity=1800,
        side="BUY",
        is_defined_risk=True,
        is_multi_leg=False,
        entry_price=Decimal("150.00"),
        stop_loss_price=Decimal("120.00"),
        target_price=Decimal("210.00"),
        bid_price=bid_price,
        ask_price=ask_price,
        live_ltp=Decimal("150.00"),
        quote_ts_utc=now_utc - timedelta(milliseconds=350),
        quote_provenance=DataProvenance.LIVE.value,
        available_funds_inr=Decimal("200000.00"),
        required_margin_per_lot_inr=Decimal("12000.00"),
        margin_is_estimated=False,
        broker_healthy=True,
        compliance_gate_passed=True,
        event_risk_active=event_risk_active,
        data_quality_score=data_quality_score,
        data_quality_issues=data_quality_issues or [],
        require_data_quality_score=require_data_quality_score,
        now_utc=now_utc,
    )


def _sample_profile(user_id: uuid.UUID) -> RiskProfile:
    return RiskProfile(
        user_id=user_id,
        capital_inr=Decimal("2000000.00"),
        risk_per_trade_pct=Decimal("1.00"),
        max_risk_per_trade_pct=Decimal("2.00"),
        scalping_risk_pct=Decimal("1.00"),
        intraday_risk_pct=Decimal("1.00"),
        swing_risk_pct=Decimal("1.00"),
        daily_loss_limit_pct=Decimal("4.00"),
        weekly_loss_limit_pct=Decimal("8.00"),
        max_simultaneous_positions=4,
        consecutive_loss_pause_count=3,
        max_open_exposure_pct=Decimal("50.00"),
        allow_naked_short=False,
        allow_averaging_losers=False,
        max_bid_ask_spread_pct=Decimal("2.50"),
        kill_switch_active=False,
    )


def test_ws_token_budget_strict_1000_limit() -> None:
    tokens = [f"TOK{i}" for i in range(1250)]
    admitted, dropped = enforce_ws_token_budget(tokens)
    assert MAX_WS_TOKENS_PER_SESSION == 1000
    assert len(admitted) == 1000
    assert dropped == 250

    admitted_partial, dropped_partial = enforce_ws_token_budget(tokens[:50], existing_count=995)
    assert len(admitted_partial) == 5
    assert dropped_partial == 45

    streamer = AngelOneLiveStreamer()
    assert isinstance(streamer._tick_writer, AsyncTickBatchWriter)


async def test_async_tick_batch_writer_persists_market_ticks(db_session: AsyncSession) -> None:
    inst = Instrument(
        token="99926000",
        trading_symbol="NIFTY",
        underlying_name="NIFTY",
        exchange="NSE",
        instrument_type="INDEX",
        lot_size=65,
        tick_size=Decimal("0.05"),
        is_active=True,
    )
    db_session.add(inst)
    await db_session.flush()

    writer = AsyncTickBatchWriter(max_batch_size=50, flush_interval_seconds=0.1)
    now = datetime(2026, 12, 18, 5, 0, tzinfo=UTC)
    writer.enqueue(
        NormalizedTick(
            exchange="NSE",
            token="99926000",
            ltp=Decimal("25120.50"),
            bid_price=Decimal("25120.00"),
            ask_price=Decimal("25121.00"),
            bid_qty=100,
            ask_qty=120,
            volume=50000,
            open_interest=0,
            exchange_ts_utc=now,
            sequence_no=1,
        )
    )
    # Unknown token must be skipped cleanly without failing batch
    writer.enqueue(
        NormalizedTick(
            exchange="NSE",
            token="UNKNOWN",
            ltp=Decimal("100.00"),
            volume=0,
            open_interest=None,
            bid_price=None,
            ask_price=None,
            exchange_ts_utc=now,
            sequence_no=None,
        )
    )
    written = await writer.flush(db_session)
    assert written == 1

    saved = (await db_session.scalars(select(MarketTick).where(MarketTick.instrument_id == inst.id))).all()
    assert len(saved) == 1
    assert saved[0].ltp == Decimal("25120.50")


async def test_1m_option_chain_recorder_greeks_and_volatility_history(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    # E6: the mock broker produces PAPER-provenance chains, which the recorder
    # now skips unless paper recording is explicitly enabled.
    from app.core.config import apply_runtime_overrides, clear_runtime_overrides

    apply_runtime_overrides(record_paper_chains=True)
    try:
        await _recorder_greeks_history_body(client, db_session)
    finally:
        clear_runtime_overrides()


async def _recorder_greeks_history_body(client: AsyncClient, db_session: AsyncSession) -> None:
    broker = get_broker_adapter()
    mkt = MarketDataService(broker)
    await mkt.ensure_instruments_synced(db_session)

    # Record at 1m resolution during NSE trading hours (10:15 IST = 04:45 UTC)
    rec_ts = datetime(2026, 12, 18, 4, 45, 22, tzinfo=UTC)
    res = await record_market_history_snapshot(
        db_session,
        broker,
        underlyings=("NIFTY", "BANKNIFTY", "FINNIFTY", "RELIANCE"),
        timeframe="1m",
        now_override_utc=rec_ts,
    )
    assert res["chains_saved"] >= 3
    assert res["contracts_saved"] > 0
    assert res["greeks_saved"] > 0

    snaps = (await db_session.scalars(select(OptionChainSnapshot))).all()
    assert any(s.underlying_name == "NIFTY" and s.snapshot_ts.second == 0 for s in snaps)

    hist_rows = (
        await db_session.scalars(select(OptionContractHistory).where(OptionContractHistory.timeframe == "1m"))
    ).all()
    assert len(hist_rows) > 0
    assert any(r.bid_price is not None and r.ask_price is not None for r in hist_rows)

    greeks_rows = (await db_session.scalars(select(GreeksSnapshot))).all()
    assert len(greeks_rows) > 0

    analytics = AnalyticsService(broker)
    vol_snap = await analytics.get_volatility(db_session, "NIFTY")
    assert vol_snap["atm_iv_pct"] is not None
    assert vol_snap["near_expiry_iv_pct"] is not None

    history = await analytics.get_volatility_history(db_session, "NIFTY", days=30)
    assert history["samples"] >= 1
    assert history["greeks_snapshots_count"] >= 1

    headers = await _bootstrap_admin_headers(client)
    api_res = await client.get("/api/v1/analytics/volatility/history?symbol=NIFTY", headers=headers)
    assert api_res.status_code == 200
    assert len(api_res.json()["series"]) >= 1


async def test_data_quality_scoring_and_r03_r04_fail_closed(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    now = datetime(2026, 12, 18, 5, 0, tzinfo=UTC)  # 10:30 IST
    healthy_candles = [
        MarketCandle(
            candle_ts=now - timedelta(minutes=5 * i),
            instrument_id=uuid.uuid4(),
            timeframe="5m",
            open_price=Decimal("25000"),
            high_price=Decimal("25020"),
            low_price=Decimal("24990"),
            close_price=Decimal("25010"),
            volume=1000,
            provenance="LIVE",
        )
        for i in range(6)
    ]
    healthy_quote = BrokerQuote(
        exchange="NFO",
        token="111",
        trading_symbol="NIFTY02JAN25000CE",
        ltp=Decimal("150.00"),
        bid_price=Decimal("149.80"),
        ask_price=Decimal("150.20"),
        bids=[DepthLevel(price=Decimal("149.80"), quantity=65)],
        asks=[DepthLevel(price=Decimal("150.20"), quantity=65)],
        quote_ts_utc=now - timedelta(milliseconds=250),
        provenance=DataProvenance.LIVE,
    )
    ok_score = score_quote_continuity_and_book(
        "NIFTY02JAN25000CE",
        healthy_candles,
        healthy_quote,
        now_utc=now,
    )
    assert ok_score.is_healthy is True
    assert ok_score.overall_score >= Decimal("80.00")

    crossed_quote = BrokerQuote(
        exchange="NFO",
        token="111",
        trading_symbol="NIFTY02JAN25000CE",
        ltp=Decimal("150.00"),
        bid_price=Decimal("152.00"),
        ask_price=Decimal("149.00"),
        quote_ts_utc=now - timedelta(milliseconds=200),
        provenance=DataProvenance.LIVE,
    )
    crossed_score = score_quote_continuity_and_book(
        "NIFTY02JAN25000CE",
        healthy_candles,
        crossed_quote,
        now_utc=now,
    )
    assert crossed_score.book_valid is False
    assert crossed_score.is_healthy is False
    assert "CROSSED_BID_ASK" in crossed_score.issues

    # Continuity gap detection during intra-session hours
    gapped_candles = [
        MarketCandle(
            candle_ts=datetime(2026, 12, 18, 4, 0, tzinfo=UTC) + timedelta(minutes=30 * i),
            instrument_id=uuid.uuid4(),
            timeframe="5m",
            open_price=Decimal("25000"),
            high_price=Decimal("25020"),
            low_price=Decimal("24990"),
            close_price=Decimal("25010"),
            volume=1000,
            provenance="LIVE",
        )
        for i in range(6)
    ]
    gapped_score = score_quote_continuity_and_book(
        "NIFTY",
        gapped_candles,
        healthy_quote,
        expected_interval_seconds=300,
        now_utc=now,
    )
    assert gapped_score.gap_count >= 4
    assert "GAP_DEGRADED" in gapped_score.issues

    # Wire into DeterministicRiskEngine R03 / R04 fail-closed checks
    user_id = uuid.uuid4()
    profile = _sample_profile(user_id)
    engine = DeterministicRiskEngine()

    passed_res = engine.evaluate(profile, _sample_risk_input(user_id, now))
    assert passed_res.passed is True

    # Degraded quality score or CROSSED_BID_ASK fails R04 even if quote LTP is fresh
    bad_qual = engine.evaluate(
        profile,
        _sample_risk_input(
            user_id,
            now,
            data_quality_score=Decimal("32.00"),
            data_quality_issues=["CROSSED_BID_ASK"],
        ),
    )
    assert bad_qual.passed is False
    assert "R04_BID_ASK_VALID" in bad_qual.failed_rules

    # Missing required data quality score fails R03 fail-closed
    missing_qual = engine.evaluate(
        profile,
        _sample_risk_input(user_id, now, data_quality_score=None, require_data_quality_score=True),
    )
    assert missing_qual.passed is False
    assert "R03_DATA_FRESHNESS" in missing_qual.failed_rules

    # Stale quote fails R03
    stale_req = _sample_risk_input(user_id, now)
    stale_req.quote_ts_utc = now - timedelta(seconds=30)
    stale_res = engine.evaluate(profile, stale_req)
    assert stale_res.passed is False
    assert "R03_DATA_FRESHNESS" in stale_res.failed_rules

    # Live DB helper & REST endpoint check
    await MarketDataService(get_broker_adapter()).ensure_instruments_synced(db_session)
    db_inst = await db_session.scalar(select(Instrument).where(Instrument.trading_symbol == "NIFTY"))
    db_qual = await compute_symbol_data_quality(
        db_session,
        instrument=db_inst,
        symbol="NIFTY",
        quote=healthy_quote,
        now_utc=now,
    )
    assert db_qual.symbol == "NIFTY"

    headers = await _bootstrap_admin_headers(client)
    q_res = await client.get("/api/v1/market/quality/NIFTY", headers=headers)
    assert q_res.status_code == 200
    assert q_res.json()["symbol"] == "NIFTY"


async def test_nightly_backfill_and_corporate_action_idempotency(db_session: AsyncSession) -> None:
    broker = get_broker_adapter()
    await MarketDataService(broker).ensure_instruments_synced(db_session)

    # Pure helper check: 2:1 split before ex_date (0.5x prices, 2x volume)
    bars = [
        BrokerCandle(
            candle_ts_utc=datetime(2026, 12, 10, 9, 30, tzinfo=UTC),
            open_price=Decimal("1000.00"),
            high_price=Decimal("1020.00"),
            low_price=Decimal("990.00"),
            close_price=Decimal("1010.00"),
            volume=100,
        ),
        BrokerCandle(
            candle_ts_utc=datetime(2026, 12, 16, 9, 30, tzinfo=UTC),
            open_price=Decimal("505.00"),
            high_price=Decimal("510.00"),
            low_price=Decimal("500.00"),
            close_price=Decimal("508.00"),
            volume=200,
        ),
    ]
    adj_bars = apply_corporate_actions_to_bars(bars, [(date(2026, 12, 15), Decimal("0.500000"))])
    assert adj_bars[0].close_price == Decimal("505.00")
    assert adj_bars[0].volume == 200
    assert adj_bars[1].close_price == Decimal("508.00")

    # Seed RELIANCE spot candle & test DB idempotency
    rel_inst = await db_session.scalar(
        select(Instrument).where(Instrument.underlying_name == "RELIANCE", Instrument.instrument_type == "EQ")
    )
    assert rel_inst is not None
    pre_bar = MarketCandle(
        candle_ts=datetime(2026, 12, 11, 9, 30, tzinfo=UTC),
        instrument_id=rel_inst.id,
        timeframe="1D",
        open_price=Decimal("1200.00"),
        high_price=Decimal("1240.00"),
        low_price=Decimal("1190.00"),
        close_price=Decimal("1220.00"),
        volume=500,
        provenance="MOCK",
    )
    db_session.add(pre_bar)
    await db_session.flush()

    await upsert_corporate_action(
        db_session,
        underlying_name="RELIANCE",
        action_type="SPLIT",
        ex_date=date(2026, 12, 15),
        ratio_numerator=Decimal("2"),
        ratio_denominator=Decimal("1"),
    )
    first_apply = await apply_pending_corporate_actions(db_session, underlying_name="RELIANCE")
    assert first_apply["candles_adjusted"] >= 1

    await db_session.refresh(pre_bar)
    assert pre_bar.close_price == Decimal("610.00")
    assert pre_bar.volume == 1000
    assert pre_bar.adjustment_factor_applied == Decimal("0.500000")

    # Second call must be strictly idempotent (no double-adjustment)
    second_apply = await apply_pending_corporate_actions(db_session, underlying_name="RELIANCE")
    assert second_apply["candles_adjusted"] == 0
    await db_session.refresh(pre_bar)
    assert pre_bar.close_price == Decimal("610.00")

    ca_row = await db_session.scalar(select(CorporateAction).where(CorporateAction.underlying_name == "RELIANCE"))
    assert ca_row is not None and ca_row.applied is True

    # Nightly candle backfill executes cleanly & avoids duplicate bars
    bf_res = await backfill_historical_candles(
        db_session,
        broker,
        underlyings=("NIFTY",),
        timeframes=("1D",),
        lookback_days=7,
        pace_delay_seconds=0.0,
    )
    assert bf_res["inserted_candles"] >= 1
    assert "NIFTY:1D" in bf_res["processed_pairs"]


async def test_economic_calendar_sync_and_r14_event_blocking(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    entries = load_economic_calendar_entries()
    categories = {e["category"] for e in entries}
    assert {"RBI", "FOMC", "CPI", "BUDGET", "EARNINGS"}.issubset(categories)

    sync1 = await sync_economic_events_calendar(db_session)
    assert sync1["loaded_entries"] >= 1
    assert sync1["added"] >= 1
    sync2 = await sync_economic_events_calendar(db_session)
    assert sync2["added"] == 0  # idempotent upsert

    # Add deterministic scheduled EARNINGS event for RELIANCE only (05:00 UTC = 10:30 IST)
    now = datetime(2026, 12, 18, 5, 0, tzinfo=UTC)
    db_session.add(
        MarketEventEntry(
            title="Test RELIANCE Q3 Earnings",
            category="EARNINGS",
            event_date=date(2026, 12, 18),
            start_time_ist="10:15",
            end_time_ist="10:45",
            impact_level="HIGH",
            block_new_trades=True,
            affected_symbols=["RELIANCE"],
            source="MANUAL",
            is_active=True,
        )
    )
    await db_session.commit()

    rel_blocked, rel_reasons = await is_event_risk_active(db_session, now_utc=now, underlying_name="RELIANCE")
    tcs_blocked, _ = await is_event_risk_active(db_session, now_utc=now, underlying_name="TCS")
    assert rel_blocked is True
    assert any(r["category"] == "EARNINGS" for r in rel_reasons)
    assert tcs_blocked is False

    # R14 rejects when event_risk_active=True
    uid = uuid.uuid4()
    risk_out = DeterministicRiskEngine().evaluate(
        _sample_profile(uid),
        _sample_risk_input(uid, now, event_risk_active=True),
    )
    assert risk_out.passed is False
    assert "R14_EXPIRY_AND_EVENT_RISK" in risk_out.failed_rules

    headers = await _bootstrap_admin_headers(client)
    api_sync = await client.post("/api/v1/intel/events/sync-calendar", headers=headers)
    assert api_sync.status_code == 200
    assert api_sync.json()["loaded_entries"] >= 1


async def test_ml_sha256_shadow_mode_and_promotion_gate(
    tmp_path: Path, monkeypatch, db_session: AsyncSession
) -> None:
    # 1. Committed repository artifacts are SHA-256 verified, warning-free, and strictly shadow-only
    for model in (get_options_meta_model(), get_delivery_meta_model()):
        model.invalidate()
        md = model.get_metadata()
        assert md["checksum_verified"] is True
        assert md["shadow_only"] is True
        assert md["promoted"] is False
        assert model._unpickle_warnings == []
        libs = current_ml_library_versions()
        assert md["library_versions"]["scikit-learn"] == libs["scikit-learn"]
        assert md["library_versions"]["lightgbm"] == libs["lightgbm"]
        assert md["library_versions"]["joblib"] == libs["joblib"]

    # 2. Tampered .joblib fails closed via SHA-256 verification before unpickling
    rng = np.random.default_rng(17)
    n = 480
    n_feat = len(OPTIONS_FEATURE_NAMES)
    x = rng.normal(0.0, 1.0, size=(n, n_feat)).astype(np.float32)
    sig = 1.9 * x[:, 0] - 1.1 * x[:, 4] + 0.6 * x[:, 11] + rng.normal(0.0, 0.3, size=n)
    y = (sig > 0.0).astype(np.int32)
    net_r = np.where(y == 1, 1.5, -1.0).astype(np.float32)
    # Spread samples across trading days for day-grouped purged CV.
    day_idx = np.arange(n) // 24
    ts = 1767225600 + day_idx * 86400 + (np.arange(n) % 24) * 600

    # Candle proxy labels MUST stay shadow_only=True, promoted=False
    proxy_res = _purged_walk_forward_train(
        x=x,
        y=y,
        ts=ts,
        net_r=net_r,
        feature_names=OPTIONS_FEATURE_NAMES,
        artifact_name="options_meta_lgbm",
        model_dir=tmp_path,
        label_source="underlying_candle_proxy",
        provenance_source="market_candles",
        label_definition="candle proxy",
        shadow_eval={"shadow_days": 35, "evaluated_predictions": 100, "expectancy_delta_inr": 250.0},
    )
    assert proxy_res["promoted"] is False
    assert proxy_res["shadow_only"] is True
    assert "LABELS_NOT_FROM_OPTION_CHAIN" in proxy_res["promotion_blockers"]

    monkeypatch.setenv("ML_MODEL_DIR", str(tmp_path))
    get_settings.cache_clear()
    opt_model = get_options_meta_model()
    opt_model.invalidate()

    pos_vec = np.zeros(n_feat, dtype=np.float32)
    pos_vec[0] = 2.5
    pos_vec[4] = -2.0
    neg_vec = np.zeros(n_feat, dtype=np.float32)
    neg_vec[0] = -2.5
    neg_vec[4] = 2.0

    # Shadow model runs & logs prediction cleanly WITHOUT altering fallback POP or quality_delta
    p_hi = opt_model.predict_one(pos_vec, fallback_prob_pct=52.0)
    p_lo = opt_model.predict_one(neg_vec, fallback_prob_pct=52.0)
    assert p_hi.checksum_verified is True
    assert p_hi.shadow_mode is True
    assert p_hi.model_active is False
    assert p_hi.win_prob_pct == 52.0
    assert p_lo.win_prob_pct == 52.0
    assert p_hi.quality_delta == 0.0
    assert p_hi.shadow_win_prob_pct is not None and p_lo.shadow_win_prob_pct is not None
    assert p_hi.shadow_win_prob_pct > p_lo.shadow_win_prob_pct

    spec = next(iter(STRATEGY_BY_CODE.values()))
    dummy_leg = StrategyLegBlueprint(
        token="1001",
        trading_symbol="NIFTY25000CE",
        option_type="CE",
        side="BUY",
        strike_price=Decimal("25000"),
        expiry_date=date.today() + timedelta(days=2),
        lot_size=65,
        lots=1,
        entry_price=Decimal("120.00"),
        bid_price=Decimal("119.50"),
        ask_price=Decimal("120.50"),
        liquidity_score=Decimal("85.0"),
        delta=Decimal("0.50"),
        gamma=Decimal("0.002"),
        theta=Decimal("-12.0"),
        vega=Decimal("11.0"),
    )
    ctx_hi = QuantEdgeContext(
        spot_price=Decimal("25000"),
        adx_14=Decimal("26.0"),
        ml_model_active=p_hi.model_active,
        ml_win_prob_pct=p_hi.win_prob_pct,
        ml_quality_delta=p_hi.quality_delta,
    )
    ctx_lo = QuantEdgeContext(
        spot_price=Decimal("25000"),
        adx_14=Decimal("26.0"),
        ml_model_active=p_lo.model_active,
        ml_win_prob_pct=p_lo.win_prob_pct,
        ml_quality_delta=p_lo.quality_delta,
    )
    s_hi = score_strategy_candidate(
        spec=spec,
        market_regime="TRENDING_UP",
        legs=[dummy_leg],
        reward_to_risk=Decimal("2.0"),
        atm_iv_pct=Decimal("14.0"),
        hv_20_pct=Decimal("13.0"),
        direction="BULLISH",
        quant_context=ctx_hi,
    )
    s_lo = score_strategy_candidate(
        spec=spec,
        market_regime="TRENDING_UP",
        legs=[dummy_leg],
        reward_to_risk=Decimal("2.0"),
        atm_iv_pct=Decimal("14.0"),
        hv_20_pct=Decimal("13.0"),
        direction="BULLISH",
        quant_context=ctx_lo,
    )
    assert s_hi.total_score == s_lo.total_score

    # Log shadow prediction row in DB & evaluate >=4 week shadow report.
    # H3: evidence is filtered to the artifact's model_version, settled
    # against candidate structures, and filtered at the artifact's
    # decision_threshold; shadow_days counts distinct IST days.
    old_ts = datetime(2026, 11, 1, 5, 0, tzinfo=UTC)
    await log_ml_shadow_prediction(
        db_session,
        artifact_name="options_meta_lgbm",
        prediction=p_hi,
        underlying_name="NIFTY",
        strategy_code="LONG_CALL",
        feature_ts=old_ts,
    )
    shadow_row = (
        await db_session.scalars(select(MLShadowPrediction).where(MLShadowPrediction.underlying_name == "NIFTY"))
    ).first()
    assert shadow_row is not None
    artifact_version = shadow_row.model_version
    for i in range(30):
        win = i % 2 == 0
        db_session.add(
            MLShadowPrediction(
                artifact_name="options_meta_lgbm",
                model_version=artifact_version,
                underlying_name="NIFTY",
                strategy_code="LONG_CALL",
                direction="BULLISH",
                feature_ts=old_ts + timedelta(days=i),
                predicted_prob_pct=Decimal("75.00") if win else Decimal("32.00"),
                raw_prob=Decimal("0.750000") if win else Decimal("0.320000"),
                shadow_only=True,
                model_active=False,
                features_payload={"evaluation_basis": "CANDIDATE_STRUCTURES"},
                realized_pnl_inr=Decimal("1500.00") if win else Decimal("-600.00"),
                realized_label=1 if win else 0,
                outcome_evaluated=True,
            )
        )
    await db_session.commit()
    shadow_perf = await evaluate_shadow_model_performance(db_session, artifact_name="options_meta_lgbm")
    assert shadow_perf["model_version"] == artifact_version
    assert shadow_perf["evaluation_basis"] == "CANDIDATE_STRUCTURES"
    assert shadow_perf["shadow_days"] >= 28
    assert shadow_perf["expectancy_delta_inr"] > 0

    # OptionChainSnapshot outcome labeling test (ensures real bid/ask label construction works)
    inst_spot = Instrument(
        token="99926000",
        trading_symbol="NIFTY",
        underlying_name="NIFTY",
        exchange="NSE",
        instrument_type="INDEX",
        lot_size=65,
        tick_size=Decimal("0.05"),
        is_active=True,
    )
    db_session.add(inst_spot)
    await db_session.flush()
    t0 = datetime(2026, 12, 18, 4, 30, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=30)
    db_session.add_all(
        [
            OptionChainSnapshot(
                snapshot_ts=t0,
                underlying_instrument_id=inst_spot.id,
                underlying_name="NIFTY",
                expiry_date=date(2026, 12, 24),
                spot_price=Decimal("25000.00"),
                atm_strike=Decimal("25000.00"),
                pcr_oi=Decimal("1.15"),
                pcr_volume=Decimal("1.10"),
                chain_payload={
                    "atm_iv": 13.5,
                    "iv_skew_25d": -1.2,
                    "strikes": [
                        {
                            "strike_price": "25000",
                            "CE": {"strike_price": "25000", "bid_price": 98.0, "ask_price": 100.0, "ltp": 99.0},
                        }
                    ],
                },
                provenance="LIVE",
            ),
            OptionChainSnapshot(
                snapshot_ts=t1,
                underlying_instrument_id=inst_spot.id,
                underlying_name="NIFTY",
                expiry_date=date(2026, 12, 24),
                spot_price=Decimal("25120.00"),
                atm_strike=Decimal("25100.00"),
                pcr_oi=Decimal("1.20"),
                pcr_volume=Decimal("1.15"),
                chain_payload={
                    "atm_iv": 13.8,
                    "iv_skew_25d": -1.0,
                    "strikes": [
                        {
                            "strike_price": "25000",
                            "CE": {"strike_price": "25000", "bid_price": 140.0, "ask_price": 142.0, "ltp": 141.0},
                        }
                    ],
                },
                provenance="LIVE",
            ),
        ]
    )
    await db_session.flush()
    dx, dy, _, dr, dmeta = await build_option_chain_outcome_dataset(db_session, horizon_minutes=30)
    assert dx.shape[0] == 1
    assert int(dy[0]) == 1
    assert float(dr[0]) > 0.0
    assert dmeta["label_source"] == "option_chain_snapshots"

    # Promotion gate strict boundary assertions (A1: Brier skill + evaluated
    # floor + HMAC signature are also required).
    monkeypatch.setenv("ML_ARTIFACT_HMAC_KEY", "phase2-test-hmac-key")
    get_settings.cache_clear()
    base_meta = sign_artifact_metadata(
        {
            "label_source": "option_chain_snapshots",
            "provenance": {
                "source": "option_chain_snapshots",
                "date_range": "2026-11..2026-12",
                "label_definition": "30m",
            },
            "oos_roc_auc": 0.549,
            "oos_brier_score": 0.20,
            "baseline_win_rate_pct": 30.0,
            "oos_profit_factor": 1.35,
            "shadow_eval": {
                "shadow_days": 30,
                "evaluated_predictions": 40,
                "candidate_settled_predictions": 40,
                "evaluation_basis": "CANDIDATE_STRUCTURES",
                "expectancy_delta_inr": 150.0,
            },
            "shadow_only": False,
        }
    )
    ok_low_auc, b_low_auc = evaluate_promotion_gate(base_meta)
    assert ok_low_auc is False and any("OOS_AUC_BELOW" in b for b in b_low_auc)

    ok_short_win, b_short_win = evaluate_promotion_gate(
        sign_artifact_metadata(
            {
                **base_meta,
                "oos_roc_auc": 0.62,
                "shadow_eval": {
                    "shadow_days": 20,
                    "evaluated_predictions": 40,
                    "candidate_settled_predictions": 40,
                    "evaluation_basis": "CANDIDATE_STRUCTURES",
                    "expectancy_delta_inr": 150.0,
                },
            }
        )
    )
    assert ok_short_win is False and "SHADOW_WINDOW_UNDER_28_DAYS" in b_short_win

    ok_full, b_full = evaluate_promotion_gate(sign_artifact_metadata({**base_meta, "oos_roc_auc": 0.62}))
    assert ok_full is True and b_full == []

    # Unsigned metadata can never promote under A1.
    unsigned = {**base_meta, "oos_roc_auc": 0.62}
    unsigned.pop("artifact_signature", None)
    ok_unsigned, b_unsigned = evaluate_promotion_gate(unsigned)
    assert ok_unsigned is False and "ARTIFACT_SIGNATURE_MISSING_OR_INVALID" in b_unsigned

    # Tamper .joblib bytes -> SHA-256 verification MUST fail closed before unpickling
    jpath = tmp_path / "options_meta_lgbm.joblib"
    mpath = tmp_path / "options_meta_lgbm.meta.json"
    orig_meta = json.loads(mpath.read_text(encoding="utf-8"))
    assert orig_meta["sha256"] == compute_file_sha256(jpath)
    jpath.write_bytes(b"corrupted-or-tampered-bytes")
    opt_model.invalidate()
    tampered_pred = opt_model.predict_one(pos_vec, fallback_prob_pct=50.0)
    assert tampered_pred.checksum_verified is False
    assert tampered_pred.model_active is False
    assert tampered_pred.win_prob_pct == 50.0

    # Clean up test Settings override
    get_settings.cache_clear()
