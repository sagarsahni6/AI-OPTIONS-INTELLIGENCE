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
from app.paper_trading.engine import PaperTradingEngine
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
    assert login.status_code == 200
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
        valid_ai_bull = [
            {
                "analysis": {
                    "instrument": "NIFTY",
                    "decision": "CANDIDATE",
                    "bias": "BULLISH",
                    "confidence": 86,
                    "data_quality": "VALID",
                    "market_regime": "BULLISH_TREND",
                    "risk_flags": [],
                    "strategy_candidates": [{"strategy_code": "LONG_CALL_MOMENTUM"}],
                },
                "validation_verdict": "APPROVE_FOR_RISK_CHECK",
            }
        ]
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
            ai_results=valid_ai_bull,
        )
        assert res_risk_blocked["executed"] == []
        assert res_risk_blocked["skipped"][0]["status"] == "SKIPPED_RISK"

        # 6. Raise RiskProfile via official PUT /risk/limits for test fixture setup -> >80% CANDIDATE executes
        apply_runtime_overrides(risk_loosening_next_session_only=False)
        lim_res = await client.put(
            "/api/v1/risk/limits",
            headers=headers,
            json={
                "capital_inr": "1000000.00",
                "risk_per_trade_pct": "1.00",
                "max_risk_per_trade_pct": "1.00",
                "scalping_risk_pct": "1.00",
                "intraday_risk_pct": "1.00",
                "swing_risk_pct": "1.00",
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
        apply_runtime_overrides(risk_loosening_next_session_only=True)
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
        # Fail-closed check: missing AI context when require_ai_alignment=True must NOT trade
        res_missing_ai = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [tight_valid_cand]},
            ai_results=[],
        )
        assert res_missing_ai["executed"] == []
        assert any(s["status"] == "SKIPPED_AI_REQUIRED" for s in res_missing_ai["skipped"])

        # Fail-closed check: degraded AI WAIT must NOT trade even on high quant score
        res_degraded_wait = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [tight_valid_cand]},
            ai_results=[
                {
                    "analysis": {
                        "instrument": "NIFTY",
                        "decision": "WAIT",
                        "bias": "BULLISH",
                        "confidence": 40,
                        "data_quality": "VALID",
                        "risk_flags": ["NIM_OFFLINE_DEGRADED"],
                    },
                    "validation_verdict": "INSUFFICIENT_DATA",
                }
            ],
        )
        assert res_degraded_wait["executed"] == []

        res_exec = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [tight_valid_cand]},
            ai_results=valid_ai_bull,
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
            ai_results=valid_ai_bull,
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
    db_session: AsyncSession,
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
        # Premium-at-risk sizing: fund paper capital so 1 lot fits.
        from app.models.paper import PaperAccount
        from app.risk.kill_switch import get_or_create_risk_profile

        _mtm_user = await db_session.scalar(select(User).where(User.username == "pnl_watcher"))
        _mtm_profile = await get_or_create_risk_profile(db_session, _mtm_user.id)
        _mtm_profile.capital_inr = Decimal("2000000.00")
        _mtm_profile.risk_per_trade_pct = Decimal("1.00")
        _mtm_profile.max_risk_per_trade_pct = Decimal("1.00")
        _mtm_profile.intraday_risk_pct = Decimal("1.00")
        _mtm_acc = await db_session.scalar(select(PaperAccount).where(PaperAccount.user_id == _mtm_user.id))
        if _mtm_acc is None:
            _mtm_acc = PaperAccount(user_id=_mtm_user.id)
            db_session.add(_mtm_acc)
        _mtm_acc.initial_capital_inr = Decimal("2000000.00")
        _mtm_acc.cash_balance_inr = Decimal("2000000.00")
        await db_session.commit()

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
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    apply_runtime_overrides(risk_loosening_next_session_only=False)
    await client.put(
        "/api/v1/risk/limits",
        headers=headers,
        json={
            "capital_inr": "1000000.00",
            "risk_per_trade_pct": "1.00",
            "max_risk_per_trade_pct": "1.00",
            "scalping_risk_pct": "1.00",
            "intraday_risk_pct": "1.00",
            "swing_risk_pct": "1.00",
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
    apply_runtime_overrides(risk_loosening_next_session_only=True)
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

        # 4. Re-enter and verify AI reversal hysteresis (<15m holds, >=15m exits on flip)
        ai_bull_cand = [
            {
                "analysis": {
                    "instrument": "NIFTY",
                    "decision": "CANDIDATE",
                    "bias": "BULLISH",
                    "confidence": 88,
                    "data_quality": "VALID",
                    "strategy_candidates": [{"strategy_code": "VWAP_BREAKOUT_SCALP"}],
                },
                "validation_verdict": "APPROVE_FOR_RISK_CHECK",
            }
        ]
        exec_again = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [feasible_scalp]},
            ai_results=ai_bull_cand,
        )
        assert len(exec_again["executed"]) == 1

        early_flip = await manage_open_auto_positions(
            db_session,
            broker=broker,
            user=user,
            ai_results=[
                {
                    "analysis": {
                        "instrument": "NIFTY",
                        "decision": "CANDIDATE",
                        "bias": "BEARISH",
                        "confidence": 80,
                    }
                }
            ],
            trigger_source="SCANNER",
            now_override_utc=utc_now() + timedelta(minutes=3),
        )
        assert early_flip == []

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
                        "confidence": 80,
                    }
                }
            ],
            trigger_source="SCANNER",
            now_override_utc=utc_now() + timedelta(minutes=16),
        )
        assert len(closed_reversal) == 1
        assert closed_reversal[0]["status"] == "AI_REVERSAL_EXIT"
    finally:
        apply_runtime_overrides(
            trading_mode=orig_mode,
            broker_adapter=orig_broker,
            live_execution_enabled=orig_live,
        )


