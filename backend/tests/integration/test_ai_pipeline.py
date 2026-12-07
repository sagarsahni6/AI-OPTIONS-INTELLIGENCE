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
