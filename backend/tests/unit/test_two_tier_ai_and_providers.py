from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agents.definitions import AGENT_BY_KEY
from app.ai.memory import retrieve_similar_trade_analogs
from app.ai.nim.client import (
    DEPRECATED_OR_UNRELIABLE_NIM_MODELS,
    NIMCompletionResult,
    NvidiaNIMClient,
)
from app.ai.orchestration.pipeline import MultiAgentOrchestrator
from app.ai.providers.provider_client import resolve_provider_config
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.core.config import Settings
from app.core.time_utils import utc_now
from app.models.trading import TradeJournal
from app.models.user import User


def test_multi_provider_config_resolution() -> None:
    s = Settings(
        nvidia_api_key="nv-key",
        gemini_api_key="gem-key",
        openai_api_key="oa-key",
        anthropic_api_key="ant-key",
        openrouter_api_key="or-key",
    )
    assert resolve_provider_config("nvidia_nim", s).api_key == "nv-key"
    gem = resolve_provider_config("gemini", s)
    assert gem.provider == "gemini" and "generativelanguage.googleapis.com" in gem.base_url
    ant = resolve_provider_config("anthropic", s)
    assert ant.is_anthropic is True and ant.api_key == "ant-key"
    assert resolve_provider_config("openrouter", s).provider == "openrouter"
    assert resolve_provider_config("openai", s).provider == "openai"


def test_deprecated_nim_model_blacklist_and_auto_repoint_logic() -> None:
    assert "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning" in DEPRECATED_OR_UNRELIABLE_NIM_MODELS
    picked = NvidiaNIMClient.pick_model_for_profile(
        [
            "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
            "qwen/qwen4-35b-a3b",
            "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "nvidia/nemotron-3-ultra-550b-a55b",
        ],
        "FAST_ANALYTICAL",
    )
    assert picked == "qwen/qwen4-35b-a3b"


@pytest.mark.asyncio
async def test_rag_trade_memory_retrieval_with_embeddings_and_filters(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = utc_now()
    user = User(
        email="rag@example.com",
        username="rag_user",
        full_name="RAG Tester",
        password_hash="hashed",
        role="TRADER",
    )
    db_session.add(user)
    await db_session.flush()
    db_session.add_all(
        [
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                trading_symbol="NIFTY25000CE",
                underlying_name="NIFTY",
                strategy_code="BULL_CALL_SPREAD",
                market_regime="BULLISH_TREND",
                outcome_status="WIN",
                net_pnl_inr=Decimal("3285.00"),
                charges_inr=Decimal("90.00"),
                entry_ts=now,
                exit_ts=now,
                decision_snapshot={"exit_reason": "TARGET_REACHED"},
            ),
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                trading_symbol="NIFTY24500PE",
                underlying_name="NIFTY",
                strategy_code="BROKEN_WING_BUTTERFLY",
                market_regime="SIDEWAYS_RANGE",
                outcome_status="LOSS",
                net_pnl_inr=Decimal("-1590.00"),
                charges_inr=Decimal("90.00"),
                entry_ts=now,
                exit_ts=now,
                decision_snapshot={"exit_reason": "STOP_LOSS_TRIGGERED"},
            ),
        ]
    )
    await db_session.commit()

    client = NvidiaNIMClient(Settings(nvidia_api_key="fake-nv-key"))

    async def _fake_embed(self, texts: list[str], **_kwargs) -> list[list[float]]:
        out: list[list[float]] = []
        for txt in texts:
            out.append([1.0, 0.0, 0.0] if "BULL_CALL_SPREAD" in txt else [0.1, 0.9, 0.0])
        return out

    monkeypatch.setattr(NvidiaNIMClient, "embed_texts", _fake_embed)

    snap = {
        "instrument": "NIFTY",
        "regime": {"regime": "BULLISH_TREND"},
        "option_chain": {"spot_price": 25000, "pcr_oi": 1.15},
        "scored_strategy_candidates": [{"strategy_code": "BULL_CALL_SPREAD", "direction": "BULLISH"}],
    }
    mem = await retrieve_similar_trade_analogs(db_session, snapshot=snap, nim_client=client, use_embeddings=True)
    assert mem["analog_count"] == 2
    assert mem["analog_win_rate_pct"] == 50.0
    assert mem["analogs"][0]["strategy_code"] == "BULL_CALL_SPREAD"