async def test_submit_basket_long_straddle_honors_basket_stop_loss_and_midday_spread_bypass(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime

    import app.paper_trading.auto_trader as auto_trader_mod
    from app.core.exceptions import SafetyViolationError
    from app.core.time_utils import IST
    from app.models.market import Instrument
    from app.risk.kill_switch import get_or_create_risk_profile

    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "straddle_sl@aioptions.in",
            "username": "straddle_sl_user",
            "full_name": "Straddle User",
            "password": "StrongPassword#2026",
        },
    )
    user = await db_session.scalar(select(User).where(User.username == "straddle_sl_user"))
    assert user is not None

    broker = MockBrokerAdapter()
    paper_engine = PaperTradingEngine(broker)
    acc = await paper_engine.get_or_create_account(db_session, user.id)
    acc.cash_balance_inr = Decimal("1500000.00")
    profile = await get_or_create_risk_profile(db_session, user.id)
    profile.capital_inr = Decimal("1500000.00")
    profile.risk_per_trade_pct = Decimal("1.00")
    profile.max_risk_per_trade_pct = Decimal("1.00")
    profile.max_simultaneous_positions = 4
    await sync_strategy_catalog(db_session)
    await MarketDataService(broker).sync_instruments(db_session)
    await db_session.commit()

    orig_mode = get_settings().trading_mode
    orig_broker = get_settings().broker_adapter
    orig_live = get_settings().live_execution_enabled
    apply_runtime_overrides(trading_mode=TradingMode.PAPER, broker_adapter="mock", live_execution_enabled=False)
    try:
        ce_inst = await db_session.scalar(
            select(Instrument)
            .where(
                Instrument.underlying_name == "NIFTY",
                Instrument.option_type == "CE",
                Instrument.strike_price == Decimal("24500"),
            )
            .limit(1)
        )
        pe_inst = await db_session.scalar(
            select(Instrument)
            .where(
                Instrument.underlying_name == "NIFTY",
                Instrument.option_type == "PE",
                Instrument.strike_price == (ce_inst.strike_price if ce_inst else Decimal("24500")),
            )
            .limit(1)
        )
        assert ce_inst is not None and pe_inst is not None

        straddle_legs = [
            {"trading_symbol": ce_inst.trading_symbol, "side": "BUY"},
            {"trading_symbol": pe_inst.trading_symbol, "side": "BUY"},
        ]

        # Without explicit SL, full expiry debit (~21k > 10k risk budget) rejects R07_POSITION_SIZE
        with pytest.raises(SafetyViolationError) as exc_info:
            await paper_engine.submit_basket(
                db_session,
                user_id=user.id,
                legs=straddle_legs,
                lots=1,
                strategy_code="LOW_IV_BB_SQUEEZE_STRADDLE",
                holding_mode="INTRADAY",
            )
        assert "R07_POSITION_SIZE" in str(exc_info.value)

        # With explicit enforced basket SL (-7500 -> *1.10 = 8250 <= 10000), long debit straddle executes
        res = await paper_engine.submit_basket(
            db_session,
            user_id=user.id,
            legs=straddle_legs,
            lots=1,
            strategy_code="LOW_IV_BB_SQUEEZE_STRADDLE",
            holding_mode="INTRADAY",
            basket_stop_loss_inr=Decimal("-7500.00"),
            basket_target_inr=Decimal("12000.00"),
        )
        assert res["basket_id"]
        assert len(res["legs"]) == 2
        assert res["lots"] == 1

        # Close the straddle so the auto-trader duplicate-underlying guard
        # does not mask the midday-chop behaviour under test below.
        from app.models.paper import PaperPosition

        _positions = (
            await db_session.scalars(select(PaperPosition).where(PaperPosition.paper_account_id == acc.id))
        ).all()
        for _pp in _positions:
            _pp.status = "CLOSED"
        await db_session.commit()

        # Verify midday chop blocks unhedged single-leg buy on SCANNER, but permits AI-approved 2-leg spread
        ce_far = await db_session.scalar(
            select(Instrument)
            .where(
                Instrument.underlying_name == "NIFTY",
                Instrument.option_type == "CE",
                Instrument.strike_price != ce_inst.strike_price,
            )
            .limit(1)
        )
        assert ce_far is not None


        midday_dt = datetime(2026, 12, 8, 12, 30, tzinfo=IST).astimezone(auto_trader_mod.utc_now().tzinfo)
        monkeypatch.setattr(auto_trader_mod, "utc_now", lambda: midday_dt)
        apply_runtime_overrides(environment="development")

        from app.paper_trading.auto_trader import update_auto_trade_config

        await update_auto_trade_config(
            db_session,
            user_id=user.id,
            updates={
                "enabled": True,
                "min_confidence": 70.0,
                "avoid_midday_chop_ist": True,
                "require_ai_alignment": True,
                "allow_strategy_signals": True,
                "max_daily_auto_trades": 5,
            },
        )
        await db_session.commit()

        single_buy = {
            "candidate_id": "midday-1leg",
            "strategy_code": "LONG_CALL_MOMENTUM",
            "direction": "BULLISH",
            "trading_style": "INTRADAY",
            "quality_score": "85.0",
            "status": "CANDIDATE",
            "capital_feasible": True,
            "reward_to_risk": "1.6",
            "expected_value_inr": "1200.00",
            "max_loss_per_lot_inr": "5000.00",
            "estimated_margin_per_lot_inr": "6000.00",
            "score_breakdown": {"category": "BUYING", "min_leg_liquidity_score": 80},
            "legs": [
                {
                    "trading_symbol": ce_inst.trading_symbol,
                    "side": "BUY",
                    "option_type": "CE",
                    "strike_price": str(ce_inst.strike_price),
                    "lot_size": ce_inst.lot_size,
                    "entry_price": "140.00",
                }
            ],
            "veto_reasons": [],
        }
        ai_bull = [
            {
                "analysis": {
                    "instrument": "NIFTY",
                    "decision": "CANDIDATE",
                    "bias": "BULLISH",
                    "confidence": 85,
                    "data_quality": "VALID",
                    "strategy_candidates": [{"strategy_code": "LONG_CALL_MOMENTUM"}],
                },
                "validation_verdict": "APPROVE_FOR_RISK_CHECK",
            }
        ]
        res_1leg = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [single_buy]},
            ai_results=ai_bull,
            trigger_source="SCANNER",
        )
        assert len(res_1leg["executed"]) == 0, res_1leg
        assert any(s["status"] == "SKIPPED_MIDDAY_CHOP" for s in res_1leg["skipped"]), [
            (s.get("status"), s.get("reason")) for s in res_1leg["skipped"]
        ]

        # Verify an AI-approved 2-leg spread on FINNIFTY (monthly Tuesday) bypasses midday chop while 1-leg NIFTY skips
        fin_ces = (
            await db_session.scalars(
                select(Instrument)
                .where(
                    Instrument.underlying_name == "FINNIFTY",
                    Instrument.option_type == "CE",
                    Instrument.expiry_date >= ce_inst.expiry_date,
                    Instrument.strike_price >= Decimal("23800"),
                )
                .order_by(Instrument.expiry_date.asc(), Instrument.strike_price.asc())
                .limit(2)
            )
        ).all()
        assert len(fin_ces) == 2
        fin_ce_low, fin_ce_high = fin_ces[0], fin_ces[1]
        assert fin_ce_low.strike_price < fin_ce_high.strike_price
        spread_2leg = {
            "candidate_id": "midday-2leg",
            "strategy_code": "BULL_CALL_SPREAD",
            "direction": "BULLISH",
            "trading_style": "INTRADAY",
            "quality_score": "86.0",
            "status": "CANDIDATE",
            "capital_feasible": True,
            "reward_to_risk": "1.6",
            "expected_value_inr": "1500.00",
            "max_loss_per_lot_inr": "5000.00",
            "estimated_margin_per_lot_inr": "6000.00",
            "score_breakdown": {"category": "BUYING", "min_leg_liquidity_score": 80},
            "legs": [
                {
                    "trading_symbol": fin_ce_low.trading_symbol,
                    "side": "BUY",
                    "option_type": "CE",
                    "strike_price": str(fin_ce_low.strike_price),
                    "lot_size": fin_ce_low.lot_size,
                    "entry_price": "120.00",
                },
                {
                    "trading_symbol": fin_ce_high.trading_symbol,
                    "side": "SELL",
                    "option_type": "CE",
                    "strike_price": str(fin_ce_high.strike_price),
                    "lot_size": fin_ce_high.lot_size,
                    "entry_price": "60.00",
                },
            ],
            "veto_reasons": [],
        }
        ai_fin_bull = [
            {
                "analysis": {
                    "instrument": "FINNIFTY",
                    "decision": "CANDIDATE",
                    "bias": "BULLISH",
                    "confidence": 86,
                    "data_quality": "VALID",
                    "strategy_candidates": [{"strategy_code": "BULL_CALL_SPREAD"}],
                },
                "validation_verdict": "APPROVE_FOR_RISK_CHECK",
            }
        ]
        res_2leg = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"FINNIFTY": [spread_2leg]},
            ai_results=ai_fin_bull,
            trigger_source="SCANNER",
        )
        assert not any(s["status"] == "SKIPPED_MIDDAY_CHOP" for s in res_2leg["skipped"])
        assert len(res_2leg["executed"]) == 1, [(s.get("status"), s.get("reason")) for s in res_2leg["skipped"]]
    finally:
        apply_runtime_overrides(
            trading_mode=orig_mode,
            broker_adapter=orig_broker,
            live_execution_enabled=orig_live,
        )


