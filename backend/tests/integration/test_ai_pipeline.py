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
