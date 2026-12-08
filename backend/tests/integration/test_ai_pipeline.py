from __future__ import annotations

import json

import httpx
from httpx import AsyncClient

from app.ai.agents.definitions import ModelProfile
from app.ai.models.router import upsert_model_profile_config
from app.ai.nim.client import NvidiaNIMClient
from app.ai.orchestration.pipeline import MultiAgentOrchestrator
from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.core.config import Settings


async def test_ai_endpoints_and_nine_agents_integration(client: AsyncClient) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "aiadmin@aioptions.in",
            "username": "ai_admin",
            "full_name": "AI Admin",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "ai_admin", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    agents_res = await client.get("/api/v1/ai/agents", headers=headers)
    assert agents_res.status_code == 200
    assert len(agents_res.json()) == 9

    cfg_res = await client.put(
        "/api/v1/ai/models/config",
        headers=headers,
        json={"profile_name": "PRIMARY_REASONING", "model_id": "test/nim-reasoning"},
    )
    assert cfg_res.status_code == 200

    analyze_res = await client.post(
        "/api/v1/ai/analyze",
        headers=headers,
        json={"instrument": "NIFTY", "timeframe": "5m", "force": True},
    )
    assert analyze_res.status_code == 200
    body = analyze_res.json()
    assert body["analysis"]["instrument"] == "NIFTY"
    assert len(body["agent_outputs"]) == 8  # 7 analytical/strategy/risk agents + independent_validation

    runs_res = await client.get("/api/v1/ai/runs", headers=headers)
    assert runs_res.status_code == 200
    assert len(runs_res.json()) >= 1

    agents_after = await client.get("/api/v1/ai/agents", headers=headers)
    assert agents_after.status_code == 200
    sample_agent = next(a for a in agents_after.json() if a["agent_key"] == "market_regime")
    assert "latest_tokens" in sample_agent
    assert "latest_cost_usd" in sample_agent
    assert sample_agent["latest_input_data_ts"] is not None

    scan_res = await client.post(
        "/api/v1/ai/scan",
        headers=headers,
        json={"instruments": ["NIFTY", "BANKNIFTY"], "timeframe": "5m"},
    )
    assert scan_res.status_code == 200
    scan_items = scan_res.json()["results"]
    assert len(scan_items) == 2
    assert "opportunity" in scan_items[0]
    assert "data_freshness" in scan_items[0]["opportunity"]

    latest_res = await client.get("/api/v1/ai/analyses/latest?limit=5", headers=headers)
    assert latest_res.status_code == 200
    latest_items = latest_res.json()["results"]
    assert len(latest_items) >= 2
    target_aid = latest_items[0]["analysis"]["analysis_id"]

    by_id_res = await client.get(f"/api/v1/ai/analyses/{target_aid}", headers=headers)
    assert by_id_res.status_code == 200
    assert by_id_res.json()["analysis"]["analysis_id"] == target_aid
    assert "opportunity" in by_id_res.json()

    notifs_res = await client.get("/api/v1/notifications?limit=10", headers=headers)
    assert notifs_res.status_code == 200
    assert all("payload" in row for row in notifs_res.json())

    cands_res = await client.get("/api/v1/strategies/candidates?underlying=NIFTY&limit=5", headers=headers)
    assert cands_res.status_code == 200
    if cands_res.json():
        assert "strategy_code" in cands_res.json()[0]
        assert "legs_spec" in cands_res.json()[0]