@pytest.mark.asyncio
async def test_fast_domain_panel_expands_all_stage1_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = MockBrokerAdapter()
    settings = Settings(nvidia_api_key="test-key", ai_two_tier_fast_mode=True)
    orch = MultiAgentOrchestrator(broker=broker, settings=settings)

    async def _fake_chat(self, **kwargs) -> NIMCompletionResult:
        return NIMCompletionResult(
            model_id="qwen/qwen4-35b-a3b",
            content="{}",
            parsed_json={
                "agents": {
                    k: {
                        "agent_key": k,
                        "summary": f"{k} ok",
                        "confidence": 0.78,
                        "bias": "BULLISH",
                        "key_findings": ["trend aligned"],
                        "risk_flags": [],
                    }
                    for k in orch._FAST_DOMAIN_PANEL_KEYS
                }
            },
            prompt_tokens=300,
            completion_tokens=200,
            total_tokens=500,
            estimated_cost_usd=0.001,
            latency_ms=42,
        )

    monkeypatch.setattr(NvidiaNIMClient, "chat_completion", _fake_chat)
    panel_agents = [AGENT_BY_KEY[k] for k in orch._FAST_DOMAIN_PANEL_KEYS]
    snap = {
        "instrument": "NIFTY",
        "timeframe": "5m",
        "regime": {"regime": "BULLISH_TREND", "bias": "BULLISH"},
        "indicators": {"latest_close": "25000"},
        "option_chain": {"spot_price": "25000"},
        "volatility": {"atm_iv_pct": "14"},
        "mtf_confluence": {"alignment_score": 40},
        "market_intel": {},
        "portfolio_context": {},
        "scored_strategy_candidates": [],
    }
    res = await orch._invoke_fast_domain_panel(
        panel_agents,
        snap,
        model_id="qwen/qwen4-35b-a3b",
        temp=0.1,
        max_tok=1800,
        timeout_seconds=10,
    )
    assert len(res) == len(panel_agents)
    for agent, (env, _m_id, _lat, _pt, _ct, _cost, status) in res:
        assert env.agent_key == agent.agent_key
        assert env.bias.value == "BULLISH"
        assert env.confidence == 78
        assert env.observations == ["trend aligned"]
        assert status == "VALID"


@pytest.mark.asyncio
async def test_fast_domain_panel_recovers_missing_agents_and_scales_fraction_confidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ai.agents.definitions import AGENT_BY_KEY
    from app.ai.nim.client import NIMCompletionResult, NvidiaNIMClient
    from app.ai.orchestration.pipeline import MultiAgentOrchestrator, _normalize_agent_payload
    from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
    from app.core.config import Settings

    norm_pct = _normalize_agent_payload(
        {
            "agent_key": "technical",
            "summary": "Trend aligned",
            "confidence": "85%",
            "bias": "BULLISH",
            "key_findings": ["VWAP breakout"],
            "risk_flags": ["Near call wall"],
        },
        "technical",
    )
    assert norm_pct["confidence"] == 85
    assert norm_pct["observations"] == ["VWAP breakout"]
    assert norm_pct["warnings"] == ["Near call wall"]

    settings = Settings(environment="test", nvidia_api_key="test-key", ai_two_tier_fast_mode=True)
    orch = MultiAgentOrchestrator(broker=MockBrokerAdapter(), settings=settings)

    async def _fake_partial_then_single(self, **kwargs) -> NIMCompletionResult:
        agent_key = str((kwargs.get("user_payload") or {}).get("agent_key") or "")
        if agent_key == "fast_domain_panel":
            # Missing 'microstructure_trap' intentionally; all present entries use 0-1 floats
            return NIMCompletionResult(
                model_id="nvidia/nemotron-3.5-bolt-e4b",
                content="{}",
                parsed_json={
                    "agents": {
                        k: {
                            "agent_key": k,
                            "summary": f"{k} bullish ok",
                            "confidence": 0.91,
                            "bias": "BULLISH",
                            "observations": ["EMA aligned"],
                            "warnings": [],
                        }
                        for k in orch._FAST_DOMAIN_PANEL_KEYS
                        if k != "microstructure_trap"
                    }
                },
                prompt_tokens=280,
                completion_tokens=180,
                total_tokens=460,
                estimated_cost_usd=0.001,
                latency_ms=35,
            )
        return NIMCompletionResult(
            model_id="nvidia/nemotron-3.5-bolt-e4b",
            content="{}",
            parsed_json={
                "agent_key": agent_key,
                "summary": f"{agent_key} recovered cleanly",
                "confidence": 84,
                "bias": "BULLISH",
                "observations": ["No trap detected"],
                "warnings": [],
            },
            prompt_tokens=90,
            completion_tokens=40,
            total_tokens=130,
            estimated_cost_usd=0.0005,
            latency_ms=25,
        )

    monkeypatch.setattr(NvidiaNIMClient, "chat_completion", _fake_partial_then_single)
    panel_agents = [AGENT_BY_KEY[k] for k in orch._FAST_DOMAIN_PANEL_KEYS]
    snap = {
        "instrument": "NIFTY",
        "timeframe": "5m",
        "regime": {"regime": "BULLISH_TREND", "bias": "BULLISH"},
        "indicators": {"latest_close": "25000"},
        "option_chain": {"spot_price": "25000"},
        "volatility": {"atm_iv_pct": "14"},
        "mtf_confluence": {"alignment_score": 40},
        "market_intel": {},
        "portfolio_context": {},
        "scored_strategy_candidates": [],
    }
    res = await orch._invoke_fast_domain_panel(
        panel_agents,
        snap,
        model_id="nvidia/nemotron-3.5-bolt-e4b",
        temp=0.1,
        max_tok=2400,
        timeout_seconds=15,
        fb_model="nvidia/nemotron-3.5-lightning-30b-a3b",
    )
    by_key = {a.agent_key: tup for a, tup in res}
    assert len(by_key) == len(panel_agents)
    assert by_key["technical"][0].confidence == 91
    assert by_key["microstructure_trap"][0].bias.value == "BULLISH"
    assert by_key["microstructure_trap"][0].confidence == 84
    assert not any("PANEL_MISSING_AGENT" in w for w in by_key["microstructure_trap"][0].warnings)
