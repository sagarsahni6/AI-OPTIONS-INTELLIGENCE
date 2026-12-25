"""Paper-only EV calibration (Option A, approved 2026-12-25).

Paper hurdle is EV > 0 after costs; live keeps 15% of max loss (20%
small-account). The calibration requires an explicit PAPER request AND
runtime PAPER mode with live execution disabled, so it cannot leak live.
Paper quality floor defaults to 65 and AI alignment is advisory unless
the user explicitly saved stricter values.
"""

from __future__ import annotations

import types
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.core.config import TradingMode, apply_runtime_overrides, get_settings
from app.core.time_utils import IST, utc_now
from app.models.market import Instrument
from app.models.shadow import ShadowCandidate
from app.models.user import User
from app.paper_trading.auto_trader import (
    DEFAULT_AUTO_TRADE_CONFIG,
    _normalize_config,
    _select_best_candidate_for_symbol,
    maybe_auto_trade_for_user,
    update_auto_trade_config,
)
from app.paper_trading.engine import PaperTradingEngine
from app.risk.kill_switch import get_or_create_risk_profile
from app.risk.profit_gates import evaluate_net_expectancy_hurdle, resolve_ev_hurdle_ratio
from app.shadow.service import extract_features
from app.strategies.registry import STRATEGY_BY_CODE, sync_strategy_catalog
from app.strategies.scoring import QuantEdgeContext, score_strategy_candidate


def _settings(mode: TradingMode, live: bool) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        trading_mode=mode,
        live_execution_enabled=live,
        min_expectancy_to_max_loss_ratio=Decimal("0.15"),
        small_account_expectancy_ratio=Decimal("0.20"),
    )


def test_resolver_paper_only_when_explicit_and_runtime_paper() -> None:
    paper = _settings(TradingMode.PAPER, live=False)
    assert resolve_ev_hurdle_ratio(execution_mode="PAPER", settings=paper) == (
        Decimal("0"),
        "PAPER_EV_POSITIVE",
    )
    # Small-account paper also calibrates; live small keeps 20%.
    assert resolve_ev_hurdle_ratio(execution_mode="PAPER", small_account=True, settings=paper)[0] == 0
    # No explicit request -> live hurdle even in paper runtime (fail closed).
    assert resolve_ev_hurdle_ratio(settings=paper) == (Decimal("0.15"), "LIVE")
    assert resolve_ev_hurdle_ratio(execution_mode=None, small_account=True, settings=paper) == (
        Decimal("0.20"),
        "LIVE_SMALL_ACCOUNT",
    )
    # Explicit PAPER request cannot override live runtime / live flag.
    assert resolve_ev_hurdle_ratio(
        execution_mode="PAPER", settings=_settings(TradingMode.PAPER, live=True)
    )[0] == Decimal("0.15")
    assert resolve_ev_hurdle_ratio(
        execution_mode="PAPER", settings=_settings(TradingMode.LIVE_APPROVAL_REQUIRED, live=False)
    )[0] == Decimal("0.15")
    assert resolve_ev_hurdle_ratio(execution_mode="LIVE", settings=paper)[0] == Decimal("0.15")


def _score(ev: str, ratio: Decimal):
    ctx = QuantEdgeContext(
        expected_value_inr=Decimal(ev),
        max_loss_per_lot_inr=Decimal("4021"),
        min_expectancy_ratio=ratio,
    )
    return score_strategy_candidate(
        spec=STRATEGY_BY_CODE["BULL_PUT_SPREAD"],
        market_regime="RANGE_BOUND",
        legs=[],
        reward_to_risk=Decimal("0.40"),
        atm_iv_pct=Decimal("14"),
        hv_20_pct=Decimal("12"),
        quant_context=ctx,
    )


