from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerQuote
from app.core.config import DataProvenance, TradingMode, apply_runtime_overrides, get_settings
from app.core.time_utils import utc_now
from app.market_data.ingestion.service import MarketDataService
from app.models.paper import PaperPosition
from app.models.user import User
from app.paper_trading.auto_trader import manage_open_auto_positions, maybe_auto_trade_for_user
from app.strategies.registry import sync_strategy_catalog


async def test_paper_auto_trade_strict_threshold_validation_and_risk_gate(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "autotrade@aioptions.in",
            "username": "auto_trader",
            "full_name": "Auto Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "auto_trader", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # 1. Default status and config persistence
    st_res = await client.get("/api/v1/paper/auto-trade/status", headers=headers)
    assert st_res.status_code == 200
    assert st_res.json()["config"]["enabled"] is False
    assert st_res.json()["config"]["min_confidence"] == 80.0

    put_res = await client.put(
        "/api/v1/paper/auto-trade/config",
        headers=headers,
        json={
            "enabled": True,
            "min_confidence": 80.0,
            "allow_ai_signals": True,
            "allow_strategy_signals": True,
            "holding_mode": "INTRADAY",
            "max_trades_per_scan": 2,
        },
    )
    assert put_res.status_code == 200
    assert put_res.json()["config"]["enabled"] is True

    # Seed mock NIFTY chain/instruments & get a real ATM contract
    chain_res = await client.get("/api/v1/market/options/chain?underlying=NIFTY", headers=headers)
    assert chain_res.status_code == 200
    atm_row = next(s for s in chain_res.json()["strikes"] if s["is_atm"])
    ce = atm_row["CE"]
    ltp = float(ce["ltp"])
    sym = ce["trading_symbol"]

    user = await db_session.scalar(select(User).where(User.username == "auto_trader"))
    assert user is not None
    broker = MockBrokerAdapter()

    orig = get_settings()
    orig_mode = orig.trading_mode
    orig_broker = orig.broker_adapter
    orig_live = orig.live_execution_enabled
    try:
        # 2. Must skip when not in PAPER mode (currently OFFLINE)
        apply_runtime_overrides(
            trading_mode=TradingMode.OFFLINE,
            broker_adapter="mock",
            live_execution_enabled=False,
        )
        mode_skip = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={},
            ai_results=[],
        )
        assert mode_skip["executed"] == []
        assert mode_skip["skipped"][0]["status"] == "SKIPPED_MODE"

        # Enable PAPER mode
        apply_runtime_overrides(
            trading_mode=TradingMode.PAPER,
            broker_adapter="mock",
            live_execution_enabled=False,
        )

        high_loss_cand = {
            "strategy_code": "LONG_CALL_MOMENTUM",
            "asset_class": "OPTIONS",
            "trading_style": "INTRADAY",
            "status": "CANDIDATE",
            "quality_score": 88.5,
            "capital_feasible": True,
            "stop_loss_price": f"{max(1.0, ltp - 60.0):.2f}",
            "target_price": f"{ltp + 120.0:.2f}",
            "legs": [{"trading_symbol": sym, "side": "BUY"}],
        }

        # 3. Signals <= 80.0% must NOT execute ("more than 80%")
        at_80_cand = {**high_loss_cand, "quality_score": 80.0}
        res_at_80 = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [at_80_cand]},
            ai_results=[
                {
                    "analysis": {
                        "instrument": "NIFTY",
                        "decision": "CANDIDATE",
                        "confidence": 80,
                        "strategy_candidates": [{"strategy_code": "LONG_CALL_MOMENTUM"}],
                    },
                    "opportunity": {"strategy_code": "LONG_CALL_MOMENTUM"},
                }
            ],
        )
        assert res_at_80["executed"] == []

        # 4. AI REJECT/WAIT at confidence 92 must NEVER auto-execute
        res_rejected = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={},
            ai_results=[
                {
                    "analysis": {"instrument": "NIFTY", "decision": "REJECT", "confidence": 92},
                    "opportunity": {"strategy_code": "LONG_CALL_MOMENTUM"},
                }
            ],
        )
        assert res_rejected["executed"] == []
        assert res_rejected["skipped"][0]["status"] == "SKIPPED_VALIDATION"

        # 5. DeterministicRiskEngine blocks 1 lot exceeding ₹250 default risk budget
        small_sl_cand = {
            **high_loss_cand,
            "quality_score": 86.0,
            "stop_loss_price": f"{max(1.0, ltp - 15.0):.2f}",
            "target_price": f"{ltp + 30.0:.2f}",
        }
        res_risk_blocked = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [small_sl_cand]},
            ai_results=[],
        )
        assert res_risk_blocked["executed"] == []
        assert res_risk_blocked["skipped"][0]["status"] == "SKIPPED_RISK"

        # 6. Raise RiskProfile via official PUT /risk/limits with confirmation -> >80% CANDIDATE executes
        lim_res = await client.put(
            "/api/v1/risk/limits",
            headers=headers,
            json={
                "capital_inr": "300000.00",
                "risk_per_trade_pct": "2.50",
                "max_risk_per_trade_pct": "3.50",
                "scalping_risk_pct": "2.50",
                "intraday_risk_pct": "2.50",
                "swing_risk_pct": "2.50",
                "daily_loss_limit_pct": "5.00",
                "weekly_loss_limit_pct": "10.00",
                "max_simultaneous_positions": 2,
                "consecutive_loss_pause_count": 2,
                "max_open_exposure_pct": "60.00",
                "max_bid_ask_spread_pct": "2.50",
                "allow_naked_short": False,
                "allow_averaging_losers": False,
                "confirmed": True,
            },
        )
        assert lim_res.status_code == 200
        db_session.expire_all()
        user = await db_session.scalar(select(User).where(User.username == "auto_trader"))
        assert user is not None

        tight_valid_cand = {
            **high_loss_cand,
            "quality_score": 85.4,
            "stop_loss_price": f"{max(1.0, ltp * 0.78):.2f}",
            "target_price": f"{ltp * 1.45:.2f}",
        }
        res_exec = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [tight_valid_cand]},
            ai_results=[],
        )
        assert len(res_exec["executed"]) == 1, f"skipped={res_exec.get('skipped')}"
        assert res_exec["executed"][0]["instrument"] == "NIFTY"
        assert res_exec["executed"][0]["status"] == "EXECUTED"

        open_pos = (
            await db_session.scalars(select(PaperPosition).where(PaperPosition.status == "OPEN"))
        ).all()
        assert len(open_pos) == 1
        assert open_pos[0].trading_symbol == sym

        # 7. Duplicate run on same underlying skips cleanly
        res_dup = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [tight_valid_cand]},
            ai_results=[],
        )
        assert res_dup["executed"] == []
        assert res_dup["skipped"][0]["status"] == "SKIPPED_DUPLICATE"

        # 8. Manual trigger endpoint responds 200
        run_res = await client.post("/api/v1/paper/auto-trade/run", headers=headers, json={"force": True})
        assert run_res.status_code == 200
        assert "scan_summary" in run_res.json()
    finally:
        apply_runtime_overrides(
            trading_mode=orig_mode,
            broker_adapter=orig_broker,
            live_execution_enabled=orig_live,
        )