async def test_watchlist_accepts_full_nifty_50_without_12_item_cap(
    client: AsyncClient,
) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "n50_watch@aioptions.in",
            "username": "n50_watch",
            "full_name": "Nifty 50 User",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "n50_watch", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    nifty_50_and_indices = [
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "ADANIENT",
        "ADANIPORTS",
        "APOLLOHOSP",
        "ASIANPAINT",
        "AXISBANK",
        "BAJAJ-AUTO",
        "BAJFINANCE",
        "BAJAJFINSV",
        "BEL",
        "BHARTIARTL",
        "CIPLA",
        "COALINDIA",
        "DRREDDY",
        "EICHERMOT",
        "ETERNAL",
        "GRASIM",
        "HCLTECH",
        "HDFCBANK",
        "HDFCLIFE",
        "HINDALCO",
        "HINDUNILVR",
        "ICICIBANK",
        "ITC",
        "INFY",
        "INDIGO",
        "JSWSTEEL",
        "JIOFIN",
        "KOTAKBANK",
        "LT",
        "M&M",
        "MARUTI",
        "MAXHEALTH",
        "NTPC",
        "NESTLEIND",
        "ONGC",
        "POWERGRID",
        "RELIANCE",
        "SBILIFE",
        "SHRIRAMFIN",
        "SBIN",
        "SUNPHARMA",
        "TCS",
        "TATACONSUM",
        "TMPV",
        "TATASTEEL",
        "TECHM",
        "TITAN",
        "TRENT",
        "ULTRACEMCO",
        "WIPRO",
    ]
    res = await client.put(
        "/api/v1/paper/auto-trade/config",
        headers=headers,
        json={"enabled": True, "scan_watchlist": nifty_50_and_indices},
    )
    assert res.status_code == 200
    saved = res.json()["config"]["scan_watchlist"]
    assert len(saved) == 53
    assert "M&M" in saved
    assert "BAJAJ-AUTO" in saved
    assert "WIPRO" in saved


async def test_auto_trader_respects_ai_veto_and_prefers_hedged_spread_and_skips_rule_veto_cleanly(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uuid as _uuid
    from datetime import datetime

    import app.paper_trading.auto_trader as auto_trader_mod
    from app.core.time_utils import IST
    from app.models.ai import AIAgentOutput, AIAnalysis, AIModelRun
    from app.models.market import Instrument
    from app.paper_trading.auto_trader import _load_recent_ai_map, update_auto_trade_config

    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "ongc_veto@aioptions.in",
            "username": "ongc_veto",
            "full_name": "Veto Tester",
            "password": "StrongPassword#2026",
        },
    )
    user = await db_session.scalar(select(User).where(User.username == "ongc_veto"))
    assert user is not None

    broker = MockBrokerAdapter()
    orig_mode = get_settings().trading_mode
    orig_broker = get_settings().broker_adapter
    orig_live = get_settings().live_execution_enabled
    apply_runtime_overrides(
        trading_mode=TradingMode.PAPER,
        broker_adapter="mock",
        live_execution_enabled=False,
    )
    try:
        await MarketDataService(broker).sync_instruments(db_session)
        await sync_strategy_catalog(db_session)
        await db_session.commit()

        pe_legs = (
            await db_session.scalars(
                select(Instrument)
                .where(
                    Instrument.underlying_name == "FINNIFTY",
                    Instrument.option_type == "PE",
                    Instrument.strike_price >= Decimal("23600"),
                )
                .order_by(Instrument.expiry_date.asc(), Instrument.strike_price.desc())
                .limit(2)
            )
        ).all()
        assert len(pe_legs) == 2
        pe_high, pe_low = pe_legs[0], pe_legs[1]
        assert pe_high.expiry_date == pe_low.expiry_date and pe_high.strike_price > pe_low.strike_price

        from app.risk.kill_switch import get_or_create_risk_profile

        profile = await get_or_create_risk_profile(db_session, user.id)
        profile.capital_inr = Decimal("1000000.00")
        profile.risk_per_trade_pct = Decimal("1.50")
        profile.max_risk_per_trade_pct = Decimal("2.00")
        acc = await PaperTradingEngine(broker).get_or_create_account(db_session, user.id)
        acc.cash_balance_inr = Decimal("1000000.00")

        midday_dt = datetime(2026, 12, 8, 12, 50, tzinfo=IST).astimezone(auto_trader_mod.utc_now().tzinfo)
        monkeypatch.setattr(auto_trader_mod, "utc_now", lambda: midday_dt)
        apply_runtime_overrides(environment="development")

        await update_auto_trade_config(
            db_session,
            user_id=user.id,
            updates={
                "enabled": True,
                "min_confidence": 70.0,
                "avoid_midday_chop_ist": True,
                "require_ai_alignment": True,
                "allow_ai_signals": True,
                "allow_strategy_signals": True,
                "max_daily_auto_trades": 4,
            },
        )
        await db_session.commit()

        # Reproduce ONGC scenario: 1-leg momentum scores 91.78 but is AI-vetoed;
        # 2-leg BEAR_PUT_SPREAD scores 90.44 and is recommended/approved by validator.
        high_single_leg = {
            "candidate_id": "vetoed-1leg",
            "strategy_code": "LONG_PUT_MOMENTUM",
            "direction": "BEARISH",
            "trading_style": "INTRADAY",
            "quality_score": "91.78",
            "status": "CANDIDATE",
            "capital_feasible": True,
            "reward_to_risk": "1.6",
            "expected_value_inr": "1100.00",
            "max_loss_per_lot_inr": "4500.00",
            "estimated_margin_per_lot_inr": "5000.00",
            "score_breakdown": {"category": "BUYING", "min_leg_liquidity_score": 82},
            "legs": [
                {
                    "trading_symbol": pe_high.trading_symbol,
                    "side": "BUY",
                    "option_type": "PE",
                    "strike_price": str(pe_high.strike_price),
                    "lot_size": pe_high.lot_size,
                    "entry_price": "120.00",
                }
            ],
            "veto_reasons": [],
        }
        approved_spread = {
            "candidate_id": "approved-2leg",
            "strategy_code": "BEAR_PUT_SPREAD",
            "direction": "BEARISH",
            "trading_style": "INTRADAY",
            "quality_score": "90.44",
            "status": "CANDIDATE",
            "capital_feasible": True,
            "reward_to_risk": "1.39",
            "expected_value_inr": "1282.66",
            "max_loss_per_lot_inr": "4712.46",
            "estimated_margin_per_lot_inr": "6000.00",
            "score_breakdown": {"category": "BUYING", "min_leg_liquidity_score": 75},
            "legs": [
                {
                    "trading_symbol": pe_high.trading_symbol,
                    "side": "BUY",
                    "option_type": "PE",
                    "strike_price": str(pe_high.strike_price),
                    "lot_size": pe_high.lot_size,
                    "entry_price": "120.00",
                },
                {
                    "trading_symbol": pe_low.trading_symbol,
                    "side": "SELL",
                    "option_type": "PE",
                    "strike_price": str(pe_low.strike_price),
                    "lot_size": pe_low.lot_size,
                    "entry_price": "60.00",
                },
            ],
            "veto_reasons": [],
        }
        rule_vetoed_high = {
            "candidate_id": "rule-veto-1",
            "strategy_code": "VWAP_CPR_PULLBACK",
            "direction": "BULLISH",
            "trading_style": "INTRADAY",
            "quality_score": "88.66",
            "status": "CANDIDATE",
            "capital_feasible": True,
            "legs": [
                {
                    "trading_symbol": pe_high.trading_symbol,
                    "side": "BUY",
                    "option_type": "CE",
                    "strike_price": str(pe_high.strike_price),
                    "lot_size": pe_high.lot_size,
                    "entry_price": "120.00",
                }
            ],
            "veto_reasons": ["NEGATIVE_EXPECTED_VALUE"],
        }

        # Persist AI run & outputs to also verify DB fallback in _load_recent_ai_map
        run_id = _uuid.uuid4()
        db_session.add(
            AIModelRun(
                id=run_id,
                correlation_id="fin-veto-corr",
                underlying_name="FINNIFTY",
                trigger_reason="TEST",
                status="COMPLETED",
            )
        )
        await db_session.flush()
        db_session.add(
            AIAnalysis(
                run_id=run_id,
                instrument="FINNIFTY",
                market_regime="BEARISH_TREND",
                bias="BEARISH",
                confidence=86,
                data_quality="VALID",
                decision="CANDIDATE",
                explanation="Approved BEAR_PUT_SPREAD",
                structured_payload={"strategy_candidates": [{"strategy_code": "BEAR_PUT_SPREAD"}]},
                input_data_ts=midday_dt,
                created_at=midday_dt,
            )
        )
        db_session.add(
            AIAgentOutput(
                run_id=run_id,
                agent_key="independent_validation",
                model_id="test/validator",
                prompt_version="v2.2.0",
                status="COMPLETED",
                validation_status="VALID",
                output_payload={
                    "agent_key": "independent_validation",
                    "summary": "BEAR_PUT_SPREAD approved",
                    "bias": "BEARISH",
                    "confidence": 85,
                    "validation_verdict": "APPROVE_FOR_RISK_CHECK",
                    "recommended_strategy_code": "BEAR_PUT_SPREAD",
                    "vetoed_strategy_codes": ["LONG_PUT_MOMENTUM"],
                },
            )
        )
        await db_session.commit()

        ai_map = await _load_recent_ai_map(db_session, ai_results=None, now=midday_dt)
        assert "FINNIFTY" in ai_map
        assert "LONG_PUT_MOMENTUM" in ai_map["FINNIFTY"]["vetoed_strategy_codes"]
        assert ai_map["FINNIFTY"]["validation_verdict"] == "APPROVE_FOR_RISK_CHECK"

        res = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={
                "FINNIFTY": [high_single_leg, approved_spread],
                "NIFTY": [rule_vetoed_high],
            },
            ai_results=None,
            trigger_source="SCANNER",
        )
        assert len(res["executed"]) == 1, res["skipped"]
        assert res["executed"][0]["strategy_code"] == "BEAR_PUT_SPREAD"
        nif_skips = [s for s in res["skipped"] if s["instrument"] == "NIFTY"]
        assert nif_skips and nif_skips[0]["status"] == "SKIPPED_RULE_VETO"
    finally:
        apply_runtime_overrides(
            trading_mode=orig_mode,
            broker_adapter=orig_broker,
            live_execution_enabled=orig_live,
        )