def test_same_candidate_passes_paper_hurdle_blocked_by_live() -> None:
    # Rich-premium bull-put from the calibration simulation: EV ₹121 on
    # ₹4,021 max loss (3.0%) — positive after costs, below 5% and 15%.
    paper_ratio, _ = resolve_ev_hurdle_ratio(
        execution_mode="PAPER", settings=_settings(TradingMode.PAPER, live=False)
    )
    live_ratio, _ = resolve_ev_hurdle_ratio(settings=_settings(TradingMode.PAPER, live=False))
    assert "BELOW_EXPECTANCY_HURDLE_15PCT" not in _score("121", paper_ratio).breakdown["veto_reasons"]
    assert "BELOW_EXPECTANCY_HURDLE_15PCT" in _score("121", live_ratio).breakdown["veto_reasons"]
    # EV <= 0 still vetoes in paper (fair-premium structures stay out).
    assert "NEGATIVE_EXPECTED_VALUE" in _score("-107", paper_ratio).breakdown["veto_reasons"]
    assert "NEGATIVE_EXPECTED_VALUE" in _score("0", paper_ratio).breakdown["veto_reasons"]
    # Execution-loop re-check agrees.
    ok_paper, *_ = evaluate_net_expectancy_hurdle(
        expected_value_inr=Decimal("121"), max_loss_inr=Decimal("4021"), min_ratio=paper_ratio
    )
    ok_live, *_ = evaluate_net_expectancy_hurdle(
        expected_value_inr=Decimal("121"), max_loss_inr=Decimal("4021"), min_ratio=live_ratio
    )
    assert ok_paper is True
    assert ok_live is False


def test_paper_defaults_and_explicit_user_values() -> None:
    assert DEFAULT_AUTO_TRADE_CONFIG["min_confidence"] == 65.0
    assert DEFAULT_AUTO_TRADE_CONFIG["require_ai_alignment"] is False
    assert DEFAULT_AUTO_TRADE_CONFIG["enabled"] is False
    defaulted = _normalize_config(None)
    assert defaulted["min_confidence"] == 65.0
    assert defaulted["require_ai_alignment"] is False
    explicit = _normalize_config({"min_confidence": 80.0, "require_ai_alignment": True})
    assert explicit["min_confidence"] == 80.0
    assert explicit["require_ai_alignment"] is True


def _candidate(quality: str = "70.0") -> dict:
    return {
        "candidate_id": "cal-1",
        "strategy_code": "BULL_PUT_SPREAD",
        "direction": "BULLISH",
        "asset_class": "OPTIONS",
        "status": "CANDIDATE",
        "quality_score": quality,
        "capital_feasible": True,
        "expected_value_inr": "121.00",
        "max_loss_per_lot_inr": "4021.00",
        "reward_to_risk": "0.40",
        "veto_reasons": [],
        "entry_rule_failures": [],
        "score_breakdown": {"category": "SELLING"},
        "legs": [{"trading_symbol": "NIFTYTEST", "side": "SELL", "option_type": "PE"}],
    }


def _config(**overrides) -> dict:
    cfg = {
        "min_confidence": 65.0,
        "min_reward_to_risk": 1.2,
        "min_credit_reward_to_risk": 0.30,
        "require_ev_positive": True,
        "min_liquidity_score": 25.0,
        "require_ai_alignment": False,
    }
    cfg.update(overrides)
    return cfg


def test_quality_70_ai_advisory_selects_in_paper() -> None:
    chosen, *_rest, events, _near = _select_best_candidate_for_symbol(
        sym="NIFTY",
        sym_cands=[_candidate()],
        source_name="STRATEGY_ENGINE",
        ai_ctx=None,
        config=_config(),
    )
    assert chosen is not None
    assert [e["status"] for e in events] == ["AI_ADVISORY"]
    assert "advisory only in paper" in events[0]["reason"]


def test_explicit_ai_alignment_and_quality_floor_still_block() -> None:
    chosen, *_rest, events, _near = _select_best_candidate_for_symbol(
        sym="NIFTY",
        sym_cands=[_candidate()],
        source_name="STRATEGY_ENGINE",
        ai_ctx=None,
        config=_config(require_ai_alignment=True),
    )
    assert chosen is None
    assert events[0]["status"] == "SKIPPED_AI_REQUIRED"

    chosen80, *_r, _e, _n = _select_best_candidate_for_symbol(
        sym="NIFTY",
        sym_cands=[_candidate()],
        source_name="STRATEGY_ENGINE",
        ai_ctx=None,
        config=_config(min_confidence=80.0),
    )
    assert chosen80 is None


def test_shadow_features_stamp_calibration() -> None:
    feats = extract_features(
        {
            **_candidate(),
            "ev_hurdle_ratio": "0",
            "ev_calibration_mode": "PAPER_EV_POSITIVE",
            "execution_mode": "PAPER",
        }
    )
    assert feats["ev_hurdle_ratio"] == "0"
    assert feats["ev_calibration_mode"] == "PAPER_EV_POSITIVE"
    assert feats["execution_mode"] == "PAPER"