async def test_paper_live_mtm_overlay_and_portfolio_heatmap(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "pnlwatch@aioptions.in",
            "username": "pnl_watcher",
            "full_name": "PnL Watcher",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "pnl_watcher", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    orig = get_settings()
    orig_mode = orig.trading_mode
    orig_broker = orig.broker_adapter
    orig_live = orig.live_execution_enabled
    try:
        apply_runtime_overrides(
            trading_mode=TradingMode.PAPER,
            broker_adapter="mock",
            live_execution_enabled=False,
        )
        chain_res = await client.get("/api/v1/market/options/chain?underlying=NIFTY", headers=headers)
        assert chain_res.status_code == 200
        atm_row = next(s for s in chain_res.json()["strikes"] if s["is_atm"])
        ce = atm_row["CE"]
        sym = ce["trading_symbol"]
        ce_ltp = float(ce["ask_price"] or ce["ltp"])

        order_res = await client.post(
            "/api/v1/paper/orders",
            headers=headers,
            json={
                "trading_symbol": sym,
                "side": "BUY",
                "order_type": "MARKET",
                "lots": 1,
                "holding_mode": "INTRADAY",
                "stop_loss_price": f"{max(1.0, ce_ltp - 2.0):.2f}",
                "target_price": f"{ce_ltp + 5.0:.2f}",
            },
        )
        assert order_res.status_code == 200, order_res.text

        pos_res_initial = await client.get("/api/v1/paper/positions", headers=headers)
        assert pos_res_initial.status_code == 200
        open_pos = pos_res_initial.json()[0]
        entry_px = Decimal(open_pos["average_entry_price"])
        qty = int(open_pos["quantity"])
        bumped_ltp = (entry_px + Decimal("15.00")).quantize(Decimal("0.05"))
        expected_mtm = ((bumped_ltp - entry_px) * Decimal(qty)).quantize(Decimal("0.01"))

        async def _fake_quotes_map(_self: MarketDataService, instruments: list) -> dict[tuple[str, str], BrokerQuote]:
            now = utc_now()
            out: dict[tuple[str, str], BrokerQuote] = {}
            for inst in instruments:
                px = Decimal("24550.00") if inst.trading_symbol == "NIFTY" else bumped_ltp
                out[(inst.exchange, inst.token)] = BrokerQuote(
                    exchange=inst.exchange,
                    token=inst.token,
                    trading_symbol=inst.trading_symbol,
                    ltp=px,
                    open_price=px,
                    high_price=px,
                    low_price=px,
                    prev_close=px,
                    bid_price=px,
                    ask_price=px,
                    bid_qty=75,
                    ask_qty=75,
                    volume=1000,
                    open_interest=5000,
                    quote_ts_utc=now,
                    provenance=DataProvenance.PAPER,
                )
            return out

        monkeypatch.setattr(MarketDataService, "_fetch_quotes_map", _fake_quotes_map)

        # Read-only GET endpoints must immediately reflect the moved quote MTM without waiting for DB monitor writes
        pos_live = await client.get("/api/v1/paper/positions", headers=headers)
        assert pos_live.status_code == 200
        assert Decimal(pos_live.json()[0]["current_price"]) == bumped_ltp
        assert Decimal(pos_live.json()[0]["unrealized_pnl_inr"]) == expected_mtm

        acc_live = await client.get("/api/v1/paper/account", headers=headers)
        assert acc_live.status_code == 200
        acc_json = acc_live.json()
        assert Decimal(acc_json["unrealized_pnl_inr"]) == expected_mtm
        assert Decimal(acc_json["net_pnl_inr"]) == (Decimal(acc_json["realized_pnl_inr"]) + expected_mtm).quantize(
            Decimal("0.01")
        )
        assert acc_json["open_positions_count"] == 1

        dash_live = await client.get("/api/v1/dashboard/overview", headers=headers)
        assert dash_live.status_code == 200
        assert Decimal(dash_live.json()["unrealized_pnl_inr"]) == expected_mtm

        # /portfolio/heatmap must never fail with MissingGreenlet and must reflect live paper MTM
        heat_live = await client.get("/api/v1/portfolio/heatmap", headers=headers)
        assert heat_live.status_code == 200, heat_live.text
        heat_json = heat_live.json()
        assert heat_json["execution_mode"] == "PAPER"
        assert Decimal(heat_json["total_unrealized_pnl_inr"]) == expected_mtm
        assert Decimal(heat_json["positions"][0]["current_price"]) == bumped_ltp

        # Manual monitor persists MTM cleanly as well
        mon_res = await client.post("/api/v1/paper/monitor", headers=headers)
        assert mon_res.status_code == 200
    finally:
        apply_runtime_overrides(
            trading_mode=orig_mode,
            broker_adapter=orig_broker,
            live_execution_enabled=orig_live,
        )


async def test_advanced_auto_trade_gates_sizing_and_lifecycle_exits(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "advauto@aioptions.in",
            "username": "adv_auto_trader",
            "full_name": "Advanced Auto Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "adv_auto_trader", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    await client.put(
        "/api/v1/risk/limits",
        headers=headers,
        json={
            "capital_inr": "300000.00",
            "risk_per_trade_pct": "2.50",
            "max_risk_per_trade_pct": "3.50",
            "scalping_risk_pct": "2.50",
            "intraday_risk_pct": "2.50",
            "swing_risk_pct": "2.50",
            "daily_loss_limit_pct": "5.00",
            "weekly_loss_limit_pct": "10.00",
            "max_simultaneous_positions": 3,
            "consecutive_loss_pause_count": 2,
            "max_open_exposure_pct": "60.00",
            "max_bid_ask_spread_pct": "2.50",
            "allow_naked_short": False,
            "allow_averaging_losers": False,
            "confirmed": True,
        },
    )
    cfg_res = await client.put(
        "/api/v1/paper/auto-trade/config",
        headers=headers,
        json={
            "enabled": True,
            "min_confidence": 80.0,
            "allow_ai_signals": True,
            "allow_strategy_signals": True,
            "holding_mode": "INTRADAY",
            "max_trades_per_scan": 2,
            "require_ai_alignment": True,
            "min_reward_to_risk": 1.3,
            "min_liquidity_score": 25.0,
            "lot_sizing_mode": "CONFIDENCE_SCALED",
            "max_lots_per_trade": 3,
            "cooldown_minutes": 0,
            "auto_exit_on_time_stop": True,
            "auto_exit_on_ai_reversal": True,
        },
    )
    assert cfg_res.status_code == 200
    cfg_json = cfg_res.json()
    assert cfg_json["config"]["lot_sizing_mode"] == "CONFIDENCE_SCALED"
    assert cfg_json["config"]["max_lots_per_trade"] == 3
    assert "diagnostics" in cfg_json
    assert cfg_json["diagnostics"]["max_positions"] == 3

    chain_res = await client.get("/api/v1/market/options/chain?underlying=NIFTY", headers=headers)
    assert chain_res.status_code == 200
    atm_row = next(s for s in chain_res.json()["strikes"] if s["is_atm"])
    ce = atm_row["CE"]
    sym = ce["trading_symbol"]
    ltp = float(ce["ask_price"] or ce["ltp"])

    await sync_strategy_catalog(db_session)
    user = await db_session.scalar(select(User).where(User.username == "adv_auto_trader"))
    assert user is not None
    broker = MockBrokerAdapter()

    orig = get_settings()
    orig_mode = orig.trading_mode
    orig_broker = orig.broker_adapter
    orig_live = orig.live_execution_enabled
    try:
        apply_runtime_overrides(
            trading_mode=TradingMode.PAPER,
            broker_adapter="mock",
            live_execution_enabled=False,
        )

        # 1. AI REJECT blocks strategy execution when require_ai_alignment=True
        veto_cand = {
            "strategy_code": "VWAP_BREAKOUT_SCALP",
            "asset_class": "OPTIONS",
            "trading_style": "SCALPING",
            "direction": "BULLISH",
            "status": "CANDIDATE",
            "quality_score": 89.0,
            "capital_feasible": True,
            "suggested_lots": 2,
            "reward_to_risk": "1.80",
            "score_breakdown": {"min_leg_liquidity_score": 70.0},
            "stop_loss_price": f"{max(1.0, ltp - 10.0):.2f}",
            "target_price": f"{ltp + 20.0:.2f}",
            "legs": [{"trading_symbol": sym, "side": "BUY"}],
        }
        veto_res = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [veto_cand]},
            ai_results=[
                {
                    "analysis": {
                        "instrument": "NIFTY",
                        "decision": "REJECT",
                        "bias": "BEARISH",
                        "confidence": 75,
                    }
                }
            ],
        )
        assert veto_res["executed"] == []
        assert veto_res["skipped"][0]["status"] == "SKIPPED_AI_VETO"

        # 2. Infeasible top strategy falls back cleanly to feasible AI-aligned setup & scales >1 lot
        infeasible_top = {
            **veto_cand,
            "strategy_code": "LONG_CALL_MOMENTUM",
            "quality_score": 92.0,
            "capital_feasible": False,
            "suggested_lots": 0,
            "sizing_note": "1-lot max loss exceeds budget",
        }
        feasible_scalp = {
            **veto_cand,
            "quality_score": 88.5,
            "capital_feasible": True,
            "suggested_lots": 2,
            "estimated_margin_per_lot_inr": "12000.00",
        }
        exec_res = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [infeasible_top, feasible_scalp]},
            ai_results=[
                {
                    "analysis": {
                        "instrument": "NIFTY",
                        "decision": "CANDIDATE",
                        "bias": "BULLISH",
                        "confidence": 86,
                        "strategy_candidates": [{"strategy_code": "VWAP_BREAKOUT_SCALP"}],
                    }
                }
            ],
        )
        assert len(exec_res["executed"]) == 1, f"skipped={exec_res['skipped']}"
        assert exec_res["executed"][0]["strategy_code"] == "VWAP_BREAKOUT_SCALP"
        assert exec_res["executed"][0]["lots"] == 2

        # 3. Intraday time-stop closes expired VWAP_BREAKOUT_SCALP (>25m)
        closed_time_stop = await manage_open_auto_positions(
            db_session,
            broker=broker,
            user=user,
            trigger_source="MONITOR",
            now_override_utc=utc_now() + timedelta(minutes=30),
        )
        assert len(closed_time_stop) == 1
        assert closed_time_stop[0]["status"] == "TIME_STOP_EXPIRED"

        # 4. Re-enter and verify AI reversal auto-exit when AI flips to BEARISH CANDIDATE
        exec_again = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [feasible_scalp]},
            ai_results=[],
        )
        assert len(exec_again["executed"]) == 1

        closed_reversal = await manage_open_auto_positions(
            db_session,
            broker=broker,
            user=user,
            ai_results=[
                {
                    "analysis": {
                        "instrument": "NIFTY",
                        "decision": "CANDIDATE",
                        "bias": "BEARISH",
                        "confidence": 78,
                    }
                }
            ],
            trigger_source="SCANNER",
        )
        assert len(closed_reversal) == 1
        assert closed_reversal[0]["status"] == "AI_REVERSAL_EXIT"
    finally:
        apply_runtime_overrides(
            trading_mode=orig_mode,
            broker_adapter=orig_broker,
            live_execution_enabled=orig_live,
        )