async def test_independent_reviewer_rejection_blocks_candidate(db_session) -> None:
    await upsert_model_profile_config(db_session, profile=ModelProfile.FAST_ANALYTICAL, model_id="mock/fast-model")
    await upsert_model_profile_config(
        db_session, profile=ModelProfile.PRIMARY_REASONING, model_id="mock/reasoning-model"
    )
    await upsert_model_profile_config(
        db_session, profile=ModelProfile.INDEPENDENT_REVIEWER, model_id="mock/reviewer-model"
    )
    await db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        req_json = json.loads(request.content.decode("utf-8"))
        user_payload = json.loads(req_json["messages"][1]["content"])
        agent_key = user_payload["agent_key"]
        is_reviewer = agent_key == "independent_validation"
        resp_obj = {
            "agent_key": agent_key,
            "summary": "Adversarial review detected excessive spread." if is_reviewer else "Bullish setup.",
            "bias": "BULLISH",
            "confidence": 75,
            "observations": ["Observed EMA alignment"],
            "warnings": ["WIDE_SPREAD_RISK"] if is_reviewer else [],
            "invalidating_conditions": ["Close below VWAP"],
            "validation_verdict": "REJECT" if is_reviewer else None,
        }
        return httpx.Response(
            200,
            json={
                "model": req_json["model"],
                "choices": [{"message": {"content": json.dumps(resp_obj)}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 30, "total_tokens": 80},
            },
        )

    nim = NvidiaNIMClient(
        settings=Settings(environment="test", nvidia_api_key="nvapi-mock-test"),
        transport=httpx.MockTransport(handler),
    )
    orch = MultiAgentOrchestrator(broker=MockBrokerAdapter(), nim_client=nim)
    res = await orch.analyze_instrument(db_session, underlying="NIFTY", timeframe="5m", force=True)

    assert res["validation_verdict"] == "REJECT"
    assert res["analysis"]["decision"] == "REJECT"
    assert res["analysis"]["strategy_candidates"] == []


async def test_degraded_nim_fail_closed_and_snapshot_cache_and_learning(db_session) -> None:
    import uuid as _uuid
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from app.ai.learning import compute_learning_scoreboard
    from app.models.ai import AIAgentOutput, AIAnalysis, AIModelRun
    from app.models.trading import TradeJournal
    from app.models.user import User

    # 1. Fail-closed on NIM HTTP 503 failure
    def failing_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "nim_down"})

    nim_fail = NvidiaNIMClient(
        settings=Settings(environment="test", nvidia_api_key="nvapi-fail-test", nvidia_max_retries=1),
        transport=httpx.MockTransport(failing_handler),
    )
    orch = MultiAgentOrchestrator(broker=MockBrokerAdapter(), nim_client=nim_fail)
    fail_res = await orch.analyze_instrument(db_session, underlying="NIFTY", timeframe="5m", force=True)
    assert fail_res["validation_verdict"] == "INSUFFICIENT_DATA"
    assert fail_res["analysis"]["decision"] == "WAIT"
    assert fail_res["analysis"]["strategy_candidates"] == []
    assert "NIM_OFFLINE_DEGRADED" in fail_res["analysis"]["risk_flags"]

    # 2. Second non-forced call with same market state hits cache despite advancing timestamp
    cached_res = await orch.analyze_instrument(db_session, underlying="NIFTY", timeframe="5m", force=False)
    assert cached_res["cached"] is True

    # 3. Learning scoreboard: quarantine after >=10 poor trades + causal directional agent check
    user = User(
        email="learn@aioptions.in",
        username="learn_tester",
        full_name="Learn Tester",
        password_hash="hashed_pw",
    )
    db_session.add(user)
    await db_session.flush()

    now = datetime.now(UTC)
    run_id = _uuid.uuid4()
    db_session.add(
        AIModelRun(
            id=run_id,
            correlation_id="learn-corr-1",
            underlying_name="NIFTY",
            trigger_reason="TEST",
            status="COMPLETED",
        )
    )
    await db_session.flush()
    db_session.add(
        AIAnalysis(
            run_id=run_id,
            instrument="NIFTY",
            market_regime="SIDEWAYS_RANGE",
            bias="BEARISH",
            confidence=75,
            data_quality="VALID",
            decision="CANDIDATE",
            explanation="Bearish signal for test.",
            structured_payload={},
            input_data_ts=now - timedelta(minutes=25),
            created_at=now - timedelta(minutes=25),
        )
    )
    db_session.add(
        AIAgentOutput(
            run_id=run_id,
            agent_key="technical",
            model_id="test/m",
            prompt_version="v1.0.0",
            status="COMPLETED",
            validation_status="VALID",
            output_payload={"agent_key": "technical", "bias": "BULLISH", "summary": "Bull call"},
        )
    )
    db_session.add(
        AIAgentOutput(
            run_id=run_id,
            agent_key="options_chain",
            model_id="test/m",
            prompt_version="v2.0.0",
            status="DEGRADED",
            validation_status="DEGRADED_WAIT",
            output_payload={"agent_key": "options_chain", "bias": "BEARISH", "summary": "Degraded output"},
        )
    )
    # 10 losing trades for (LONG_CALL_MOMENTUM, SIDEWAYS_RANGE) -> triggers quarantine
    for idx in range(10):
        db_session.add(
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                underlying_name="NIFTY",
                trading_symbol="NIFTY29DEC2625000CE",
                strategy_code="LONG_CALL_MOMENTUM",
                market_regime="SIDEWAYS_RANGE",
                net_pnl_inr=Decimal("-1560.00"),
                charges_inr=Decimal("50.00"),
                slippage_inr=Decimal("10.00"),
                outcome_status="LOSS",
                entry_ts=(now - timedelta(minutes=20)) if idx == 0 else (now - timedelta(days=2)),
                exit_ts=(
                    (now - timedelta(minutes=10))
                    if idx == 0
                    else (now - timedelta(days=2) + timedelta(minutes=15))
                ),
            )
        )
    await db_session.commit()

    sb = await compute_learning_scoreboard(db_session, lookback_days=45)
    assert any(
        q["strategy_code"] == "LONG_CALL_MOMENTUM" and q["market_regime"] == "SIDEWAYS_RANGE"
        for q in sb["quarantined_pairs"]
    )
    # Technical agent predicted BULLISH before a losing CE trade -> wrong call (0 winning_calls); degraded excluded
    tech_row = next((a for a in sb["agents"] if a["agent_key"] == "technical"), None)
    assert tech_row is not None and tech_row["directional_calls"] == 1 and tech_row["winning_calls"] == 0
    assert all(a["agent_key"] != "options_chain" for a in sb["agents"])