async def test_partial_exit_cash_basket_profit_lock_hedge_preference_and_guardian(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ai.orchestration.pipeline import MultiAgentOrchestrator
    from app.core.config import apply_runtime_overrides, get_settings
    from app.market_data.ingestion.service import MarketDataService
    from app.models.paper import PaperPosition
    from app.models.user import User
    from app.paper_trading.auto_trader import (
        _select_best_candidate_for_symbol,
        manage_open_auto_positions,
        update_auto_trade_config,
    )
    from app.paper_trading.engine import PaperTradingEngine

    settings = get_settings()
    orig_mode = settings.trading_mode
    orig_broker = settings.broker_adapter
    orig_live = settings.live_execution_enabled
    apply_runtime_overrides(trading_mode="PAPER", broker_adapter="MOCK", live_execution_enabled=False)
    try:
        broker = MockBrokerAdapter()
        await MarketDataService(broker).sync_instruments(db_session)
        await db_session.commit()

        await client.post(
            "/api/v1/auth/bootstrap",
            json={
                "email": "proauto@aioptions.in",
                "username": "pro_auto",
                "full_name": "Pro Auto",
                "password": "StrongPassword#2026",
            },
        )
        login = await client.post(
            "/api/v1/auth/login",
            json={"identifier": "pro_auto", "password": "StrongPassword#2026"},
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        user = await db_session.scalar(select(User).where(User.username == "pro_auto"))
        assert user is not None

        # 1. Partial exit cash balance accuracy (must NOT double-credit net_pnl)
        from app.risk.kill_switch import get_or_create_risk_profile

        engine = PaperTradingEngine(broker)
        prof = await get_or_create_risk_profile(db_session, user.id)
        # Premium-at-risk sizing (Track 2A H7): 2 lots need ~14k budget
        # and worst-case loss must fit the 2% daily limit.
        prof.capital_inr = Decimal("5000000.00")
        prof.risk_per_trade_pct = Decimal("0.50")
        prof.max_risk_per_trade_pct = Decimal("0.50")
        prof.max_open_exposure_pct = Decimal("80.00")
        acc = await engine.get_or_create_account(db_session, user.id)
        acc.cash_balance_inr = Decimal("5000000.00")
        await db_session.commit()

        chain = (await client.get("/api/v1/market/options/chain?underlying=NIFTY", headers=headers)).json()
        ce_cands = sorted(
            (row["CE"] for row in chain["strikes"] if row.get("CE") and float(row["CE"]["ltp"]) >= 5.0),
            key=lambda c: float(c["ltp"]),
        )
        ce_sym = ce_cands[0]["trading_symbol"]
        ce_ltp = Decimal(str(ce_cands[0]["ltp"]))
        await engine.submit_order(
            db_session,
            user_id=user.id,
            trading_symbol=ce_sym,
            side="BUY",
            order_type="MARKET",
            lots=2,
            stop_loss_price=max(Decimal("0.05"), ce_ltp - Decimal("4.00")),
            target_price=ce_ltp + Decimal("10.00"),
        )
        assert acc is not None
        cash_before_partial = acc.cash_balance_inr
        pos = await db_session.scalar(
            select(PaperPosition).where(PaperPosition.paper_account_id == acc.id, PaperPosition.status == "OPEN")
        )
        assert pos is not None
        partial_res = await engine.partial_exit_position(db_session, user_id=user.id, position_id=pos.id)
        await db_session.refresh(acc)
        cash_delta = acc.cash_balance_inr - cash_before_partial
        assert cash_delta == Decimal(partial_res["cash_delta_inr"])
        # Exit remaining runner; cash reflects 1 entry + 2 exit brokerages (~₹23.60 diff vs split net_pnl)
        await engine.exit_position(db_session, user_id=user.id, position_id=pos.id, exit_reason="TEST_CLEANUP")
        await db_session.refresh(acc)
        assert abs((acc.cash_balance_inr - Decimal("5000000.00")) - acc.realized_pnl_inr) <= Decimal("30.00")

        # 2. Auto-Hedge Upgrade Policy: prefer BULL_CALL_SPREAD when hedge_upgrade_recommended=True
        single_ce = {
            "strategy_code": "LONG_CALL_MOMENTUM",
            "direction": "BULLISH",
            "status": "CANDIDATE",
            "quality_score": 86.0,
            "reward_to_risk": 1.6,
            "expected_value_inr": 1200.0,
            "capital_feasible": True,
            "score_breakdown": {"min_leg_liquidity_score": 85.0, "hedge_upgrade_recommended": True},
            "legs": [{"trading_symbol": ce_sym, "side": "BUY", "lots": 1}],
        }
        pe_or_ce_strikes = [row["CE"] for row in chain["strikes"] if row.get("CE")]
        far_ce_sym = pe_or_ce_strikes[-1]["trading_symbol"]
        vertical_ce = {
            "strategy_code": "BULL_CALL_SPREAD",
            "direction": "BULLISH",
            "status": "CANDIDATE",
            "quality_score": 82.0,
            "reward_to_risk": 1.4,
            "expected_value_inr": 1000.0,
            "capital_feasible": True,
            "score_breakdown": {"min_leg_liquidity_score": 85.0},
            "legs": [
                {"trading_symbol": ce_sym, "side": "BUY", "lots": 1},
                {"trading_symbol": far_ce_sym, "side": "SELL", "lots": 1},
            ],
        }
        picked, _comp, _raw, _conf, _skips, _nm = _select_best_candidate_for_symbol(
            sym="NIFTY",
            sym_cands=[single_ce, vertical_ce],
            source_name="SCAN",
            ai_ctx={
                "decision": "CANDIDATE",
                "bias": "BULLISH",
                "confidence": 85.0,
                "data_quality": "VALID",
                "is_degraded": False,
                "validation_verdict": "APPROVE_FOR_RISK_CHECK",
            },
            config={"min_confidence": 80.0, "min_reward_to_risk": 1.2, "require_ev_positive": True},
            preferred_codes=["LONG_CALL_MOMENTUM"],
        )
        assert picked is not None and picked["strategy_code"] == "BULL_CALL_SPREAD"

        # 3. Basket +1R breakeven & peak-MTM trailing profit lock
        from app.models.risk import DailyRiskSnapshot

        prof.max_consecutive_losses = 5
        snaps = (await db_session.scalars(select(DailyRiskSnapshot).where(DailyRiskSnapshot.user_id == user.id))).all()
        for snap in snaps:
            snap.consecutive_losses = 0
            snap.daily_lockout_triggered = False
        await db_session.commit()

        buy_spread_sym = ce_cands[1]["trading_symbol"] if len(ce_cands) > 1 else ce_sym
        b_res = await engine.submit_basket(
            db_session,
            user_id=user.id,
            legs=[
                {"trading_symbol": buy_spread_sym, "side": "BUY", "lots": 1},
                {"trading_symbol": ce_sym, "side": "SELL", "lots": 1},
            ],
            lots=1,
            strategy_code="BULL_CALL_SPREAD",
            holding_mode="INTRADAY",
            basket_stop_loss_inr=Decimal("-1000.00"),
            basket_target_inr=Decimal("2000.00"),
        )
        import uuid as _uuid

        b_id = _uuid.UUID(str(b_res["basket_id"]))
        b_legs = list(
            (await db_session.scalars(select(PaperPosition).where(PaperPosition.basket_id == b_id))).all()
        )
        assert len(b_legs) == 2

        async def _fake_ltps(_self, _db, rows, sync_metadata=True):
            out = {}
            for r in rows:
                # Raise BUY leg to inject +1300 net MTM (>= 50% of 2000 target), hold SELL leg flat
                if r.side == "BUY":
                    out[r.id] = r.average_entry_price + (Decimal("1300.00") / Decimal(r.quantity))
                else:
                    out[r.id] = r.average_entry_price
            return out

        from datetime import UTC, datetime

        monkeypatch.setattr(PaperTradingEngine, "_resolve_open_position_ltps", _fake_ltps)
        await engine.monitor_open_positions(
            db_session,
            user_id=user.id,
            now_override_utc=datetime(2026, 12, 9, 6, 0, tzinfo=UTC),
        )
        await db_session.refresh(b_legs[0])
        assert b_legs[0].breakeven_triggered is True
        assert b_legs[0].basket_stop_loss_inr is not None and b_legs[0].basket_stop_loss_inr >= Decimal("700.00")

        # 4. Event-triggered Position Guardian closes invalidated basket on >=45% SL drawdown
        await update_auto_trade_config(db_session, user_id=user.id, updates={"enabled": True})
        for leg in b_legs:
            leg.basket_stop_loss_inr = Decimal("-1000.00")
            leg.unrealized_pnl_inr = Decimal("-300.00") if leg.side == "BUY" else Decimal("-250.00")
            leg.opened_at = utc_now() - timedelta(minutes=8)
        await db_session.commit()

        async def _fake_guardian(_self, _db, *, open_position_context):
            return {
                "run_id": "test-guardian-run",
                "underlying": open_position_context["underlying"],
                "guardian_action": "EXIT_INVALIDATED",
                "confidence": 88,
                "summary": "Thesis broken after spot lost VWAP and MTM drawdown hit -550.",
                "warnings": ["THESIS_BROKEN"],
                "validation_status": "VALID",
            }

        monkeypatch.setattr(MultiAgentOrchestrator, "run_position_guardian", _fake_guardian)
        g_closed = await manage_open_auto_positions(
            db_session,
            broker=broker,
            user=user,
            ai_results=None,
            trigger_source="MONITOR",
        )
        assert len(g_closed) == 1 and g_closed[0]["status"] == "GUARDIAN_EXIT_INVALIDATED"
    finally:
        apply_runtime_overrides(
            trading_mode=orig_mode,
            broker_adapter=orig_broker,
            live_execution_enabled=orig_live,
        )


@pytest.mark.asyncio
async def test_live_angel_batch_selection_and_busy_scan_lock(db_session: AsyncSession) -> None:
    from app.notifications.scanner import _get_scan_lock, _select_live_angel_batch, run_trade_suggestion_scan

    watchlist = ["NIFTY", "BANKNIFTY", "FINNIFTY", "RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK", "SBIN", "LT"]
    batch1 = _select_live_angel_batch(watchlist, batch_size=6)
    batch2 = _select_live_angel_batch(watchlist, batch_size=6)
    assert len(batch1) == 6
    assert len(batch2) == 6
    assert batch1[:3] == ["NIFTY", "BANKNIFTY", "FINNIFTY"]
    assert batch2[:3] == ["NIFTY", "BANKNIFTY", "FINNIFTY"]
    assert batch1[3:] != batch2[3:]

    lock = _get_scan_lock()
    async with lock:
        out = await run_trade_suggestion_scan(instruments=["NIFTY"], force=False, db=db_session)
        assert out["skipped_reason"] == "SCAN_ALREADY_IN_PROGRESS"
        assert out["scanned_instruments"] == []


@pytest.mark.asyncio
async def test_auto_trade_wait_diagnostics_when_require_ai_false_and_scan_skipped_reason(
    client: AsyncClient,
) -> None:
    from app.intel.market_pulse import NIFTY50_CONSTITUENTS
    from app.notifications.scanner import _get_scan_lock
    from app.paper_trading.auto_trader import _select_best_candidate_for_symbol

    assert "TMPV" in NIFTY50_CONSTITUENTS
    assert "TATAMOTORS" not in NIFTY50_CONSTITUENTS

    cfg = {
        "min_confidence": 70.0,
        "min_reward_to_risk": 1.2,
        "min_credit_reward_to_risk": 0.30,
        "require_ev_positive": True,
        "min_liquidity_score": 25.0,
        "require_ai_alignment": False,
    }
    # 1. WAIT + capital_feasible=False with require_ai_alignment=False must surface SKIPPED_RISK_BUDGET
    chosen, _, _, _, skips_budget, _ = _select_best_candidate_for_symbol(
        sym="NIFTY",
        sym_cands=[
            {
                "strategy_code": "EXPIRY_ZERO_DTE_DECAY",
                "asset_class": "OPTIONS",
                "status": "WAIT",
                "quality_score": 93.6,
                "capital_feasible": False,
                "sizing_note": "Per-lot risk ₹2,748.59 exceeds ₹2,500.00 budget",
                "veto_reasons": ["BELOW_EXPECTANCY_HURDLE_15PCT"],
            }
        ],
        source_name="STRATEGY_ENGINE",
        ai_ctx=None,
        config=cfg,
    )
    assert chosen is None
    assert skips_budget and skips_budget[0]["status"] == "SKIPPED_RISK_BUDGET"
    assert "2,748.59" in skips_budget[0]["reason"]

    # 2. WAIT + capital_feasible=True with veto_reasons must surface SKIPPED_RULE_VETO
    chosen2, _, _, _, skips_veto, _ = _select_best_candidate_for_symbol(
        sym="BANKNIFTY",
        sym_cands=[
            {
                "strategy_code": "BEAR_PUT_SPREAD",
                "asset_class": "OPTIONS",
                "status": "WAIT",
                "quality_score": 81.5,
                "capital_feasible": True,
                "veto_reasons": ["BELOW_EXPECTANCY_HURDLE_15PCT"],
            }
        ],
        source_name="STRATEGY_ENGINE",
        ai_ctx=None,
        config=cfg,
    )
    assert chosen2 is None
    assert skips_veto and skips_veto[0]["status"] == "SKIPPED_RULE_VETO"
    assert "BELOW_EXPECTANCY_HURDLE_15PCT" in skips_veto[0]["reason"]

    # 3. POST /paper/auto-trade/run forwards skipped_reason when scan lock is already held
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "waitdiag@aioptions.in",
            "username": "wait_diag_user",
            "full_name": "Wait Diag User",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "wait_diag_user", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    async with _get_scan_lock():
        run_res = await client.post("/api/v1/paper/auto-trade/run", headers=headers, json={"force": False})
    assert run_res.status_code == 200
    assert run_res.json()["scan_summary"]["skipped_reason"] == "SCAN_ALREADY_IN_PROGRESS"


@pytest.mark.asyncio
async def test_rms_cache_and_rss_backoff_and_et_cache(db_session: AsyncSession, monkeypatch) -> None:
    """Read-only risk status caches get_funds for 20s; pre-trade stays live; RSS caches ET & backs off 429."""
    from types import SimpleNamespace

    import httpx

    from app.core.cache import shared_cache
    from app.equity_delivery.sentiment_feeds import NewsAndSocialCollector
    from app.risk.kill_switch import get_or_create_risk_profile
    from app.risk.state import compute_live_risk_state

    # 1. RMS cache behavior in compute_live_risk_state
    user = User(
        email="rmscache@aioptions.in",
        username="rms_cache_user",
        full_name="RMS Cache User",
        password_hash="not-a-real-hash",
        role="ADMIN",
        is_active=True,
    )
    db_session.add(user)
    await db_session.flush()
    profile = await get_or_create_risk_profile(db_session, user.id)
    calls = {"funds": 0}

    class _FundsBroker:
        async def get_funds(self):
            calls["funds"] += 1
            return SimpleNamespace(net_available_inr=Decimal("100000.00"), utilized_margin_inr=Decimal("0.00"))

        async def get_positions(self):
            return []

    cache_key = f"broker:rms:{user.id}"
    await shared_cache.delete(cache_key)
    try:
        fb = _FundsBroker()
        await compute_live_risk_state(
            db_session, broker=fb, user_id=user.id, execution_mode="LIVE", profile=profile, use_funds_cache=True
        )
        await compute_live_risk_state(
            db_session, broker=fb, user_id=user.id, execution_mode="LIVE", profile=profile, use_funds_cache=True
        )
        assert calls["funds"] == 1
        await compute_live_risk_state(
            db_session, broker=fb, user_id=user.id, execution_mode="LIVE", profile=profile, use_funds_cache=False
        )
        assert calls["funds"] == 2
    finally:
        await shared_cache.delete(cache_key)

    # 2. ET RSS cached globally & Google News 429 backoff
    collector = NewsAndSocialCollector()
    await shared_cache.delete("rss:et_markets")
    await shared_cache.delete("rss:gnews_429:HDFCBANK")
    et_hits = {"n": 0}
    gn_hits = {"n": 0}

    async def _fake_get(url: str, **_kw):
        if "economictimes" in url:
            et_hits["n"] += 1
            return httpx.Response(
                200,
                text=(
                    "<rss><channel><item><title>HDFCBANK profit jump</title>"
                    "<link>https://example.com</link></item></channel></rss>"
                ),
            )
        gn_hits["n"] += 1
        return httpx.Response(429, text="Too Many Requests")

    class _FakeClient:
        get = staticmethod(_fake_get)

    try:
        r1 = await collector._fetch_et_rss(_FakeClient(), "HDFCBANK")  # type: ignore[arg-type]
        r2 = await collector._fetch_et_rss(_FakeClient(), "RELIANCE")  # type: ignore[arg-type]
        assert et_hits["n"] == 1
        assert len(r1) == 1 and r2 == []

        g1 = await collector._fetch_google_news(_FakeClient(), "HDFCBANK")  # type: ignore[arg-type]
        g2 = await collector._fetch_google_news(_FakeClient(), "HDFCBANK")  # type: ignore[arg-type]
        assert g1 == [] and g2 == []
        assert gn_hits["n"] == 1
    finally:
        await shared_cache.delete("rss:et_markets")
        await shared_cache.delete("rss:gnews_429:HDFCBANK")


async def test_paper_research_mode_safety_and_execution(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """PAPER_RESEARCH is hard-blocked outside PAPER, caps at 1 lot, keeps structural vetoes, and skips shadow proof."""
    from datetime import date, timedelta

    from app.models.market import Instrument
    from app.models.shadow import ShadowCandidate
    from app.models.system import AuditLog
    from app.paper_trading.auto_trader import update_auto_trade_config
    from app.risk.kill_switch import get_or_create_risk_profile

    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "paper_research@aioptions.in",
            "username": "paper_research_user",
            "full_name": "Paper Research User",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "paper_research_user", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    user = await db_session.scalar(select(User).where(User.username == "paper_research_user"))
    assert user is not None

    broker = MockBrokerAdapter()
    paper_engine = PaperTradingEngine(broker)
    acc = await paper_engine.get_or_create_account(db_session, user.id)
    acc.cash_balance_inr = Decimal("1000000.00")
    profile = await get_or_create_risk_profile(db_session, user.id)
    profile.capital_inr = Decimal("1000000.00")
    profile.risk_per_trade_pct = Decimal("1.50")
    profile.max_risk_per_trade_pct = Decimal("1.50")
    await sync_strategy_catalog(db_session)
    await MarketDataService(broker).sync_instruments(db_session)
    await db_session.commit()

    orig_mode = get_settings().trading_mode
    orig_broker = get_settings().broker_adapter
    orig_live = get_settings().live_execution_enabled
    try:
        # 1. Hard-blocked outside PAPER mode at the API boundary
        apply_runtime_overrides(
            trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
            broker_adapter="mock",
            live_execution_enabled=False,
        )
        blocked_resp = await client.put(
            "/api/v1/paper/auto-trade/config",
            headers=headers,
            json={"enabled": True, "paper_research_mode": True},
        )
        assert blocked_resp.status_code in {400, 403, 422}, blocked_resp.text
        assert "PAPER_RESEARCH_FORBIDDEN_IN_LIVE" in blocked_resp.text or "PAPER" in blocked_resp.text

        # 2. Switch to PAPER mode and seed a clean 2-leg NIFTY spread candidate
        apply_runtime_overrides(trading_mode=TradingMode.PAPER, broker_adapter="mock", live_execution_enabled=False)
        today_ist = utc_now().astimezone(IST).date()
        ces = (
            await db_session.scalars(
                select(Instrument)
                .where(
                    Instrument.underlying_name == "NIFTY",
                    Instrument.option_type == "CE",
                    Instrument.expiry_date >= today_ist + timedelta(days=2),
                )
                .order_by(Instrument.expiry_date.asc(), Instrument.strike_price.asc())
                .limit(2)
            )
        ).all()
        assert len(ces) == 2
        low_ce, high_ce = ces[0], ces[1]

        def _make_spread(cid: str, vetos: list[str], *, direction: str = "BULLISH", research_ev: str = "650.00"):
            return {
                "candidate_id": cid,
                "strategy_code": "BULL_CALL_SPREAD",
                "direction": direction,
                "trading_style": "INTRADAY",
                "quality_score": "84.0",
                "status": "WAIT",
                "capital_feasible": True,
                "suggested_lots": 2,
                "reward_to_risk": "1.55",
                "expected_value_inr": "-145.00",
                "paper_research_ev_inr": research_ev,
                "max_loss_per_lot_inr": "4200.00",
                "estimated_margin_per_lot_inr": "6500.00",
                "score_breakdown": {
                    "category": "BUYING",
                    "min_leg_liquidity_score": 82,
                    "paper_research_ev_inr": research_ev,
                },
                "legs": [
                    {
                        "trading_symbol": low_ce.trading_symbol,
                        "side": "BUY",
                        "option_type": "CE",
                        "strike_price": str(low_ce.strike_price),
                        "expiry_date": (low_ce.expiry_date or date.today()).isoformat(),
                        "lot_size": low_ce.lot_size,
                        "entry_price": "120.00",
                    },
                    {
                        "trading_symbol": high_ce.trading_symbol,
                        "side": "SELL",
                        "option_type": "CE",
                        "strike_price": str(high_ce.strike_price),
                        "expiry_date": (high_ce.expiry_date or date.today()).isoformat(),
                        "lot_size": high_ce.lot_size,
                        "entry_price": "60.00",
                    },
                ],
                "veto_reasons": vetos,
                "entry_rule_failures": [],
            }

        # 3. With paper_research_mode=False, WAIT + NEGATIVE_EXPECTED_VALUE must NOT execute
        await update_auto_trade_config(
            db_session,
            user_id=user.id,
            updates={
                "enabled": True,
                "min_confidence": 70.0,
                "require_ai_alignment": False,
                "require_ev_positive": True,
                "paper_research_mode": False,
                "avoid_opening_closing_window": False,
                "avoid_midday_chop_ist": False,
                "max_daily_auto_trades": 5,
            },
        )
        res_off = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [_make_spread("pr-off", ["NEGATIVE_EXPECTED_VALUE"])]},
            ai_results=[],
            trigger_source="MANUAL",
        )
        assert res_off["executed"] == []

        # 4. With paper_research_mode=True, non-EV vetoes & NEUTRAL direction stay BLOCKED
        await update_auto_trade_config(
            db_session,
            user_id=user.id,
            updates={"paper_research_mode": True},
        )
        res_vetoed = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={
                "NIFTY": [
                    _make_spread("pr-spread-veto", ["NEGATIVE_EXPECTED_VALUE", "ENTRY_WIDE_BID_ASK_SPREAD"]),
                    _make_spread("pr-neutral", ["NEGATIVE_EXPECTED_VALUE"], direction="NEUTRAL"),
                ]
            },
            ai_results=[],
            trigger_source="MANUAL",
        )
        assert res_vetoed["executed"] == []

        # 5. Eligible directional WAIT setup executes at strict 1-lot cap, tagged PAPER_RESEARCH,
        #    and excluded from ShadowCandidate.executed linkage.
        res_on = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [_make_spread("pr-ok-1", ["NEGATIVE_EXPECTED_VALUE"])]},
            ai_results=[],
            trigger_source="MANUAL",
        )
        assert len(res_on["executed"]) == 1, res_on["skipped"]
        ex = res_on["executed"][0]
        assert ex["lots"] == 1
        assert ex["paper_research"] is True
        assert "PAPER_RESEARCH" in ex["source"]
        assert ex["reason"].startswith("[PAPER_RESEARCH]")

        research_audit = await db_session.scalar(
            select(AuditLog).where(
                AuditLog.actor_user_id == user.id,
                AuditLog.action == "PAPER_AUTO_TRADE_RESEARCH_EXECUTED",
            )
        )
        assert research_audit is not None
        shadow_row = await db_session.scalar(
            select(ShadowCandidate).where(ShadowCandidate.candidate_ref == "pr-ok-1")
        )
        if shadow_row is not None:
            assert shadow_row.executed is False
    finally:
        apply_runtime_overrides(
            trading_mode=orig_mode,
            broker_adapter=orig_broker,
            live_execution_enabled=orig_live,
        )


