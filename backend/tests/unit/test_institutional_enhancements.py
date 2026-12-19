"""Institutional Automation enhancement tests (E1–E8).

Covers: participant-OI persistence/positioning, trading-day staleness and
sync health, the single FII vote, unified event-calendar blocking, intraday
ΔOI/basis proxies, real breadth + provenance-gated vetoes, and removal of
fabricated fallbacks (max-pain points, keyword sentiment defaults, offline
hash features).
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from app.core.time_utils import IST
from app.intel.service import (
    _parse_nse_cash_payload,
    _parse_nse_participant_oi_csv,
    compute_fii_positioning,
    compute_flow_score,
    get_fii_dii_sync_health,
    get_intel_context,
    import_fii_dii_csv,
    sync_nse_fii_dii,
    trading_days_between,
    upsert_fii_dii_snapshot_record,
    validate_flow_crore,
)
from app.models.market import OptionChainSnapshot
from app.models.market_intel import FiiDiiSnapshot


def _row(
    trade_date: date,
    *,
    fii_cash: str = "0.00",
    dii_cash: str = "0.00",
    fut_net: int | None = None,
    opt_bullish: int | None = None,
) -> FiiDiiSnapshot:
    row = FiiDiiSnapshot(
        trade_date=trade_date,
        fii_net_cash_inr=Decimal(fii_cash),
        dii_net_cash_inr=Decimal(dii_cash),
        fii_index_fut_net_inr=Decimal("0.00"),
        fii_index_opt_net_inr=Decimal("0.00"),
        net_bias="NEUTRAL",
        notes="test",
    )
    if fut_net is not None:
        row.fii_idx_fut_net_contracts = fut_net
        row.fii_idx_fut_long_contracts = max(fut_net, 0) + 100_000
        row.fii_idx_fut_short_contracts = 100_000
        row.participant_oi_source = "NSE_PARTICIPANT_OI"
    if opt_bullish is not None:
        row.fii_idx_opt_net_bullish_contracts = opt_bullish
    return row


# ---------------------------------------------------------------- E1 / E2


def test_trading_days_between_weekend() -> None:
    friday = date(2026, 12, 18)
    monday = date(2026, 12, 21)
    assert trading_days_between(friday, monday) == 1
    assert trading_days_between(friday, friday) == 0
    assert trading_days_between(monday, friday) == 0
    assert trading_days_between(date(2026, 12, 15), monday) == 4


def test_validate_flow_crore() -> None:
    validate_flow_crore(Decimal("5000.00"), field="x")
    with pytest.raises(ValueError):
        validate_flow_crore(Decimal("999999999"), field="x")


def test_parse_cash_payload_dedupes_and_rejects_future() -> None:
    payload = [
        {"category": "FII/FPI", "date": "18-Dec-2026", "buyValue": "1", "sellValue": "2", "netValue": "-100.00"},
        {"category": "FII/FPI", "date": "18-Dec-2026", "buyValue": "1", "sellValue": "2", "netValue": "999.00"},
        {"category": "DII", "date": "18-Dec-2026", "buyValue": "1", "sellValue": "2", "netValue": "50.00"},
    ]
    parsed = _parse_nse_cash_payload(payload, today_ist=date(2026, 12, 18))
    assert parsed["fii_net_cash_inr"] == Decimal("-100.00")  # first wins
    assert parsed["dii_net_cash_inr"] == Decimal("50.00")

    future = [
        {"category": "FII/FPI", "date": "19-Dec-2026", "buyValue": "1", "sellValue": "2", "netValue": "-100.00"},
    ]
    assert _parse_nse_cash_payload(future, today_ist=date(2026, 12, 18)) is None


def test_parse_participant_oi_csv() -> None:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Client Type",
            "Future Index Long",
            "Future Index Short",
            "Option Index Call Long",
            "Option Index Call Short",
            "Option Index Put Long",
            "Option Index Put Short",
        ]
    )
    writer.writerow(["FII", "150000", "100000", "80000", "60000", "30000", "50000"])
    writer.writerow(["Client", "1", "2", "3", "4", "5", "6"])
    parsed = _parse_nse_participant_oi_csv(buf.getvalue())
    assert parsed["fii_idx_fut_net_contracts"] == 50_000
    assert parsed["fii_idx_opt_net_bullish_contracts"] == (80_000 - 60_000) - (30_000 - 50_000)


def test_positioning_unavailable_without_oi() -> None:
    rows = [_row(date(2026, 12, 18)), _row(date(2026, 12, 17))]
    pos = compute_fii_positioning(rows)
    assert pos["status"] == "UNAVAILABLE"
    assert pos["bucket"] == "UNAVAILABLE"


def test_positioning_buckets_and_zscore() -> None:
    base = date(2026, 12, 18)
    rows = [_row(base - timedelta(days=i), fut_net=-10_000 - i * 1_000) for i in range(15)]
    pos = compute_fii_positioning(rows)
    assert pos["status"] == "AVAILABLE"
    # Net short shrinking toward zero day over day -> short covering.
    assert pos["bucket"] == "SHORT_COVERING"
    assert pos["net_zscore_60"] is not None
    assert pos["day_change_contracts"] == 1_000

    build = [_row(base - timedelta(days=i), fut_net=-20_000 + i * 1_000) for i in range(5)]
    assert compute_fii_positioning(build)["bucket"] == "SHORT_BUILDUP"


def test_flow_score_scaling() -> None:
    base = date(2026, 12, 18)
    rows = [_row(base - timedelta(days=i), fii_cash="-500.00") for i in range(5)]
    flow = compute_flow_score(rows)
    assert flow["cum_5d_net_cr"] == "-2500.00"
    assert flow["flow_score"] == -1.0
    mild = compute_flow_score([_row(base, fii_cash="250.00")])
    assert mild["flow_score"] == pytest.approx(0.1)


@pytest.mark.asyncio
async def test_upsert_persists_and_preserves_participant_oi(db_session) -> None:
    row, created = await upsert_fii_dii_snapshot_record(
        db_session,
        trade_date=date(2026, 12, 18),
        fii_cash=Decimal("-100.00"),
        dii_cash=Decimal("50.00"),
        fii_fut=Decimal("0.00"),
        fii_opt=Decimal("0.00"),
        notes="test",
        participant_oi={
            "fii_idx_fut_long": 150_000,
            "fii_idx_fut_short": 100_000,
            "fii_idx_fut_net_contracts": 50_000,
            "fii_idx_opt_net_bullish_contracts": 40_000,
        },
        participant_oi_source="NSE_PARTICIPANT_OI",
    )
    assert created
    assert row.fii_idx_fut_net_contracts == 50_000

    # Re-upsert without OI must preserve, never zero-fill.
    row2, _ = await upsert_fii_dii_snapshot_record(
        db_session,
        trade_date=date(2026, 12, 18),
        fii_cash=Decimal("-200.00"),
        dii_cash=Decimal("60.00"),
        fii_fut=Decimal("0.00"),
        fii_opt=Decimal("0.00"),
        notes="test2",
    )
    assert row2.fii_idx_fut_net_contracts == 50_000

    with pytest.raises(ValueError):
        await upsert_fii_dii_snapshot_record(
            db_session,
            trade_date=date(2026, 12, 18),
            fii_cash=Decimal("999999999"),
            dii_cash=Decimal("0"),
            fii_fut=Decimal("0"),
            fii_opt=Decimal("0"),
            notes="bad",
        )


@pytest.mark.asyncio
async def test_intel_context_trading_day_staleness(db_session, monkeypatch) -> None:
    # Monday 09:30 IST == 04:00 UTC.
    monkeypatch.setattr("app.intel.service.utc_now", lambda: datetime(2026, 12, 21, 4, 0, tzinfo=UTC))
    db_session.add(_row(date(2026, 12, 18), fii_cash="-500.00", fut_net=-10_000))
    await db_session.commit()
    ctx = await get_intel_context(db_session)
    fii = ctx["fii_dii"]
    assert fii["status"] == "AVAILABLE"  # Friday data is 1 trading day old on Monday
    assert fii["age_trading_days"] == 1
    assert fii["flow_score"] is not None
    assert fii["positioning"]["status"] == "AVAILABLE"
    assert ctx["sync_health"]["stale_alert"] is False


@pytest.mark.asyncio
async def test_intel_context_stale_blocks_directional_use(db_session, monkeypatch) -> None:
    monkeypatch.setattr("app.intel.service.utc_now", lambda: datetime(2026, 12, 21, 4, 0, tzinfo=UTC))
    db_session.add(_row(date(2026, 12, 14), fii_cash="-500.00", fut_net=-10_000))
    await db_session.commit()
    ctx = await get_intel_context(db_session)
    fii = ctx["fii_dii"]
    assert fii["status"] == "STALE"
    assert fii["flow_score"] is None
    assert fii["positioning"]["status"] == "STALE"
    assert ctx["sync_health"]["stale_alert"] is True


@pytest.mark.asyncio
async def test_sync_persists_participant_oi(db_session) -> None:
    cash_payload = [
        {"category": "FII/FPI", "date": "18-Dec-2026", "buyValue": "100", "sellValue": "200", "netValue": "-100.00"},
        {"category": "DII", "date": "18-Dec-2026", "buyValue": "150", "sellValue": "100", "netValue": "50.00"},
    ]
    csv_text = (
        "Client Type,Future Index Long,Future Index Short,Option Index Call Long,"
        "Option Index Call Short,Option Index Put Long,Option Index Put Short\n"
        "FII,150000,100000,80000,60000,30000,50000\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "fiidiiTradeReact" in str(request.url):
            return httpx.Response(200, json=cash_payload)
        if "fao_participant_oi" in str(request.url):
            return httpx.Response(200, text=csv_text)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    res = await sync_nse_fii_dii(db_session, transport=transport)
    assert res["synced"] is True
    assert res["participant_oi_persisted"] is True
    assert res["participant_oi"]["fii_idx_fut_net_contracts"] == 50_000
    assert get_fii_dii_sync_health()["consecutive_sync_failures"] == 0


@pytest.mark.asyncio
async def test_csv_import_skips_bad_rows(db_session) -> None:
    text = (
        "trade_date,fii_net_cash_inr,dii_net_cash_inr\n"
        "2026-12-18,-100.00,50.00\n"
        "not-a-date,1,2\n"
        "2026-12-17,999999999,1\n"
        "2026-12-16,10.00,20.00\n"
    )
    import uuid

    res = await import_fii_dii_csv(db_session, csv_text=text, user_id=uuid.uuid4())
    assert res["imported_rows"] == 2
    assert res["skipped_rows"] == 2
    assert len(res["errors"]) == 2


# --------------------------------------------------------------------- E4


def test_unified_event_window_blocking() -> None:
    from app.intel.event_engine import event_hard_block_active
    from app.models.market_intel import MarketEventEntry

    timed = MarketEventEntry(
        title="RBI MPC Decision",
        category="RBI",
        event_date=date(2026, 12, 21),
        start_time_ist="10:00",
        end_time_ist="14:30",
        impact_level="HIGH",
        block_new_trades=True,
        affected_symbols=[],
        source="TEST",
        is_active=True,
    )
    inside = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    before = datetime(2026, 12, 21, 9, 0, tzinfo=IST)
    after = datetime(2026, 12, 21, 15, 5, tzinfo=IST)
    assert event_hard_block_active(timed, now_ist=inside, buffer_minutes=30) is True
    assert event_hard_block_active(timed, now_ist=before, buffer_minutes=30) is False
    assert event_hard_block_active(timed, now_ist=after, buffer_minutes=30) is False

    untimed = MarketEventEntry(
        title="Budget",
        category="BUDGET",
        event_date=date(2026, 12, 21),
        start_time_ist=None,
        end_time_ist=None,
        impact_level="HIGH",
        block_new_trades=True,
        affected_symbols=[],
        source="TEST",
        is_active=True,
    )
    assert event_hard_block_active(untimed, now_ist=before, buffer_minutes=30) is True


def test_generated_calendar_series() -> None:
    from app.intel.calendar_series import generate_macro_calendar_entries

    entries = generate_macro_calendar_entries(from_date=date(2026, 1, 1), horizon_days=730)
    titles = {e["title"] for e in entries}
    assert any("RBI" in t and "MPC" in t for t in titles)
    assert any("FOMC" in t for t in titles)
    assert any("CPI" in t for t in titles)
    assert any("Union Budget" in t for t in titles)
    rbi = [e for e in entries if "RBI" in e["title"]]
    assert len(rbi) == 12  # 6 per year x 2 years
    assert all(e["start_time_ist"] for e in rbi)
    cpi = [e for e in entries if "CPI" in e["title"]]
    assert all(e["block_new_trades"] is False for e in cpi)


def test_earnings_payload_parsing() -> None:
    from app.intel.calendar_series import parse_nse_board_meeting_payload

    payload = [
        {"symbol": "RELIANCE", "purpose": "Financial Results", "bm_date": "22-Jan-2027"},
        {"symbol": "TCS", "purpose": "Dividend", "bm_date": "10-Jan-2027"},
        {"symbol": "NOTFNO", "purpose": "Financial Results", "bm_date": "15-Jan-2027"},
    ]
    entries = parse_nse_board_meeting_payload(payload, fno_symbols={"RELIANCE", "TCS"})
    assert len(entries) == 1
    assert entries[0]["affected_symbols"] == ["RELIANCE"]
    assert entries[0]["block_new_trades"] is True


# --------------------------------------------------------------------- E5


def test_oi_buildup_classification() -> None:
    from app.intel.intraday_proxies import classify_oi_buildup

    assert classify_oi_buildup(spot_change=Decimal("10"), oi_change=500) == "LONG_BUILDUP"
    assert classify_oi_buildup(spot_change=Decimal("-10"), oi_change=500) == "SHORT_BUILDUP"
    assert classify_oi_buildup(spot_change=Decimal("10"), oi_change=-500) == "SHORT_COVERING"
    assert classify_oi_buildup(spot_change=Decimal("-10"), oi_change=-500) == "LONG_UNWINDING"
    assert classify_oi_buildup(spot_change=Decimal("0"), oi_change=500) == "FLAT"
    assert classify_oi_buildup(spot_change=Decimal("10"), oi_change=0) == "FLAT"


@pytest.mark.asyncio
async def test_intraday_proxies_from_snapshots(db_session) -> None:
    from app.intel.intraday_proxies import compute_intraday_institutional_proxies
    from app.models.market import Instrument

    inst = Instrument(
        exchange="NSE",
        token="26000",
        trading_symbol="NIFTY",
        underlying_name="NIFTY",
        instrument_type="INDEX",
    )
    db_session.add(inst)
    await db_session.flush()

    def snap(hour_utc: int, oi: float, spot: float, fwd: float) -> OptionChainSnapshot:
        strikes = [
            {
                "strike_price": 24500.0 + i * 50,
                "CE": {"open_interest": oi},
                "PE": {"open_interest": oi},
            }
            for i in range(-3, 4)
        ]
        return OptionChainSnapshot(
            underlying_instrument_id=inst.id,
            underlying_name="NIFTY",
            expiry_date=date(2026, 12, 22),
            spot_price=Decimal(str(spot)),
            atm_strike=Decimal("24500"),
            snapshot_ts=datetime(2026, 12, 21, hour_utc, 0, tzinfo=IST),
            chain_payload={"strikes": strikes, "synthetic_forward_price": fwd},
            provenance="LIVE",
        )

    db_session.add(snap(10, 1000.0, 24500.0, 24510.0))  # 10:00 IST
    db_session.add(snap(13, 1200.0, 24600.0, 24615.0))  # 13:00 IST
    await db_session.commit()

    proxies = await compute_intraday_institutional_proxies(
        db_session,
        underlying_name="NIFTY",
        now_utc=datetime(2026, 12, 21, 8, 0, tzinfo=UTC),
    )
    assert proxies["status"] == "AVAILABLE"
    assert proxies["oi_buildup"] == "LONG_BUILDUP"
    assert proxies["futures_basis_pts"] == pytest.approx(15.0)
    assert proxies["basis_source"] == "SYNTHETIC_FORWARD_PARITY"


@pytest.mark.asyncio
async def test_intraday_proxies_unavailable_without_snapshots(db_session) -> None:
    from app.intel.intraday_proxies import compute_intraday_institutional_proxies

    proxies = await compute_intraday_institutional_proxies(
        db_session,
        underlying_name="NIFTY",
        now_utc=datetime(2026, 12, 21, 8, 0, tzinfo=UTC),
    )
    assert proxies["status"] == "UNAVAILABLE"
    assert proxies["oi_buildup"] is None


# --------------------------------------------------------------- E3 / E6


def test_fii_vote_single_continuous_consumer() -> None:
    from app.strategies.registry import STRATEGY_BY_CODE
    from app.strategies.scoring import QuantEdgeContext, _evaluate_structure_fit

    spec = STRATEGY_BY_CODE["IRON_CONDOR"]
    # Flow score preferred over binary bias: bearish flow hurts a bullish
    # candidate even though the binary bias says BULLISH.
    bearish_flow = _evaluate_structure_fit(
        spec=spec,
        direction="BULLISH",
        ctx=QuantEdgeContext(fii_net_bias="BULLISH", fii_flow_score=-1.0),
    )
    binary_only = _evaluate_structure_fit(
        spec=spec,
        direction="BULLISH",
        ctx=QuantEdgeContext(fii_net_bias="BULLISH"),
    )
    assert bearish_flow < binary_only
    # Capped at +/-1.5 points on the continuous scale.
    strong = _evaluate_structure_fit(
        spec=spec,
        direction="BULLISH",
        ctx=QuantEdgeContext(fii_flow_score=1.0),
    )
    assert strong - bearish_flow == pytest.approx(3.0)
    # Neutral direction: no FII vote at all.
    neutral = _evaluate_structure_fit(
        spec=spec,
        direction="NEUTRAL",
        ctx=QuantEdgeContext(fii_flow_score=1.0),
    )
    assert neutral == pytest.approx(0.0)


def test_max_pain_earns_no_points() -> None:
    from app.strategies.registry import STRATEGY_BY_CODE
    from app.strategies.scoring import QuantEdgeContext, _evaluate_structure_fit

    spec = STRATEGY_BY_CODE["IRON_CONDOR"]
    near = _evaluate_structure_fit(
        spec=spec,
        direction="BULLISH",
        ctx=QuantEdgeContext(spot_price=Decimal("24500"), max_pain_strike=Decimal("24500")),
    )
    far = _evaluate_structure_fit(
        spec=spec,
        direction="BULLISH",
        ctx=QuantEdgeContext(spot_price=Decimal("24500"), max_pain_strike=Decimal("22000")),
    )
    assert near == far


def test_vetoes_require_live_provenance() -> None:
    from app.strategies.base import StrategyLegBlueprint
    from app.strategies.registry import STRATEGY_BY_CODE
    from app.strategies.scoring import QuantEdgeContext, _evaluate_macro_pulse_edge

    spec = STRATEGY_BY_CODE["IRON_CONDOR"]
    leg = StrategyLegBlueprint(
        token="1",
        trading_symbol="NIFTY22DEC2624500CE",
        option_type="CE",
        side="SELL",
        strike_price=Decimal("24500"),
        expiry_date=date(2026, 12, 22),
        lot_size=65,
        lots=1,
        entry_price=Decimal("100.00"),
        bid_price=Decimal("99.75"),
        ask_price=Decimal("100.25"),
        liquidity_score=Decimal("85.00"),
    )
    base = dict(
        vix_change_pct=Decimal("6.0"),
        constituent_breadth_score=-60.0,
    )
    _, live_vetoes = _evaluate_macro_pulse_edge(
        spec=spec,
        direction="BULLISH",
        legs=[leg],
        ctx=QuantEdgeContext(vix_provenance="LIVE", breadth_provenance="LIVE", **base),
    )
    assert "VIX_SPIKE_CREDIT_HAZARD" in live_vetoes
    mock_pts, mock_vetoes = _evaluate_macro_pulse_edge(
        spec=spec,
        direction="BULLISH",
        legs=[leg],
        ctx=QuantEdgeContext(vix_provenance="MOCK", breadth_provenance="MOCK", **base),
    )
    assert "VIX_SPIKE_CREDIT_HAZARD" not in mock_vetoes
    assert mock_pts < 0  # points penalty still applies


@pytest.mark.asyncio
async def test_market_pulse_breadth_honesty(db_session, monkeypatch) -> None:
    from app.intel import market_pulse
    from app.market_data.ingestion.service import MarketDataService

    async def no_sync(self, db):
        return None

    async def vix_quote(self, db, symbol):
        return {"ltp": 13.5, "prev_close": 13.0, "provenance": "LIVE"}

    monkeypatch.setattr(MarketDataService, "ensure_instruments_synced", no_sync)
    monkeypatch.setattr(MarketDataService, "get_quote_for_symbol", vix_quote)

    async def few_quotes(self, db, symbols):
        return {s: {"ltp": 100.0, "prev_close": 99.0, "provenance": "LIVE"} for s in symbols[:5]}

    monkeypatch.setattr(MarketDataService, "get_quotes_for_symbols", few_quotes)
    pulse = await market_pulse.get_market_pulse(db_session, object(), use_cache=False)
    assert pulse["constituent_breadth_score"] is None
    assert pulse["breadth_status"] == "UNAVAILABLE"
    assert pulse["constituent_bias"] == "UNAVAILABLE"

    async def many_quotes(self, db, symbols):
        out = {}
        for i, s in enumerate(symbols):
            out[s] = {
                "ltp": 101.0 if i < 30 else 99.0,
                "prev_close": 100.0,
                "provenance": "LIVE" if i < 40 else "DELAYED",
            }
        return out

    monkeypatch.setattr(MarketDataService, "get_quotes_for_symbols", many_quotes)
    pulse2 = await market_pulse.get_market_pulse(db_session, object(), use_cache=False)
    assert pulse2["constituent_breadth_score"] is not None
    assert pulse2["constituent_breadth_score"] > 0
    assert pulse2["breadth_provenance"] == "MIXED"
    assert pulse2["breadth_universe"] == "NIFTY50"
    assert pulse2["evaluated_count"] == 50


# --------------------------------------------------------------------- E8


def test_sentiment_bundle_none_when_no_data() -> None:
    from app.equity_delivery.sentiment_feeds import NewsAndSocialCollector

    bundle = NewsAndSocialCollector._score_bundle(
        symbol="TEST",
        headlines=[],
        social_posts=[],
        reddit_count=0,
        stocktwits_count=0,
        delivery_accumulation_score=50.0,
    )
    assert bundle.news_score is None
    assert bundle.social_score is None
    assert bundle.combined_sentiment_score is None
    assert bundle.source_status == "UNAVAILABLE"
    restored = type(bundle).from_dict(bundle.to_dict())
    assert restored.combined_sentiment_score is None


def test_sentiment_bundle_partial_components() -> None:
    from app.equity_delivery.sentiment_feeds import NewsAndSocialCollector

    headlines = [{"title": "Company wins large order, profit jumps", "source": "ET"}]
    bundle = NewsAndSocialCollector._score_bundle(
        symbol="TEST",
        headlines=headlines,
        social_posts=[],
        reddit_count=0,
        stocktwits_count=0,
        delivery_accumulation_score=60.0,
    )
    assert bundle.news_score is not None
    assert bundle.social_score is None
    assert bundle.combined_sentiment_score == bundle.news_score


def test_ensemble_excludes_missing_sentiment() -> None:
    from app.equity_delivery.ensemble import DeliveryHorizon, FactorInputs, MultiFactorDeliveryEnsemble

    ens = MultiFactorDeliveryEnsemble()
    base = dict(
        technical_score=80.0,
        volume_delivery_score=80.0,
        sector_regime_score=80.0,
        fundamental_score=80.0,
    )
    missing = ens.score_candidate("TEST", "IT", DeliveryHorizon.SWING, FactorInputs(news_sentiment_score=None, **base))
    neutral = ens.score_candidate("TEST", "IT", DeliveryHorizon.SWING, FactorInputs(news_sentiment_score=55.0, **base))
    # Missing sentiment must not drag the score toward a fabricated neutral.
    assert missing.ai_score > neutral.ai_score
    assert missing.factors.news_sentiment is None
    assert missing.factors.to_dict()["news_sentiment"] is None


def test_offline_scan_fabricates_nothing() -> None:
    from app.equity_delivery.scanner import EquityDeliveryScanner

    scanner = EquityDeliveryScanner()
    assert scanner.scan() == []
    assert not hasattr(scanner, "_extract_offline_features")


def test_shadow_features_record_intel_tags() -> None:
    from app.shadow.service import extract_features

    record = {
        "strategy_code": "IRON_CONDOR",
        "intel_tags": {
            "fii_flow_score": -0.42,
            "fii_positioning_bucket": "SHORT_BUILDUP",
            "fii_age_trading_days": 1,
            "intraday_oi_buildup": "LONG_BUILDUP",
            "futures_basis_pts": 12.5,
            "max_pain_dist_pct": 0.4,
            "event_risk_active": False,
        },
    }
    feats = extract_features(record)
    assert feats["intel_fii_flow_score"] == -0.42
    assert feats["intel_fii_positioning_bucket"] == "SHORT_BUILDUP"
    assert feats["intel_intraday_oi_buildup"] == "LONG_BUILDUP"
    assert feats["intel_futures_basis_pts"] == 12.5


def test_pipeline_slice_dedupes_fii_vote() -> None:
    from app.ai.orchestration.pipeline import MultiAgentOrchestrator

    snapshot = {
        "market_intel": {
            "fii_dii": {
                "status": "AVAILABLE",
                "directional_use_allowed": True,
                "flow_score": -0.42,
                "age_trading_days": 1,
                "positioning": {"bucket": "SHORT_BUILDUP", "status": "AVAILABLE"},
                "fii_net_cash_inr": -500.0,
            },
            "event_risk_active": False,
            "upcoming_events": [],
            "market_pulse": {"breadth_status": "AVAILABLE"},
        },
        "candidate": {"strategy_code": "IRON_CONDOR"},
    }
    regime_slice = MultiAgentOrchestrator._slice_snapshot_for_agent("market_regime", snapshot)
    assert "fii_flow_line" in regime_slice["market_intel"]
    assert "fii_dii" not in regime_slice["market_intel"]
    assert "SHORT_BUILDUP" in regime_slice["market_intel"]["fii_flow_line"]

    for key in ("strategy", "risk", "validator"):
        sl = MultiAgentOrchestrator._slice_snapshot_for_agent(key, snapshot)
        intel = sl.get("market_intel") or {}
        assert "fii_dii" not in intel
        assert "fii_flow_line" not in intel