@pytest.mark.asyncio
async def test_paper_fill_below_live_hurdle_and_live_flag_blocks(db_session) -> None:
    """End to end: quality-70, EV ₹121 (3% of max loss), no AI -> paper fill
    under defaults; same setup with live execution enabled -> no trade."""
    from app.analytics.service import MarketDataService

    user = User(
        email="paper-cal@example.com",
        username="paper_cal",
        full_name="Paper Cal",
        password_hash="x",
        role="TRADER",
        is_active=True,
    )
    db_session.add(user)
    await db_session.flush()
    broker = MockBrokerAdapter()
    acc = await PaperTradingEngine(broker).get_or_create_account(db_session, user.id)
    acc.cash_balance_inr = Decimal("1000000.00")
    profile = await get_or_create_risk_profile(db_session, user.id)
    profile.capital_inr = Decimal("1000000.00")
    profile.risk_per_trade_pct = Decimal("1.00")
    profile.max_risk_per_trade_pct = Decimal("1.00")
    await sync_strategy_catalog(db_session)
    await MarketDataService(broker).sync_instruments(db_session)
    await db_session.commit()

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

    def make(cid: str, ev: str) -> dict:
        return {
            "candidate_id": cid,
            "strategy_code": "BULL_CALL_SPREAD",
            "direction": "BULLISH",
            "trading_style": "INTRADAY",
            "asset_class": "OPTIONS",
            "quality_score": "70.0",
            "status": "CANDIDATE",
            "capital_feasible": True,
            "suggested_lots": 1,
            "reward_to_risk": "1.55",
            "expected_value_inr": ev,
            "ev_hurdle_ratio": "0",
            "ev_calibration_mode": "PAPER_EV_POSITIVE",
            "execution_mode": "PAPER",
            "max_loss_per_lot_inr": "4021.00",
            "estimated_margin_per_lot_inr": "6500.00",
            "score_breakdown": {"category": "BUYING", "min_leg_liquidity_score": 82},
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
            "veto_reasons": [],
            "entry_rule_failures": [],
        }

    orig = get_settings()
    try:
        apply_runtime_overrides(
            trading_mode=TradingMode.PAPER, broker_adapter="mock", live_execution_enabled=False
        )
        # Only enable; quality/AI defaults are the paper calibration.
        await update_auto_trade_config(
            db_session,
            user_id=user.id,
            updates={
                "enabled": True,
                "avoid_opening_closing_window": False,
                "avoid_midday_chop_ist": False,
            },
        )
        res = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"NIFTY": [make("cal-fill-1", "121.00")]},
            ai_results=[],
            trigger_source="MANUAL",
        )
        assert len(res["executed"]) == 1, res["skipped"]
        shadow = await db_session.scalar(
            select(ShadowCandidate).where(ShadowCandidate.candidate_ref == "cal-fill-1")
        )
        assert shadow is not None
        assert shadow.features["ev_calibration_mode"] == "PAPER_EV_POSITIVE"
        assert shadow.features["ev_hurdle_ratio"] == "0"

        # Negative EV still blocked in paper.
        res_neg = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"BANKNIFTY": [make("cal-neg-1", "-107.00")]},
            ai_results=[],
            trigger_source="MANUAL",
        )
        assert res_neg["executed"] == []

        # Live execution enabled: paper auto-trader refuses entirely.
        apply_runtime_overrides(
            trading_mode=TradingMode.PAPER, broker_adapter="mock", live_execution_enabled=True
        )
        res_live = await maybe_auto_trade_for_user(
            db_session,
            broker=broker,
            user=user,
            candidates_by_symbol={"FINNIFTY": [make("cal-live-1", "121.00")]},
            ai_results=[],
            trigger_source="MANUAL",
        )
        assert res_live["executed"] == []
        assert any(s["status"] == "SKIPPED_MODE" for s in res_live["skipped"])
    finally:
        apply_runtime_overrides(
            trading_mode=orig.trading_mode,
            broker_adapter=orig.broker_adapter,
            live_execution_enabled=orig.live_execution_enabled,
        )
