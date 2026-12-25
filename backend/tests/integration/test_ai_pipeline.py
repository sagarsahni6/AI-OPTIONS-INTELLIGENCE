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
    agent_rows = agents_res.json()
    assert len(agent_rows) == 12
    assert {a["agent_key"] for a in agent_rows} >= {
        "microstructure_trap",
        "portfolio_exposure",
        "position_guardian",
    }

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
    assert len(body["agent_outputs"]) == 10  # 9 Stage-1 parallel analysts + independent_validation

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
    # Fail-closed flags were renamed from NIM_OFFLINE_DEGRADED; degraded NIM
    # must still surface a fail-closed flag and block candidates (asserted above).
    assert {
        "NIM_OFFLINE_DEGRADED",
        "NVIDIA_NIM_UNCONFIGURED_WAIT_MODE",
        "INSUFFICIENT_AGENT_QUORUM",
    } & set(fail_res["analysis"]["risk_flags"])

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
    # A1 scorecards settle against the realized 30-minute underlying move, not
    # trade P&L: the seeded BULLISH call settles only if candle/reference
    # prices exist (the earlier analyze run may persist a reference price);
    # an opposing proceeded trade never earns credit. Degraded excluded.
    tech_row = next((a for a in sb["agents"] if a["agent_key"] == "technical"), None)
    assert tech_row is not None and tech_row["calls"] == 1
    assert tech_row["settled_observations"] in (0, 1)
    # A zero realized move settles without a directional hit/miss.
    assert tech_row["directional_calls"] <= tech_row["settled_observations"]
    assert tech_row["winning_calls"] <= tech_row["directional_calls"]
    if tech_row["settled_observations"] == 0:
        assert tech_row["hit_rate_pct"] is None
    assert all(a["agent_key"] != "options_chain" for a in sb["agents"])


async def test_ai_snapshot_exposes_vrp_signal_wall_headroom_and_unambiguous_prompts(db_session) -> None:
    from app.ai.agents.definitions import AGENT_BY_KEY
    from app.market_data.ingestion.service import MarketDataService
    from app.strategies.registry import sync_strategy_catalog

    greeks_prompt = AGENT_BY_KEY["greeks_volatility"].system_prompt
    val_prompt = AGENT_BY_KEY["independent_validation"].system_prompt
    assert "negative VRP (IV < HV)" in greeks_prompt
    # A1 blinded/adversarial validator: no primary summaries, strongest case
    # against approval, negative VRP still favours debit structures.
    assert "BLINDED" in val_prompt
    assert "STRONGEST CASE AGAINST" in val_prompt
    assert "no primary agent summaries" in val_prompt
    assert "negative VRP (IV < HV) favors" in val_prompt
    assert "debit/long-volatility structures" in val_prompt
    assert "cannot override deterministic risk vetoes" in val_prompt
    assert "wall_headroom" in val_prompt
    assert "90 = all primary inputs align" in val_prompt

    broker = MockBrokerAdapter()
    await MarketDataService(broker).sync_instruments(db_session)
    await sync_strategy_catalog(db_session)
    await db_session.commit()

    orch = MultiAgentOrchestrator(broker=broker)
    snapshot = await orch.build_quant_snapshot(db_session, underlying="NIFTY", timeframe="5m")
    assert "vrp_signal" in snapshot["volatility"]
    assert snapshot["volatility"]["vrp_signal"] in {
        "NEGATIVE_VRP_CHEAP_OPTIONS_FAVORS_DEBIT_OR_LONG_VOL_BLOCK_CREDIT",
        "POSITIVE_VRP_RICH_OPTIONS_FAVORS_CREDIT_SELLING",
        "NEUTRAL_VRP_BALANCED",
    }
    assert "wall_headroom" in snapshot["option_chain"]