async def test_paper_research_mode_safety_and_execution(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """PAPER_RESEARCH is hard-blocked outside PAPER, caps at 1 lot, keeps structural vetoes, and skips shadow proof."""
    from datetime import date, timedelta

    from app.core.time_utils import IST
    from app.models.market import Instrument
    from app.models.shadow import ShadowCandidate
    from app.models.system import AuditLog
    from app.paper_trading.auto_trader import update_auto_trade_config
    from app.risk.kill_switch import get_or_create_risk_profile

    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "paper_research@aioptions.in",
            "username": "paper_research_user",
            "full_name": "Paper Research User",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "paper_research_user", "password": "StrongPassword#2026"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    user = await db_session.scalar(select(User).where(User.username == "paper_research_user"))
    assert user is not None

    broker = MockBrokerAdapter()
    paper_engine = PaperTradingEngine(broker)
    acc = await paper_engine.get_or_create_account(db_session, user.id)
    acc.cash_balance_inr = Decimal("1000000.00")
    profile = await get_or_create_risk_profile(db_session, user.id)
    profile.capital_inr = Decimal("1000000.00")
    profile.risk_per_trade_pct = Decimal("1.50")
    profile.max_risk_per_trade_pct = Decimal("1.50")
    await sync_strategy_catalog(db_session)
    await MarketDataService(broker).sync_instruments(db_session)
    await db_session.commit()

    orig_mode = get_settings().trading_mode
    orig_broker = get_settings().broker_adapter
    orig_live = get_settings().live_execution_enabled
    try:
        # 1. Hard-blocked outside PAPER mode at the API boundary
        apply_runtime_overrides(
            trading_mode=TradingMode.LIVE_APPROVAL_REQUIRED,
            broker_adapter="mock",
            live_execution_enabled=False,
        )
        blocked_resp = await client.put(
            "/api/v1/paper/auto-trade/config",
            headers=headers,
            json={"enabled": True, "paper_research_mode": True},
        )
        assert blocked_resp.status_code in {400, 403, 422}, blocked_resp.text
        assert "PAPER_RESEARCH_FORBIDDEN_IN_LIVE" in blocked_resp.text or "PAPER" in blocked_resp.text

        # 2. Switch to PAPER mode and seed a clean 2-leg NIFTY spread candidate
        apply_runtime_overrides(trading_mode=TradingMode.PAPER, broker_adapter="mock", live_execution_enabled=False)
        today_ist = utc_now().astimezone(IST).date()
        ces = (
            await db_session.scalars(
                select(Instrument)
                .where(
                    Instrument.underlying_name == "NIFTY",
                    Instrument.option_type == "CE",
                    Instrument.expiry_date >= today_ist + timedelta(days=2),
                )
                .order_by(Instrument.expiry_date.asc(), Instrument.strike_price.asc())
                .limit(2)
            )
        ).all()
        assert len(ces) == 2
        low_ce, high_ce = ces[0], ces[1]

        def _make_spread(cid: str, vetos: list[str], *, direction: str = "BULLISH", research_ev: str = "650.00"):
            return {
                "candidate_id": cid,
                "strategy_code": "BULL_CALL_SPREAD",
                "direction": direction,
                "trading_style": "INTRADAY",
                "quality_score": "84.0",
                "status": "WAIT",
                "capital_feasible": True,
                "suggested_lots": 2,
                "reward_to_risk": "1.55",
                "expected_value_inr": "-145.00",
                "paper_research_ev_inr": research_ev,
                "max_loss_per_lot_inr": "4200.00",
                "estimated_margin_per_lot_inr": "6500.00",
                "score_breakdown": {
                    "category": "BUYING",
                    "min_leg_liquidity_score": 82,
                    "paper_research_ev_inr": research_ev,
                },
                "legs": [
                    {
                        "trading_symbol": low_ce.trading_symbol,
                        "side": "BUY",
                        "option_type": "CE",
                        "strike_price": str(low_ce.strike_price),
                        "expiry_date": (low_ce.expiry_date or date.today()).isoformat(),
                        "lot_size": low_ce.lot_size,
                        "entry_price": "120.00",
                    },
                    {
                        "trading_symbol": high_ce.trading_symbol,
                        "side": "SELL",
                        "option_type": "CE",
                        "strike_price": str(high_ce.strike_price),
                        "expiry_date": (high_ce.expiry_date or date.today()).isoformat(),
                        "lot_size": high_ce.lot_size,
                        "entry_price": "60.00",
                    },
                ],
                "veto_reasons": vetos,
                "entry_rule_failures": [],
            }

        # 3. With paper_research_mode=False, WAIT + NEGATIVE_EXPECTED_VALUE must NOT execute
        await update_auto_trade_config(
            db_session,
            user_id=user.id,
            updates={
                "enabled": True,
                "min_confidence": 70.0,
                "require_ai_alignment": False,
                "require_ev_positive": True,
                "paper_research_mode": False,
                "avoid_opening_closing_window": False,
                "avoid_midday_chop_ist": False,
                "max_daily_auto_trades": 5,
            },
        )
        res_off = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [_make_spread("pr-off", ["NEGATIVE_EXPECTED_VALUE"])]},
            ai_results=[],
            trigger_source="MANUAL",
        )
        assert res_off["executed"] == []

        # 4. With paper_research_mode=True, non-EV vetoes & NEUTRAL direction stay BLOCKED
        await update_auto_trade_config(
            db_session,
            user_id=user.id,
            updates={"paper_research_mode": True},
        )
        res_vetoed = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={
                "NIFTY": [
                    _make_spread("pr-spread-veto", ["NEGATIVE_EXPECTED_VALUE", "ENTRY_WIDE_BID_ASK_SPREAD"]),
                    _make_spread("pr-neutral", ["NEGATIVE_EXPECTED_VALUE"], direction="NEUTRAL"),
                ]
            },
            ai_results=[],
            trigger_source="MANUAL",
        )
        assert res_vetoed["executed"] == []

        # 5. Eligible directional WAIT setup executes at strict 1-lot cap, tagged PAPER_RESEARCH,
        #    and excluded from ShadowCandidate.executed linkage.
        res_on = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [_make_spread("pr-ok-1", ["NEGATIVE_EXPECTED_VALUE"])]},
            ai_results=[],
            trigger_source="MANUAL",
        )
        assert len(res_on["executed"]) == 1, res_on["skipped"]
        ex = res_on["executed"][0]
        assert ex["lots"] == 1
        assert ex["paper_research"] is True
        assert "PAPER_RESEARCH" in ex["source"]
        assert ex["reason"].startswith("[PAPER_RESEARCH]")

        research_audit = await db_session.scalar(
            select(AuditLog).where(
                AuditLog.actor_user_id == user.id,
                AuditLog.action == "PAPER_AUTO_TRADE_RESEARCH_EXECUTED",
            )
        )
        assert research_audit is not None
        shadow_row = await db_session.scalar(
            select(ShadowCandidate).where(ShadowCandidate.candidate_ref == "pr-ok-1")
        )
        if shadow_row is not None:
            assert shadow_row.executed is False
    finally:
        apply_runtime_overrides(
            trading_mode=orig_mode,
            broker_adapter=orig_broker,
            live_execution_enabled=orig_live,
        )
