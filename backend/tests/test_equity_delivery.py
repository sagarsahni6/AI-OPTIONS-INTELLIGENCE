"""Unit and integration tests for the AI Equity Delivery (CNC) engine."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.angel_one.client import AngelOneAdapter
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerCandle, BrokerOrderRequest
from app.core.config import DataProvenance, Settings
from app.equity_delivery.agents import DeliveryAgentOrchestrator
from app.equity_delivery.backtester import DeliveryBacktester
from app.equity_delivery.ensemble import (
    DeliveryHorizon,
    FactorInputs,
    MultiFactorDeliveryEnsemble,
)
from app.equity_delivery.market_enrichment import LiveFundamentalFetcher, NSEDeliveryFetcher
from app.equity_delivery.mtf import analyze_weekly_daily_mtf
from app.equity_delivery.risk_manager import (
    DeliveryRiskManager,
    calculate_cnc_charges,
    check_sector_exposure,
)
from app.equity_delivery.scanner import EquityDeliveryScanner
from app.equity_delivery.sentiment_feeds import NewsAndSocialBundle, NewsAndSocialCollector
from app.equity_delivery.service import EquityDeliveryService
from app.equity_delivery.universe import EquityCandidate
from app.market_data.ingestion.streamer import AngelOneLiveStreamer
from app.models.equity_delivery import DeliveryPosition, DeliverySignal, DeliveryTradePlan
from app.models.market import Instrument
from app.models.user import User


async def _pin_plan_at_trigger(
    db_session: AsyncSession,
    signal_id: str,
    *,
    trigger_offset_r: Decimal = Decimal("0"),
) -> Decimal:
    """Pin a signal's linked plan relative to the mock fill price.

    The mock candle series is anchored to the current UTC date while the
    mock spot is static, so an unpinned plan's trigger/stop geometry
    drifts across UTC midnight and the approve flow becomes
    date-dependent. Pinning the trigger to the fill price (offset 0)
    simulates "price reached the trigger" — the normal entry path these
    flow tests exercise. A positive offset parks the fill inside the
    too-close-to-stop veto band.
    """
    sig = await db_session.get(DeliverySignal, uuid.UUID(str(signal_id)))
    assert sig is not None and sig.plan_id is not None
    plan = await db_session.get(DeliveryTradePlan, sig.plan_id)
    assert plan is not None
    quote = await MockBrokerAdapter().get_quote(
        sig.exchange or "NSE", sig.symbol_token or "", sig.trading_symbol or f"{sig.symbol}-EQ"
    )
    fill = quote.ltp
    assert fill > 0
    r_unit = plan.r_unit if plan.r_unit > 0 else (plan.trigger_price - plan.stop_loss)
    assert r_unit > 0
    trigger = (fill + trigger_offset_r * r_unit).quantize(Decimal("0.01"))
    plan.trigger_price = trigger
    plan.entry_zone_low = trigger
    plan.entry_zone_high = (trigger * Decimal("1.01")).quantize(Decimal("0.01"))
    plan.no_chase_price = (trigger * Decimal("1.02")).quantize(Decimal("0.01"))
    plan.stop_loss = (trigger - r_unit).quantize(Decimal("0.01"))
    plan.target_1 = (trigger + r_unit).quantize(Decimal("0.01"))
    plan.target_2 = (trigger + 2 * r_unit).quantize(Decimal("0.01"))
    sig.stop_loss = plan.stop_loss
    sig.target_1 = plan.target_1
    sig.target_2 = plan.target_2
    await db_session.commit()
    return fill


def test_ensemble_swing_vs_positional_weights() -> None:
    ensemble = MultiFactorDeliveryEnsemble()
    inputs = FactorInputs(
        technical_score=90.0,
        volume_delivery_score=85.0,
        sector_regime_score=70.0,
        fundamental_score=40.0,
        news_sentiment_score=75.0,
    )
    swing = ensemble.score_candidate("RELIANCE", "Energy", DeliveryHorizon.SWING, inputs)
    positional = ensemble.score_candidate("RELIANCE", "Energy", DeliveryHorizon.POSITIONAL, inputs)

    assert 0.0 <= swing.ai_score <= 100.0
    assert 0.0 <= positional.ai_score <= 100.0
    assert swing.ai_score > positional.ai_score
    assert swing.conviction == "HIGH"
    assert swing.ai_thesis["confluence_factors"] >= 3


def test_atr_risk_plan_and_trailing_sl() -> None:
    rm = DeliveryRiskManager(total_delivery_capital=500_000.0, max_risk_per_trade_pct=0.015)
    plan = rm.build_risk_plan(entry_price=1000.0, atr14=20.0, horizon=DeliveryHorizon.SWING)

    assert plan.stop_loss < plan.entry_price
    assert plan.target_1 > plan.entry_price
    assert plan.target_2 > plan.target_1
    assert plan.suggested_qty >= 1
    assert plan.atr_14 == 20.0

    new_sl, t1_hit = rm.update_trailing_stop(
        entry_price=1000.0,
        current_price=plan.target_1 + 5.0,
        current_trailing_sl=plan.stop_loss,
        target_1=plan.target_1,
        atr14=20.0,
        horizon=DeliveryHorizon.SWING,
    )
    assert t1_hit is True
    assert new_sl >= 1000.0


@pytest.mark.asyncio
async def test_angel_one_delivery_validation() -> None:
    adapter = AngelOneAdapter(Settings(angel_api_key="test_key"))
    bad = await adapter.place_order(
        BrokerOrderRequest(
            exchange="NFO",
            trading_symbol="NIFTY03DEC2624500CE",
            symbol_token="48215",
            side="BUY",
            order_type="MARKET",
            product_type="DELIVERY",
            quantity=75,
            order_tag="DEL_TEST",
            idempotency_key="del-nfo-reject-1",
        )
    )
    assert bad.accepted is False
    assert bad.status == "REJECTED"
    assert "NSE/BSE" in bad.message


@pytest.mark.asyncio
async def test_live_scanner_with_indicators_and_regimes(db_session: AsyncSession) -> None:
    scanner = EquityDeliveryScanner()
    broker = MockBrokerAdapter()
    results = await scanner.scan_live(
        db_session,
        broker,
        horizon=DeliveryHorizon.SWING,
        min_score=55.0,
        limit=5,
        max_candidates=10,
        use_nim_ai=False,
    )
    assert len(results) > 0
    assert results[0].score.ai_score >= results[-1].score.ai_score
    assert results[0].trading_symbol.endswith("-EQ")
    assert results[0].symbol_token != ""


@pytest.mark.asyncio
async def test_equity_delivery_full_api_and_trailing_monitor(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "delivery@aioptions.in",
            "username": "delivery_trader",
            "full_name": "Delivery Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "delivery_trader", "password": "StrongPassword#2026"},
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    sec_res = await client.get("/api/v1/equity-delivery/sectors", headers=headers)
    assert sec_res.status_code == 200
    assert "Banking" in sec_res.json()["sectors"]

    scan_res = await client.post(
        "/api/v1/equity-delivery/scan",
        headers=headers,
        json={"horizon": "SWING", "min_score": 55.0, "limit": 5, "use_nim_ai": False},
    )
    assert scan_res.status_code == 200
    signals = scan_res.json()["signals"]
    assert len(signals) > 0

    sig_id = signals[0]["id"]
    await _pin_plan_at_trigger(db_session, sig_id)
    approve_res = await client.post(
        f"/api/v1/equity-delivery/signals/{sig_id}/approve",
        headers=headers,
        json={"mode": "PAPER", "qty_override": 10},
    )
    assert approve_res.status_code == 200
    pos = approve_res.json()["position"]
    assert pos["product_type"] == "DELIVERY"
    assert pos["qty"] >= 1
    assert pos["status"] == "OPEN"
    initial_qty = pos["qty"]

    # Simulate price crossing Target 1 (+1R) to verify the R-ladder books
    # 40% and locks the stop at breakeven
    db_pos = await db_session.scalar(select(DeliveryPosition).where(DeliveryPosition.symbol == pos["symbol"]))
    assert db_pos is not None

    class _Target1Broker(MockBrokerAdapter):
        async def get_quote(self, exchange: str, token: str, trading_symbol: str):
            q = await super().get_quote(exchange, token, trading_symbol)
            new_ltp = db_pos.target_1 + Decimal("2.00")
            return q.model_copy(
                update={
                    "ltp": new_ltp,
                    "open_price": new_ltp - Decimal("1.00"),
                    "high_price": new_ltp + Decimal("1.00"),
                    "low_price": new_ltp - Decimal("2.00"),
                }
            )

    svc = EquityDeliveryService(_Target1Broker())
    mon = await svc.monitor_open_positions(db_session, user_id=db_pos.user_id)
    assert mon["checked"] == 1
    await db_session.refresh(db_pos)
    assert db_pos.t1_hit is True
    expected_booked = max(1, int(initial_qty * 0.40)) if initial_qty >= 2 else 0
    assert db_pos.qty == initial_qty - expected_booked  # 40% booked at +1R
    assert db_pos.trailing_sl >= db_pos.avg_price  # Breakeven locked
    assert db_pos.realized_pnl > Decimal("0")

    # Manual exit remaining shares via API
    exit_res = await client.post(f"/api/v1/equity-delivery/positions/{pos['id']}/exit", headers=headers)
    assert exit_res.status_code == 200
    assert exit_res.json()["position"]["status"] == "CLOSED"


def test_breakout_radar_scoring_circuit_guard_and_risk_cap() -> None:
    ensemble = MultiFactorDeliveryEnsemble()
    squeeze_score = ensemble.compute_breakout_radar_score(
        price=105.0,
        ema20=102.0,
        ema50=99.0,
        rsi14=64.0,
        bb_width_pct=5.2,
        volume_ratio=2.6,
        range_position_20d=0.92,
        breakout_signal="BULLISH_BREAKOUT",
        daily_change_pct=3.4,
    )
    assert squeeze_score >= 85.0

    # Circuit-proximity penalty reduces AI score when stock is already extended >= +7%
    normal = ensemble.score_candidate(
        "IRFC",
        "Railways",
        DeliveryHorizon.BREAKOUT_RADAR,
        FactorInputs(
            technical_score=squeeze_score,
            volume_delivery_score=85.0,
            sector_regime_score=75.0,
            fundamental_score=65.0,
            news_sentiment_score=72.0,
            circuit_penalty=0.0,
            daily_change_pct=3.4,
        ),
    )
    extended = ensemble.score_candidate(
        "IRFC",
        "Railways",
        DeliveryHorizon.BREAKOUT_RADAR,
        FactorInputs(
            technical_score=squeeze_score,
            volume_delivery_score=85.0,
            sector_regime_score=75.0,
            fundamental_score=65.0,
            news_sentiment_score=72.0,
            circuit_penalty=15.0,
            daily_change_pct=8.5,
        ),
    )
    assert extended.ai_score < normal.ai_score
    assert extended.ai_thesis["circuit_guarded"] is True

    # Breakout Radar caps risk at 0.5% and max position at 8%
    rm = DeliveryRiskManager(total_delivery_capital=500_000.0, max_risk_per_trade_pct=0.015)
    radar_plan = rm.build_risk_plan(entry_price=100.0, atr14=3.0, horizon=DeliveryHorizon.BREAKOUT_RADAR)
    swing_plan = rm.build_risk_plan(entry_price=100.0, atr14=3.0, horizon=DeliveryHorizon.SWING)
    assert radar_plan.max_risk_amount <= 500_000.0 * 0.005 + 1e-6
    assert radar_plan.suggested_qty * radar_plan.entry_price <= 500_000.0 * 0.08 + 1e-6
    assert radar_plan.suggested_qty < swing_plan.suggested_qty


@pytest.mark.asyncio
async def test_breakout_radar_api_scan_and_sectors(client: AsyncClient) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "radar@aioptions.in",
            "username": "radar_trader",
            "full_name": "Radar Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "radar_trader", "password": "StrongPassword#2026"},
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    sec_res = await client.get("/api/v1/equity-delivery/sectors?horizon=BREAKOUT_RADAR", headers=headers)
    assert sec_res.status_code == 200
    assert "Railways" in sec_res.json()["sectors"]

    scan_res = await client.post(
        "/api/v1/equity-delivery/scan",
        headers=headers,
        json={"horizon": "BREAKOUT_RADAR", "min_score": 50.0, "limit": 6, "use_nim_ai": False},
    )
    assert scan_res.status_code == 200
    signals = scan_res.json()["signals"]
    assert len(signals) > 0
    assert signals[0]["horizon"] == "BREAKOUT_RADAR"


@pytest.mark.asyncio
async def test_equity_delivery_specialized_7_agents_and_single_analyze(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_collect(
        self: NewsAndSocialCollector,
        symbol: str,
        *,
        force_refresh: bool = False,
        delivery_accumulation_score: float = 60.0,
    ) -> NewsAndSocialBundle:
        return NewsAndSocialBundle(
            symbol=symbol,
            news_score=76.0,
            social_score=70.0,
            combined_sentiment_score=73.6,
            buzz_score=48.0,
            news_count=2,
            social_mentions=3,
            reddit_mentions=2,
            stocktwits_mentions=1,
            hard_positive_catalyst=True,
            hard_negative_catalyst=False,
            pump_trap_risk=False,
            hype_score=12.0,
            catalyst_alerts=["POSITIVE_CATALYST: IRFC bagged mega railway order win"],
            headlines=[
                {
                    "title": "IRFC bagged mega railway order win for rolling stock",
                    "url": "https://example.com/irfc-order",
                    "published_at": "Tue, 15 Dec 2026 09:00:00 GMT",
                    "source": "Economic Times",
                    "sentiment": "BULLISH",
                }
            ],
            social_posts=[
                {
                    "platform": "reddit",
                    "community": "r/IndianStockMarket",
                    "text": "IRFC strong order book & breakout",
                    "sentiment": "BULLISH",
                }
            ],
            source_status="LIVE",
        )

    monkeypatch.setattr(NewsAndSocialCollector, "collect", _fake_collect)

    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "del_agents@aioptions.in",
            "username": "del_agents_trader",
            "full_name": "Delivery Agents Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "del_agents_trader", "password": "StrongPassword#2026"},
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    ag_res = await client.get("/api/v1/equity-delivery/agents", headers=headers)
    assert ag_res.status_code == 200
    agents = ag_res.json()["agents"]
    assert len(agents) == 7
    assert {a["agent_key"] for a in agents} == {
        "delivery_trend_momentum",
        "delivery_accumulation",
        "delivery_fundamental_catalyst",
        "delivery_news_catalyst",
        "delivery_social_sentiment",
        "delivery_circuit_risk",
        "delivery_committee_judge",
    }

    an_res = await client.post(
        "/api/v1/equity-delivery/analyze/IRFC",
        headers=headers,
        json={"horizon": "BREAKOUT_RADAR", "use_nim_ai": False, "refresh_sentiment": True},
    )
    assert an_res.status_code == 200
    sig = an_res.json()["signal"]
    assert sig["symbol"] == "IRFC"
    thesis = sig["ai_thesis"]
    committee = thesis["agent_committee"]
    assert len(committee) == 7
    assert thesis["invalidation_rule"] != ""
    assert isinstance(thesis["agreement_pct"], (int, float))
    assert isinstance(thesis["contradictions"], list)
    assert len(thesis["live_news"]) >= 1
    assert thesis["social_metrics"]["source_status"] == "LIVE"
    assert thesis["social_metrics"]["hard_positive_catalyst"] is True


@pytest.mark.asyncio
async def test_news_and_social_collector_positive_catalyst() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "news.google.com":
            rss = (
                "<rss><channel><item>"
                "<title>IRFC bagged order win worth Rs 4500 cr with record profit</title>"
                "<link>https://example.com/gnews</link>"
                "<pubDate>Tue, 15 Dec 2026 08:30:00 GMT</pubDate>"
                "<source>Mint</source>"
                "</item></channel></rss>"
            )
            return httpx.Response(200, text=rss)
        if host == "economictimes.indiatimes.com":
            rss = (
                "<rss><channel><item>"
                "<title>IRFC shares surge after railway expansion approval</title>"
                "<link>https://example.com/et</link>"
                "</item></channel></rss>"
            )
            return httpx.Response(200, text=rss)
        if host == "www.reddit.com":
            payload = {
                "data": {
                    "children": [
                        {
                            "data": {
                                "title": "IRFC strong breakout on high delivery",
                                "selftext": "Solid earnings growth and accumulate zone",
                                "subreddit": "IndianStockMarket",
                                "score": 85,
                                "permalink": "/r/IndianStockMarket/comments/abc/irfc/",
                            }
                        }
                    ]
                }
            }
            return httpx.Response(200, json=payload)
        if host == "api.stocktwits.com":
            payload = {
                "messages": [
                    {
                        "body": "IRFC.NSE bullish order win momentum",
                        "entities": {"sentiment": {"basic": "Bullish"}},
                    }
                ]
            }
            return httpx.Response(200, json=payload)
        return httpx.Response(404)

    collector = NewsAndSocialCollector(transport=httpx.MockTransport(_handler))
    bundle = await collector.collect("IRFC", delivery_accumulation_score=74.0)

    assert bundle.source_status == "LIVE"
    assert bundle.hard_positive_catalyst is True
    assert bundle.hard_negative_catalyst is False
    assert bundle.pump_trap_risk is False
    assert bundle.news_count == 2
    assert bundle.reddit_mentions == 1
    assert bundle.stocktwits_mentions == 1
    assert bundle.news_score > 65.0
    assert bundle.social_score > 60.0
    assert bundle.buzz_score > 0.0


@pytest.mark.asyncio
async def test_7_agent_hard_news_veto_and_pump_trap_debate(db_session: AsyncSession) -> None:
    def _neg_news_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "news.google.com":
            rss = (
                "<rss><channel><item>"
                "<title>Company faces SEBI probe and forensic audit after default risk</title>"
                "<link>https://example.com/probe</link>"
                "</item></channel></rss>"
            )
            return httpx.Response(200, text=rss)
        return httpx.Response(200, json={"data": {"children": []}, "messages": []})

    neg_collector = NewsAndSocialCollector(transport=httpx.MockTransport(_neg_news_handler))
    neg_bundle = await neg_collector.collect("TESTCO", delivery_accumulation_score=75.0)
    assert neg_bundle.hard_negative_catalyst is True
    assert any("HARD_BEARISH_NEWS" in a for a in neg_bundle.catalyst_alerts)

    ensemble = MultiFactorDeliveryEnsemble()
    cand = EquityCandidate(symbol="TESTCO", sector="Industrials")
    inputs = FactorInputs(
        technical_score=86.0,
        volume_delivery_score=84.0,
        sector_regime_score=78.0,
        fundamental_score=76.0,
        news_sentiment_score=neg_bundle.combined_sentiment_score,
        regime_label="BULLISH_TREND",
    )
    score = ensemble.score_candidate("TESTCO", "Industrials", DeliveryHorizon.SWING, inputs)
    plan = DeliveryRiskManager().build_risk_plan(entry_price=500.0, atr14=10.0, horizon=DeliveryHorizon.SWING)

    orchestrator = DeliveryAgentOrchestrator()
    neg_eval = await orchestrator.evaluate_candidate(
        db_session,
        candidate=cand,
        score=score,
        inputs=inputs,
        risk_plan=plan,
        horizon=DeliveryHorizon.SWING,
        nifty_regime="BULLISH_TREND",
        fii_bias="BULLISH",
        event_risk_active=False,
        sentiment_bundle=neg_bundle,
        use_nim_ai=False,
    )
    assert neg_eval.verdict == "AVOID"
    assert neg_eval.adjustment <= -10.0
    assert any("HARD_CATALYST_VETO" in c for c in neg_eval.contradictions)

    # Now test pump-and-dump euphoria trap: spam social hype + weak accumulation (<52)
    def _pump_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.reddit.com":
            children = [
                {
                    "data": {
                        "title": "TESTCO multibagger 100x jackpot guaranteed circuit 🚀",
                        "selftext": "all in blind buy upper circuit daily",
                        "subreddit": "IndianStockMarket",
                        "score": 120,
                    }
                }
                for _ in range(4)
            ]
            return httpx.Response(200, json={"data": {"children": children}})
        return httpx.Response(200, json={"messages": []})

    pump_collector = NewsAndSocialCollector(transport=httpx.MockTransport(_pump_handler))
    pump_bundle = await pump_collector.collect("TESTCO", delivery_accumulation_score=40.0)
    assert pump_bundle.pump_trap_risk is True

    pump_inputs = FactorInputs(
        technical_score=82.0,
        volume_delivery_score=40.0,
        sector_regime_score=75.0,
        fundamental_score=70.0,
        news_sentiment_score=pump_bundle.combined_sentiment_score,
        regime_label="BULLISH_TREND",
    )
    pump_score = ensemble.score_candidate("TESTCO", "Industrials", DeliveryHorizon.BREAKOUT_RADAR, pump_inputs)
    pump_eval = await orchestrator.evaluate_candidate(
        db_session,
        candidate=cand,
        score=pump_score,
        inputs=pump_inputs,
        risk_plan=plan,
        horizon=DeliveryHorizon.BREAKOUT_RADAR,
        nifty_regime="BULLISH_TREND",
        fii_bias="NEUTRAL",
        event_risk_active=False,
        sentiment_bundle=pump_bundle,
        use_nim_ai=False,
    )
    assert pump_eval.verdict != "STRONG_BUY"
    assert pump_eval.verdict in {"WATCH", "AVOID"}
    assert any("PUMP" in c for c in pump_eval.contradictions)


@pytest.mark.asyncio
async def test_nse_delivery_fetcher_and_live_fundamentals() -> None:
    csv_body = (
        "SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, "
        "CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER\n"
        "IRFC, EQ, 15-Dec-2026, 145.0, 146.0, 152.0, 145.0, 150.0, 150.0, 148.5, "
        "1000000, 14850.0, 45000, 624000, 62.4\n"
        "IRFC, BE, 15-Dec-2026, 145.0, 146.0, 152.0, 145.0, 150.0, 150.0, 148.5, 1000, 1.0, 10, 1000, 100.0\n"
    )
    screener_html = """
    <html><title>Screener IRFC</title><body>
    <ul>
      <li class="flex flex-space-between"><span class="name">Stock P/E</span>
          <span class="nowrap value"><span class="number">21.5</span></span></li>
      <li class="flex flex-space-between"><span class="name">ROE</span>
          <span class="nowrap value"><span class="number">19.8</span> %</span></li>
      <li class="flex flex-space-between"><span class="name">Debt to equity</span>
          <span class="nowrap value"><span class="number">0.35</span></span></li>
    </ul>
    <table><tr><td>Compounded Profit Growth</td></tr><tr><td>TTM:</td><td>28%</td></tr></table>
    </body></html>
    """

    def _nse_handler(request: httpx.Request) -> httpx.Response:
        if "sec_bhavdata_full_" in request.url.path:
            return httpx.Response(200, text=csv_body)
        if "screener.in" in request.url.host:
            return httpx.Response(200, text=screener_html)
        return httpx.Response(404)

    transport = httpx.MockTransport(_nse_handler)
    del_map = await NSEDeliveryFetcher(transport=transport).get_delivery_map(force_refresh=True)
    assert "IRFC" in del_map
    assert del_map["IRFC"]["delivery_pct"] == 62.4
    assert del_map["IRFC"]["turnover_cr"] == 148.5

    fp = await LiveFundamentalFetcher(transport=transport).get_fundamentals("IRFC", force_refresh=True)
    assert fp is not None
    assert fp.roe_pct == 19.8
    assert fp.debt_to_equity == 0.35
    assert fp.eps_growth_yoy_pct == 28.0


def test_weekly_daily_mtf_and_90d_backtester() -> None:
    start_dt = datetime(2026, 6, 1, 9, 15, tzinfo=UTC)
    bars: list[BrokerCandle] = []
    px = 100.0
    for idx in range(130):
        # Smooth upward bias with realistic pullbacks
        px = round(px * (1.0045 if idx % 5 != 0 else 0.996), 2)
        bars.append(
            BrokerCandle(
                candle_ts_utc=start_dt + timedelta(days=idx),
                open_price=Decimal(str(round(px * 0.995, 2))),
                high_price=Decimal(str(round(px * 1.015, 2))),
                low_price=Decimal(str(round(px * 0.985, 2))),
                close_price=Decimal(str(px)),
                volume=500_000 + (idx % 7) * 50_000,
                provenance=DataProvenance.PAPER,
            )
        )

    mtf = analyze_weekly_daily_mtf(
        bars,
        daily_price=float(bars[-1].close_price),
        daily_ema20=float(bars[-5].close_price),
    )
    assert mtf.weekly_bias == "BULLISH"
    assert mtf.alignment_label in {"WEEKLY_DAILY_ALIGNED", "WEEKLY_PULLBACK"}
    assert mtf.mtf_score > 65.0

    bt = DeliveryBacktester().run(
        candidate=EquityCandidate(symbol="BEL", sector="Defence"),
        candles=bars,
        horizon=DeliveryHorizon.SWING,
        lookback_days=90,
        entry_threshold=55.0,
    )
    assert bt["symbol"] == "BEL"
    assert bt["total_trades"] >= 1
    assert 0.0 <= bt["win_rate_pct"] <= 100.0


@pytest.mark.asyncio
async def test_pro_guardrails_charges_edit_risk_recheck_and_streamer(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    charges_buy = calculate_cnc_charges(qty=100, price=500.0, side="BUY")
    charges_sell = calculate_cnc_charges(qty=100, price=500.0, side="SELL")
    assert charges_buy["stt"] == 50.0
    assert charges_buy["dp_charge"] == 0.0
    assert charges_sell["dp_charge"] == 15.93
    assert charges_buy["breakeven_pct"] > 0.0

    exp = check_sector_exposure(
        proposed_value=200_000.0,
        sector="Defence",
        open_positions=[{"sector": "Defence", "avg_price": 100.0, "qty": 1000}],
        total_capital_inr=500_000.0,
        max_sector_pct=35.0,
    )
    assert exp["sector_breached"] is True
    assert exp["allowed"] is False

    # Verify streamer subscription reset across stop/reconnect
    streamer = AngelOneLiveStreamer()
    inst = Instrument(
        exchange="NSE",
        token="12345",
        trading_symbol="IRFC-EQ",
        underlying_name="IRFC",
        instrument_type="EQ",
        lot_size=1,
        tick_size=Decimal("0.05"),
        freeze_quantity=100000,
    )
    await streamer.ensure_instruments_subscribed([inst])
    assert "12345" in streamer._token_meta
    assert "12345" not in streamer._subscribed_tokens
    await streamer.stop(shutdown=False)
    assert len(streamer._subscribed_tokens) == 0

    async def _fast_del(self: NSEDeliveryFetcher, *, force_refresh: bool = False) -> dict:
        return {
            "IRFC": {
                "delivery_pct": 61.5,
                "delivery_qty": 500000,
                "turnover_cr": 120.0,
                "trade_date": "2026-12-15",
            }
        }

    async def _fast_fp(self: LiveFundamentalFetcher, symbol: str, *, fallback=None, force_refresh: bool = False):
        return fallback

    async def _fast_collect(
        self: NewsAndSocialCollector,
        symbol: str,
        *,
        force_refresh: bool = False,
        delivery_accumulation_score: float = 60.0,
    ) -> NewsAndSocialBundle:
        return NewsAndSocialBundle(
            symbol=symbol,
            news_score=74.0,
            social_score=68.0,
            combined_sentiment_score=71.6,
            buzz_score=40.0,
            news_count=1,
            social_mentions=1,
            reddit_mentions=1,
            stocktwits_mentions=0,
            hard_positive_catalyst=False,
            hard_negative_catalyst=False,
            pump_trap_risk=False,
            hype_score=5.0,
            headlines=[{"title": f"{symbol} strong quarter momentum", "source": "Mint", "sentiment": "BULLISH"}],
            social_posts=[
                {
                    "platform": "reddit",
                    "community": "r/IndianStockMarket",
                    "text": "Bullish",
                    "sentiment": "BULLISH",
                }
            ],
            source_status="LIVE",
        )

    monkeypatch.setattr(NSEDeliveryFetcher, "get_delivery_map", _fast_del)
    monkeypatch.setattr(LiveFundamentalFetcher, "get_fundamentals", _fast_fp)
    monkeypatch.setattr(NewsAndSocialCollector, "collect", _fast_collect)

    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "pro_del@aioptions.in",
            "username": "pro_del_trader",
            "full_name": "Pro Delivery Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "pro_del_trader", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    inst_res = await client.get("/api/v1/equity-delivery/instruments?q=REL", headers=headers)
    assert inst_res.status_code == 200
    assert inst_res.json()["count"] >= 1

    chg_res = await client.get("/api/v1/equity-delivery/charges-preview?qty=20&price=500&side=BUY", headers=headers)
    assert chg_res.status_code == 200
    assert chg_res.json()["total_charges"] > 0

    set_res = await client.put(
        "/api/v1/equity-delivery/settings",
        headers=headers,
        json={"capital_inr": 500000, "max_sector_pct": 12.0, "max_deployed_pct": 85.0, "auto_trade_paper": False},
    )
    assert set_res.status_code == 200
    assert set_res.json()["max_sector_pct"] == 12.0

    an_res = await client.post(
        "/api/v1/equity-delivery/analyze/IRFC",
        headers=headers,
        json={"horizon": "SWING", "use_nim_ai": False},
    )
    assert an_res.status_code == 200
    sig = an_res.json()["signal"]
    assert sig["ai_thesis"]["delivery_source"] == "NSE_BHAVCOPY"
    assert "alignment_label" in sig["ai_thesis"]["mtf"]

    # Exceeds 12% sector cap unless bypass_sector_cap=True
    big_qty = max(1, int((500000 * 0.20) // max(1.0, sig["entry_price"])))
    blocked_res = await client.post(
        f"/api/v1/equity-delivery/signals/{sig['id']}/approve",
        headers=headers,
        json={"mode": "PAPER", "qty_override": big_qty, "bypass_sector_cap": False},
    )
    assert blocked_res.status_code == 422

    app_res = await client.post(
        f"/api/v1/equity-delivery/signals/{sig['id']}/approve",
        headers=headers,
        json={"mode": "PAPER", "qty_override": big_qty, "bypass_sector_cap": True},
    )
    assert app_res.status_code == 200
    pos = app_res.json()["position"]

    # Edit SL/T1/T2
    new_sl = round(pos["trailing_sl"] * 1.01, 2)
    risk_res = await client.patch(
        f"/api/v1/equity-delivery/positions/{pos['id']}/risk",
        headers=headers,
        json={"stop_loss": new_sl, "target_1": pos["target_1"], "target_2": pos["target_2"]},
    )
    assert risk_res.status_code == 200
    assert abs(risk_res.json()["position"]["trailing_sl"] - new_sl) < 0.05

    # Holding AI Re-Check
    recheck_res = await client.post(
        f"/api/v1/equity-delivery/positions/{pos['id']}/recheck",
        headers=headers,
        json={"use_nim_ai": False},
    )
    assert recheck_res.status_code == 200
    assert recheck_res.json()["recommendation"] in {"HOLD", "TRAIL_SL_TIGHTER", "BOOK_PARTIAL", "EXIT_NOW"}
    assert len(recheck_res.json()["agent_committee"]) == 7

    # Backtest + Analytics
    bt_res = await client.post(
        "/api/v1/equity-delivery/backtest/IRFC",
        headers=headers,
        json={"horizon": "SWING", "lookback_days": 90},
    )
    assert bt_res.status_code == 200
    assert "win_rate_pct" in bt_res.json()

    ana_res = await client.get("/api/v1/equity-delivery/analytics", headers=headers)
    assert ana_res.status_code == 200
    assert ana_res.json()["open_trades"] >= 1


@pytest.mark.asyncio
async def test_stale_pending_signals_auto_expire_and_status_filtering(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fast_del(self: NSEDeliveryFetcher, *, force_refresh: bool = False) -> dict:
        return {}

    async def _fast_fp(self: LiveFundamentalFetcher, symbol: str, *, fallback=None, force_refresh: bool = False):
        return fallback

    async def _fast_collect(
        self: NewsAndSocialCollector,
        symbol: str,
        *,
        force_refresh: bool = False,
        delivery_accumulation_score: float = 60.0,
    ) -> NewsAndSocialBundle:
        return NewsAndSocialBundle(
            symbol=symbol,
            news_score=65.0,
            social_score=62.0,
            combined_sentiment_score=63.8,
            buzz_score=25.0,
            news_count=0,
            social_mentions=0,
            reddit_mentions=0,
            stocktwits_mentions=0,
            hard_positive_catalyst=False,
            hard_negative_catalyst=False,
            pump_trap_risk=False,
            hype_score=0.0,
            source_status="UNAVAILABLE",
        )

    monkeypatch.setattr(NSEDeliveryFetcher, "get_delivery_map", _fast_del)
    monkeypatch.setattr(LiveFundamentalFetcher, "get_fundamentals", _fast_fp)
    monkeypatch.setattr(NewsAndSocialCollector, "collect", _fast_collect)

    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "stale_del@aioptions.in",
            "username": "stale_del_trader",
            "full_name": "Stale Signal Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "stale_del_trader", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    user = await db_session.scalar(select(User).where(User.username == "stale_del_trader"))
    assert user is not None

    stale_dt = datetime.now(UTC) - timedelta(days=2)
    old_pending = DeliverySignal(
        user_id=user.id,
        symbol="OLDSTOCK",
        trading_symbol="OLDSTOCK-EQ",
        exchange="NSE",
        symbol_token="999999",
        sector="IT",
        horizon="SWING",
        ai_score=Decimal("91.50"),
        conviction="HIGH",
        data_provenance="PAPER",
        factor_breakdown={},
        ai_thesis={},
        entry_price=Decimal("100.00"),
        stop_loss=Decimal("95.00"),
        target_1=Decimal("110.00"),
        target_2=Decimal("120.00"),
        atr_14=Decimal("2.50"),
        suggested_qty=10,
        max_risk_inr=Decimal("50.00"),
        reward_risk_t1=Decimal("1.50"),
        reward_risk_t2=Decimal("3.00"),
        status="PENDING",
        rationale="Stale pending row",
        created_at=stale_dt,
    )
    old_approved = DeliverySignal(
        user_id=user.id,
        symbol="OLDAPPROVED",
        trading_symbol="OLDAPPROVED-EQ",
        exchange="NSE",
        symbol_token="999998",
        sector="IT",
        horizon="SWING",
        ai_score=Decimal("95.00"),
        conviction="HIGH",
        data_provenance="PAPER",
        factor_breakdown={},
        ai_thesis={},
        entry_price=Decimal("200.00"),
        stop_loss=Decimal("190.00"),
        target_1=Decimal("220.00"),
        target_2=Decimal("240.00"),
        atr_14=Decimal("5.00"),
        suggested_qty=10,
        max_risk_inr=Decimal("100.00"),
        reward_risk_t1=Decimal("1.50"),
        reward_risk_t2=Decimal("3.00"),
        status="APPROVED",
        rationale="Old approved row",
        created_at=stale_dt,
    )
    db_session.add_all([old_pending, old_approved])
    await db_session.commit()

    # Default fetch must expire 2-day-old PENDING, exclude old APPROVED, and return fresh SWING setups
    default_res = await client.get("/api/v1/equity-delivery/signals?horizon=SWING", headers=headers)
    assert default_res.status_code == 200
    sigs = default_res.json()["signals"]
    assert len(sigs) > 0
    symbols = {s["symbol"] for s in sigs}
    assert "OLDSTOCK" not in symbols
    assert "OLDAPPROVED" not in symbols
    assert all(s["status"] == "PENDING" for s in sigs)

    await db_session.refresh(old_pending)
    assert old_pending.status == "EXPIRED"

    # Explicit status=APPROVED returns historical approved signals cleanly
    app_list = await client.get(
        "/api/v1/equity-delivery/signals?horizon=SWING&status=APPROVED",
        headers=headers,
    )
    assert app_list.status_code == 200
    assert any(s["symbol"] == "OLDAPPROVED" for s in app_list.json()["signals"])


@pytest.mark.asyncio
async def test_signals_list_respects_auto_scan_false_and_nonblocking_lock(client, db_session) -> None:
    from app.equity_delivery.ensemble import DeliveryHorizon
    from app.equity_delivery.service import _get_scan_lock

    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "lock_del@aioptions.in",
            "username": "lock_del_trader",
            "full_name": "Lock Test Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "lock_del_trader", "password": "StrongPassword#2026"},
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    user = await db_session.scalar(select(User).where(User.username == "lock_del_trader"))
    assert user is not None

    # auto_scan=false on empty horizon must return immediately without scanning
    poll_res = await client.get(
        "/api/v1/equity-delivery/signals?horizon=BREAKOUT_RADAR&status=PENDING&auto_scan=false",
        headers=headers,
    )
    assert poll_res.status_code == 200
    assert poll_res.json()["signals"] == []
    assert poll_res.json()["scan_in_progress"] is False

    # Holding the scan lock must cause GET /signals to return immediately with scan_in_progress=True
    lock = _get_scan_lock(user.id, DeliveryHorizon.BREAKOUT_RADAR)
    async with lock:
        locked_res = await client.get(
            "/api/v1/equity-delivery/signals?horizon=BREAKOUT_RADAR&status=PENDING",
            headers=headers,
        )
        assert locked_res.status_code == 200
        payload = locked_res.json()
        assert payload["signals"] == []
        assert payload["scan_in_progress"] is True


@pytest.mark.asyncio
async def test_market_data_service_candle_budget_and_rate_limit_fast_fail(db_session: AsyncSession) -> None:
    from app.core.cache import shared_cache
    from app.core.exceptions import BrokerError
    from app.market_data.ingestion.service import MarketDataService

    class _CountingAngelBroker(MockBrokerAdapter):
        adapter_name = "angel_one"

        def __init__(self) -> None:
            super().__init__()
            self.hist_calls = 0

        async def get_historical_candles(self, exchange, token, timeframe, from_dt_utc, to_dt_utc):
            self.hist_calls += 1
            return await super().get_historical_candles(exchange, token, timeframe, from_dt_utc, to_dt_utc)

    broker = _CountingAngelBroker()
    svc = MarketDataService(broker)
    await svc.ensure_instruments_synced(db_session)
    await svc.get_instrument(db_session, "RELIANCE")

    rl_key = "candles:hist_rate_limited"
    await shared_cache.set_json(rl_key, {"active": True}, ttl_seconds=12)
    try:
        with pytest.raises(BrokerError) as exc_rl:
            await svc.get_candles(db_session, "RELIANCE", timeframe="1D", limit=220)
        assert exc_rl.value.code == "RATE_LIMITED"
        assert broker.hist_calls == 0
    finally:
        await shared_cache.delete(rl_key)

    svc.allow_broker_candle_fetch = False
    with pytest.raises(BrokerError) as exc_budget:
        await svc.get_candles(db_session, "RELIANCE", timeframe="1D", limit=220)
    assert exc_budget.value.code == "CANDLE_BUDGET_EXCEEDED"
    assert broker.hist_calls == 0


@pytest.mark.asyncio
async def test_nse_delivery_fetcher_cache_only_reads_prefetched_days() -> None:
    from app.core.cache import shared_cache
    from app.core.time_utils import IST, utc_now

    fetcher = NSEDeliveryFetcher()
    now_ist = utc_now().astimezone(IST)
    dt = now_ist
    while dt.weekday() >= 5:
        dt = dt - timedelta(days=1)
    cache_key = f"delivery:nse_bhav:{dt.strftime('%Y%m%d')}"
    await shared_cache.set_json(
        cache_key,
        {
            "symbols": {
                "RELIANCE": {
                    "delivery_pct": 64.5,
                    "delivery_qty": 1250000,
                    "turnover_cr": 320.5,
                    "trade_date": dt.strftime("%Y-%m-%d"),
                }
            }
        },
        ttl_seconds=60,
    )
    try:
        history = await fetcher.get_delivery_history("RELIANCE", sessions=1, cache_only=True)
        assert len(history) == 1
        assert history[0]["delivery_pct"] == 64.5
    finally:
        await shared_cache.delete(cache_key)