async def test_ai_monitor_overview_toggle_guardian_and_basket_attribution(
    client: AsyncClient,
    db_session,
) -> None:
    import uuid as _uuid
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from app.ai.learning import compute_learning_scoreboard
    from app.market_data.ingestion.service import MarketDataService
    from app.models.trading import TradeJournal
    from app.models.user import User

    await MarketDataService(MockBrokerAdapter()).sync_instruments(db_session)
    await db_session.commit()

    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "mon@aioptions.in",
            "username": "mon_admin",
            "full_name": "Monitor Admin",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "mon_admin", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # Core locked agent cannot be disabled
    lock_res = await client.patch(
        "/api/v1/ai/agents/risk",
        headers=headers,
        json={"is_enabled": False},
    )
    assert lock_res.status_code in {400, 403, 409, 422}

    # Non-core agent toggles cleanly
    off_res = await client.patch(
        "/api/v1/ai/agents/microstructure_trap",
        headers=headers,
        json={"is_enabled": False},
    )
    assert off_res.status_code == 200 and off_res.json()["is_enabled"] is False
    on_res = await client.patch(
        "/api/v1/ai/agents/microstructure_trap",
        headers=headers,
        json={"is_enabled": True},
    )
    assert on_res.status_code == 200 and on_res.json()["is_enabled"] is True

    # Monitor overview + empty guardian check
    ov_res = await client.get("/api/v1/ai/monitor/overview", headers=headers)
    assert ov_res.status_code == 200
    assert "latest_analyses" in ov_res.json()
    assert "open_positions_summary" in ov_res.json()

    g_empty = await client.post("/api/v1/ai/guardian/check", headers=headers, json={})
    assert g_empty.status_code == 200
    assert g_empty.json()["checked_positions"] == 0

    # Place an affordable paper trade (with explicit paper funds + risk budget) and run manual guardian check
    from app.models.paper import PaperAccount
    from app.paper_trading.engine import PaperTradingEngine
    from app.risk.kill_switch import get_or_create_risk_profile

    chain_res = await client.get("/api/v1/market/options/chain?underlying=NIFTY", headers=headers)
    assert chain_res.status_code == 200
    otm_ce = min(
        (row["CE"] for row in chain_res.json()["strikes"] if row.get("CE") and float(row["CE"]["ltp"]) >= 5.0),
        key=lambda c: float(c["ltp"]),
    )
    ce_ltp = float(otm_ce["ltp"])
    from sqlalchemy import select as sa_select

    mon_user = await db_session.scalar(sa_select(User).where(User.username == "mon_admin"))
    assert mon_user is not None
    prof = await get_or_create_risk_profile(db_session, mon_user.id)
    # Track 2A H7: long options size on premium-at-risk (1 lot ~7,015)
    # and the debit sleeve cap is 1% of capital, so the fixture needs
    # >= ~702k capital for the guardian-attribution order to size 1 lot.
    prof.capital_inr = Decimal("1000000.00")
    prof.risk_per_trade_pct = Decimal("1.00")
    prof.max_risk_per_trade_pct = Decimal("1.00")
    prof.max_open_exposure_pct = Decimal("80.00")
    p_acc = await PaperTradingEngine(MockBrokerAdapter()).get_or_create_account(db_session, mon_user.id)
    assert isinstance(p_acc, PaperAccount)
    p_acc.cash_balance_inr = Decimal("1000000.00")
    await db_session.commit()
    order_res = await client.post(
        "/api/v1/paper/orders",
        headers=headers,
        json={
            "trading_symbol": otm_ce["trading_symbol"],
            "side": "BUY",
            "order_type": "MARKET",
            "lots": 1,
            "stop_loss_price": f"{max(0.05, ce_ltp - 4.0):.2f}",
            "target_price": f"{ce_ltp + 8.0:.2f}",
        },
    )
    assert order_res.status_code == 200
    g_live = await client.post("/api/v1/ai/guardian/check", headers=headers, json={})
    assert g_live.status_code == 200
    assert g_live.json()["checked_positions"] == 1
    assert g_live.json()["results"][0]["guardian_action"] in {
        "HOLD",
        "TIGHTEN_TRAIL",
        "PARTIAL_SCALE_OUT",
        "EXIT_INVALIDATED",
    }

    # Basket-aware learning attribution: two legs sharing basket_id count as 1 logical trade
    from sqlalchemy import select

    user = await db_session.scalar(select(User).limit(1))
    assert user is not None
    b_uuid = str(_uuid.uuid4())
    now = datetime.now(UTC)
    for idx, pnl in enumerate((Decimal("900.00"), Decimal("-250.00"))):
        db_session.add(
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                underlying_name="BANKNIFTY",
                trading_symbol=f"BANKNIFTY29DEC265200{idx}CE",
                strategy_code="BULL_CALL_SPREAD",
                market_regime="BULLISH_TREND",
                net_pnl_inr=pnl,
                charges_inr=Decimal("20.00"),
                slippage_inr=Decimal("5.00"),
                outcome_status="WIN" if pnl > 0 else "LOSS",
                entry_ts=now - timedelta(minutes=25),
                exit_ts=now - timedelta(minutes=5),
                decision_snapshot={"basket_id": b_uuid, "side": "BUY" if idx == 0 else "SELL"},
            )
        )
    await db_session.commit()
    sb = await compute_learning_scoreboard(db_session, lookback_days=45)
    bcs = next(s for s in sb["strategies"] if s["strategy_code"] == "BULL_CALL_SPREAD")
    assert bcs["trades"] == 1
    assert Decimal(bcs["net_pnl_inr"]) == Decimal("650.00")
