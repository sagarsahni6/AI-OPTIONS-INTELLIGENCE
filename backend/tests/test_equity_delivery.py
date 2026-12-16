"""Unit and integration tests for the AI Equity Delivery (CNC) engine."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.angel_one.client import AngelOneAdapter
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerOrderRequest
from app.core.config import Settings
from app.equity_delivery.agents import DeliveryAgentOrchestrator
from app.equity_delivery.ensemble import (
    DeliveryHorizon,
    FactorInputs,
    MultiFactorDeliveryEnsemble,
)
from app.equity_delivery.risk_manager import DeliveryRiskManager
from app.equity_delivery.scanner import EquityDeliveryScanner
from app.equity_delivery.sentiment_feeds import NewsAndSocialBundle, NewsAndSocialCollector
from app.equity_delivery.service import EquityDeliveryService
from app.equity_delivery.universe import EquityCandidate
from app.models.equity_delivery import DeliveryPosition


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
    approve_res = await client.post(
        f"/api/v1/equity-delivery/signals/{sig_id}/approve",
        headers=headers,
        json={"mode": "PAPER", "qty_override": 10},
    )
    assert approve_res.status_code == 200
    pos = approve_res.json()["position"]
    assert pos["product_type"] == "DELIVERY"
    assert pos["qty"] == 10
    assert pos["status"] == "OPEN"

    # Simulate price crossing Target 1 to verify 50% partial profit booking & breakeven SL lock
    db_pos = await db_session.scalar(select(DeliveryPosition).where(DeliveryPosition.symbol == pos["symbol"]))
    assert db_pos is not None

    class _Target1Broker(MockBrokerAdapter):
        async def get_quote(self, exchange: str, token: str, trading_symbol: str):
            q = await super().get_quote(exchange, token, trading_symbol)
            return q.model_copy(update={"ltp": db_pos.target_1 + Decimal("2.00")})

    svc = EquityDeliveryService(_Target1Broker())
    mon = await svc.monitor_open_positions(db_session, user_id=db_pos.user_id)
    assert mon["checked"] == 1
    await db_session.refresh(db_pos)
    assert db_pos.t1_hit is True
    assert db_pos.qty == 5  # 50% booked at T1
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
