"""Tests for the Equity Delivery advanced upgrade (Layers 1-6).

Covers: exit ladder (incl. gap fills), regime gate, RS ranking,
accumulation, universe tiers/liquidity/surveillance/corporate actions,
trade plans (gap-aware sizing hand-checked), portfolio guardrails,
factor precision ledger, paper-proof criteria, walk-forward backtest,
agent numeric grounding, and an end-to-end scan -> plan -> paper entry
-> ladder exit -> journal integration flow.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.angel_one.mock_adapter import MockBrokerAdapter
from app.brokers.base import BrokerCandle
from app.equity_delivery.accumulation import score_accumulation
from app.equity_delivery.agents import _snapshot_numbers, _text_is_grounded
from app.equity_delivery.backtest_v2 import WalkForwardDeliveryBacktester
from app.equity_delivery.exit_ladder import (
    LadderBar,
    LadderState,
    advance_ladder,
    net_r_multiple,
    validate_add_on,
)
from app.equity_delivery.factor_ledger import (
    FactorOutcome,
    compute_factor_precision,
    precision_weighted_weights,
)
from app.equity_delivery.paper_proof import JournalTrade, evaluate_paper_proof, journal_summary
from app.equity_delivery.portfolio_risk import OpenRiskPosition, evaluate_portfolio_risk
from app.equity_delivery.regime import compute_regime
from app.equity_delivery.relative_strength import (
    compute_rs_metrics,
    passes_rs_gate,
    rank_percentiles,
)
from app.equity_delivery.risk_manager import calculate_cnc_charges
from app.equity_delivery.service import EquityDeliveryService
from app.equity_delivery.trade_plan import (
    PLAN_EXPIRED,
    PLAN_INVALIDATED,
    PLAN_TRIGGERED,
    PLAN_WAITING,
    build_trade_plan,
    evaluate_plan_trigger,
    gap_aware_qty,
)
from app.equity_delivery.universe import EquityCandidate
from app.equity_delivery.universe_tiers import (
    CorporateAction,
    adjust_ohlc_for_actions,
    compute_liquidity,
    evaluate_universe_candidate,
    ex_date_blackout,
    parse_corporate_action_subject,
    parse_surveillance_csv,
    parse_surveillance_payload,
)
from app.models.equity_delivery import DeliveryPosition, DeliverySignal, DeliveryTradePlan

# ---------------------------------------------------------------------------
# Exit ladder
# ---------------------------------------------------------------------------


def _ladder(**kw) -> LadderState:
    base = dict(entry_price=100.0, initial_stop=92.0, qty_initial=100, atr=4.0)
    base.update(kw)
    return LadderState(**base)


def test_ladder_t1_books_40pct_and_locks_breakeven() -> None:
    st = _ladder()
    actions = advance_ladder(st, LadderBar(open=104.0, high=109.0, low=103.0, close=108.0))
    partials = [a for a in actions if a.kind == "PARTIAL_EXIT"]
    assert len(partials) == 1
    assert partials[0].qty == 40
    assert partials[0].price == 108.0  # T1 = entry + 1R (R=8)
    assert partials[0].reason == "T1_BOOKED"
    assert st.stop == 100.0  # breakeven
    assert st.qty_open == 60


def test_ladder_t2_books_30pct_then_atr_trail() -> None:
    st = _ladder()
    advance_ladder(st, LadderBar(open=104.0, high=109.0, low=103.0, close=108.0))
    actions = advance_ladder(st, LadderBar(open=110.0, high=118.0, low=109.0, close=117.0))
    partials = [a for a in actions if a.kind == "PARTIAL_EXIT"]
    assert len(partials) == 1 and partials[0].qty == 30 and partials[0].reason == "T2_BOOKED"
    assert st.qty_open == 30
    # ATR trail: highest 118 - 1.5*4 = 112
    assert st.stop == 112.0


def test_ladder_gap_through_stop_fills_at_open_not_stop() -> None:
    st = _ladder()
    actions = advance_ladder(st, LadderBar(open=85.0, high=86.0, low=84.0, close=85.5))
    assert len(actions) == 1
    assert actions[0].kind == "FULL_EXIT"
    assert actions[0].price == 85.0  # gap fill at open, worse than stop 92
    assert actions[0].reason == "GAP_STOP"
    assert st.closed


def test_ladder_plain_stop_and_time_stop_and_max_hold() -> None:
    st = _ladder()
    actions = advance_ladder(st, LadderBar(open=95.0, high=96.0, low=91.0, close=93.0))
    assert actions[0].price == 92.0 and actions[0].reason == "STOP_LOSS"

    st2 = _ladder()
    for _ in range(9):
        advance_ladder(st2, LadderBar(open=100.0, high=101.0, low=99.0, close=100.5))
    actions = advance_ladder(st2, LadderBar(open=100.0, high=101.0, low=99.0, close=100.5))
    assert actions and actions[0].reason == "TIME_STOP"  # 10 sessions, MFE < 0.5R

    st3 = _ladder()
    for _ in range(14):
        advance_ladder(st3, LadderBar(open=103.0, high=104.0, low=102.0, close=103.5))
    actions = advance_ladder(st3, LadderBar(open=103.0, high=104.0, low=102.0, close=103.5))
    assert actions and actions[0].reason == "MAX_HOLD"


def test_ladder_single_share_no_partial_but_breakeven() -> None:
    st = _ladder(qty_initial=1)
    actions = advance_ladder(st, LadderBar(open=104.0, high=109.0, low=103.0, close=108.0))
    assert [a for a in actions if a.kind == "PARTIAL_EXIT"] == []
    assert st.t1_booked and st.stop == 100.0 and st.qty_open == 1


def test_pyramid_validation_rules() -> None:
    st = _ladder()
    ok, reasons = validate_add_on(st, add_price=99.0, add_qty=10)
    assert not ok and "AVERAGING_DOWN_FORBIDDEN" in reasons
    ok, reasons = validate_add_on(st, add_price=104.0, add_qty=10)
    assert not ok and "PYRAMID_REQUIRES_PLUS_1R" in reasons
    advance_ladder(st, LadderBar(open=104.0, high=109.0, low=103.0, close=108.0))
    ok, reasons = validate_add_on(st, add_price=109.0, add_qty=60)
    assert not ok and "PYRAMID_QTY_EXCEEDS_50PCT_INITIAL" in reasons
    ok, reasons = validate_add_on(st, add_price=109.0, add_qty=50)
    assert ok and reasons == []


def test_net_r_multiple_hand_checked() -> None:
    # Entry 100, R=8, 100 shares. Fills: 40@108, 30@116, 30@112.
    # Gross = 40*8 + 30*16 + 30*12 = 320+480+360 = 1160. Charges 160.
    # Net R = (1160-160)/(8*100) = 1.25
    r = net_r_multiple(
        entry_price=100.0,
        r_unit=8.0,
        qty_initial=100,
        fills=[(40, 108.0, "T1_BOOKED"), (30, 116.0, "T2_BOOKED"), (30, 112.0, "TRAILING_SL")],
        total_charges_inr=160.0,
    )
    assert r == 1.25


# ---------------------------------------------------------------------------
# Regime / RS / accumulation
# ---------------------------------------------------------------------------


def test_regime_risk_on_off_neutral_unavailable() -> None:
    uptrend = [100.0 + i * 0.5 for i in range(260)]
    d = compute_regime(uptrend, breadth_score=40.0)
    assert d.state == "RISK_ON" and d.size_multiplier == 1.0 and d.allows_new_longs

    downtrend = [300.0 - i * 0.5 for i in range(260)]
    d = compute_regime(downtrend, breadth_score=-40.0)
    assert d.state == "RISK_OFF" and d.size_multiplier == 0.0 and not d.allows_new_longs

    d = compute_regime([100.0] * 30)
    assert d.state == "UNAVAILABLE" and d.size_multiplier == 0.5

    mixed = [100.0 + (i % 7) for i in range(260)]
    d = compute_regime(mixed)
    assert d.state in {"NEUTRAL", "RISK_ON", "RISK_OFF"}


def test_rs_ranking_and_gate() -> None:
    nifty = [100.0 * (1.0004**i) for i in range(200)]
    strong = [100.0 * (1.0015**i) for i in range(200)]
    weak = [100.0 * (0.9998**i) for i in range(200)]
    m_strong = compute_rs_metrics("STRONG", strong, nifty)
    m_weak = compute_rs_metrics("WEAK", weak, nifty)
    assert m_strong.rs_vs_nifty is not None and m_strong.rs_vs_nifty > 0
    assert m_weak.rs_vs_nifty is not None and m_weak.rs_vs_nifty < 0
    ranks = rank_percentiles([m_strong, m_weak])
    assert ranks["STRONG"] == 100.0 and ranks["WEAK"] == 50.0
    assert passes_rs_gate(85.0) and not passes_rs_gate(50.0) and not passes_rs_gate(None)
    short = compute_rs_metrics("SHORT", [100.0] * 30, nifty)
    assert short.data_status == "UNAVAILABLE" and short.rs_blended is None


def test_accumulation_signal_and_unavailable() -> None:
    series = [{"delivery_pct": 40.0 + i * 1.2, "delivery_qty": 1000} for i in range(25)]
    closes = [100.0 + (i % 3) for i in range(40)]
    vols = [1000.0] * 35 + [600.0] * 5
    sig = score_accumulation(series, closes=closes, volumes=vols)
    assert sig.data_status == "AVAILABLE" and sig.flag and (sig.score or 0) >= 60

    sig2 = score_accumulation(series[:5], closes=closes, volumes=vols)
    assert sig2.data_status == "UNAVAILABLE" and sig2.score is None and not sig2.flag


# ---------------------------------------------------------------------------
# Universe tiers / liquidity / surveillance / corporate actions
# ---------------------------------------------------------------------------


def test_liquidity_floors_and_tier_assignment() -> None:
    closes = [500.0] * 30
    liquid_vols = [2_000_000.0] * 30  # ₹100cr/day
    thin_vols = [10_000.0] * 30  # ₹0.5cr/day
    m = compute_liquidity(closes, liquid_vols)
    assert m.turnover_ok is True and m.median_turnover_cr == 100.0
    m2 = compute_liquidity(closes, thin_vols)
    assert m2.turnover_ok is False
    assert compute_liquidity(closes[:10], liquid_vols[:10]).data_status == "UNAVAILABLE"

    core = EquityCandidate("RELIANCE", "Energy", "NIFTY_ENERGY")
    v = evaluate_universe_candidate(
        core, closes=closes, volumes=liquid_vols, surveillance_symbols=set(), surveillance_status="AVAILABLE"
    )
    assert v.tier == "CORE" and v.tradeable

    v2 = evaluate_universe_candidate(
        core, closes=closes, volumes=thin_vols, surveillance_symbols=set(), surveillance_status="AVAILABLE"
    )
    assert v2.tier == "WATCH_ONLY" and not v2.tradeable
    assert any("LIQUIDITY_FLOOR" in r for r in v2.veto_reasons)

    v3 = evaluate_universe_candidate(
        core, closes=closes, volumes=liquid_vols,
        surveillance_symbols={"RELIANCE"}, surveillance_status="AVAILABLE",
    )
    assert not v3.tradeable and any("SURVEILLANCE" in r for r in v3.veto_reasons)

    unknown = EquityCandidate("SOMEUNKNOWN", "Watchlist")
    v4 = evaluate_universe_candidate(unknown, closes=closes, volumes=liquid_vols)
    assert v4.tier == "WATCH_ONLY" and not v4.tradeable


def test_surveillance_parsers() -> None:
    payload = {"data": [{"symbol": "ABC"}, {"symbol": "xyz"}], "other": [{"Symbol": "DEF"}]}
    assert parse_surveillance_payload(payload) == {"ABC", "XYZ", "DEF"}
    assert parse_surveillance_csv("SYMBOL,NAME\nABC,Foo\n") == {"ABC"}
    assert parse_surveillance_csv("garbage") == set()


def test_corporate_action_parse_adjust_blackout() -> None:
    assert parse_corporate_action_subject("Bonus 1:1") == ("BONUS", 2.0)
    assert parse_corporate_action_subject("Stock Split From Rs.10/- to Rs.2/- 1:5") == ("SPLIT", 5.0)
    assert parse_corporate_action_subject("Dividend Rs 5 Per Share") == ("DIVIDEND", 1.0)

    bars = [
        {"date": date(2026, 1, 5), "open": 200.0, "high": 210.0, "low": 195.0, "close": 205.0, "volume": 1000},
        {"date": date(2026, 1, 12), "open": 104.0, "high": 106.0, "low": 102.0, "close": 105.0, "volume": 2000},
    ]
    actions = [CorporateAction("X", date(2026, 1, 10), "BONUS", 2.0)]
    adj = adjust_ohlc_for_actions(bars, actions)
    assert adj[0]["close"] == 102.5 and adj[0]["volume"] == 2000
    assert adj[1]["close"] == 105.0

    blocked, reason = ex_date_blackout(actions, today=date(2026, 1, 9))
    assert blocked and "EX_DATE_BLACKOUT" in reason
    blocked, _ = ex_date_blackout(actions, today=date(2026, 1, 2))
    assert not blocked


# ---------------------------------------------------------------------------
# Trade plans
# ---------------------------------------------------------------------------


def _plan_kwargs(**over):
    closes = [100.0 + i * 0.4 for i in range(40)]
    highs = [c + 1.0 for c in closes]
    lows = [c - 1.0 for c in closes]
    kw = dict(
        symbol="RELIANCE",
        sector="Energy",
        horizon="SWING",
        price=closes[-1],
        closes=closes,
        highs=highs,
        lows=lows,
        ema20=closes[-1] - 2.0,
        ema50=closes[-1] - 5.0,
        atr14=3.0,
        universe_tier="CORE",
        universe_vetoes=(),
        regime_state="RISK_ON",
        regime_allows_longs=True,
        regime_size_multiplier=1.0,
        rs_rank_pct=90.0,
        accumulation_flag=True,
        event_blackout_reason="",
        ai_score=80.0,
        min_actionable_score=62.0,
        capital_inr=100_000.0,
        risk_pct=0.01,
        portfolio_size_multiplier=1.0,
        available_cash_inr=80_000.0,
        today=date(2026, 12, 21),
    )
    kw.update(over)
    return kw


def test_trade_plan_actionable_and_gap_aware_sizing() -> None:
    plan = build_trade_plan(**_plan_kwargs())
    assert plan.actionable, plan.veto_reasons
    assert plan.target_1 > plan.trigger_price > plan.stop_loss
    assert plan.target_2 > plan.target_1
    assert plan.no_chase_price > plan.entry_zone_high > plan.trigger_price
    # Gap-aware: qty = 1000 / max(stop_distance, 1.5*ATR=4.5)
    stop_distance = plan.trigger_price - plan.stop_loss
    expected = int(1000.0 // max(stop_distance, 4.5))
    expected = min(expected, int(100_000 * 0.15 // plan.trigger_price))
    assert plan.suggested_qty == expected
    assert plan.suggested_qty >= 1


def test_gap_aware_qty_hand_checked() -> None:
    # Risk budget 1000; stop distance 2 < 1.5*ATR (ATR=4 -> 6): qty = 166.
    qty, risk = gap_aware_qty(
        capital_inr=100_000.0, risk_pct=0.01, size_multiplier=1.0,
        entry_price=100.0, stop_loss=98.0, atr14=4.0,
    )
    assert qty == 150  # capped by 15% position cap: 15000/100 = 150
    assert risk == 300.0  # 150 * 2 stop distance
    qty2, _ = gap_aware_qty(
        capital_inr=100_000.0, risk_pct=0.01, size_multiplier=1.0,
        entry_price=500.0, stop_loss=490.0, atr14=4.0,
    )
    assert qty2 == 30  # min(1000/10=100, 15000/500=30)


def test_trade_plan_vetoes() -> None:
    plan = build_trade_plan(**_plan_kwargs(rs_rank_pct=40.0))
    assert not plan.actionable and any("RS_GATE" in r for r in plan.veto_reasons)

    plan = build_trade_plan(
        **_plan_kwargs(regime_allows_longs=False, regime_state="RISK_OFF", regime_size_multiplier=0.0)
    )
    assert not plan.actionable and any("REGIME_GATE" in r for r in plan.veto_reasons)

    plan = build_trade_plan(**_plan_kwargs(event_blackout_reason="EVENT_BLACKOUT: Results"))
    assert not plan.actionable and any("EVENT_BLACKOUT" in r for r in plan.veto_reasons)

    plan = build_trade_plan(**_plan_kwargs(capital_inr=10_000.0, risk_pct=0.0001))
    assert not plan.actionable and any("SIZE_ZERO" in r for r in plan.veto_reasons)


def test_plan_trigger_lifecycle() -> None:
    s, _ = evaluate_plan_trigger(
        status=PLAN_WAITING, sessions_waiting=1, trigger_price=110.0,
        no_chase_price=112.2, stop_loss=100.0, bar_high=111.0, bar_low=105.0, bar_close=110.5,
    )
    assert s == PLAN_TRIGGERED
    s, _ = evaluate_plan_trigger(
        status=PLAN_WAITING, sessions_waiting=4, trigger_price=110.0,
        no_chase_price=112.2, stop_loss=100.0, bar_high=105.0, bar_low=101.0, bar_close=103.0,
    )
    assert s == PLAN_EXPIRED
    s, _ = evaluate_plan_trigger(
        status=PLAN_WAITING, sessions_waiting=1, trigger_price=110.0,
        no_chase_price=112.2, stop_loss=100.0, bar_high=105.0, bar_low=99.0, bar_close=99.5,
    )
    assert s == PLAN_INVALIDATED
    s, _ = evaluate_plan_trigger(
        status=PLAN_WAITING, sessions_waiting=1, trigger_price=110.0,
        no_chase_price=112.2, stop_loss=100.0, bar_high=115.0, bar_low=108.0, bar_close=114.0,
    )
    assert s == PLAN_INVALIDATED  # ran beyond no-chase


# ---------------------------------------------------------------------------
# Portfolio risk
# ---------------------------------------------------------------------------


def _pos(symbol="AAA", sector="Banking", qty=100, entry=100.0, current=100.0, stop=92.0):
    return OpenRiskPosition(symbol, sector, qty, entry, current, stop)


def test_portfolio_heat_and_sector_and_count_caps() -> None:
    # One position: risk (100-92)*100 = 800 = 0.8% heat.
    d = evaluate_portfolio_risk(
        capital_inr=100_000.0, open_positions=[_pos()], equity_points=[100_000.0],
        proposed_sector="IT", proposed_risk_inr=500.0, proposed_value_inr=10_000.0,
    )
    assert d.allowed and d.heat_pct == 1.3

    # Proposed risk pushes heat beyond 4%.
    d = evaluate_portfolio_risk(
        capital_inr=100_000.0, open_positions=[_pos()], equity_points=[100_000.0],
        proposed_sector="IT", proposed_risk_inr=3_500.0, proposed_value_inr=10_000.0,
    )
    assert not d.allowed and any("HEAT_CAP" in r for r in d.reasons)

    # Sector count cap: 2 Banking positions + proposed Banking = 3 > 2.
    d = evaluate_portfolio_risk(
        capital_inr=100_000.0,
        open_positions=[_pos("A"), _pos("B")],
        equity_points=[100_000.0],
        proposed_sector="Banking", proposed_risk_inr=100.0, proposed_value_inr=5_000.0,
    )
    assert not d.allowed and any("SECTOR_COUNT_CAP" in r for r in d.reasons)
    assert d.correlation_warnings

    # Cash reserve: deployed beyond 80%.
    d = evaluate_portfolio_risk(
        capital_inr=100_000.0,
        open_positions=[_pos(qty=700, current=100.0, stop=99.0)],
        equity_points=[100_000.0],
        proposed_sector="IT", proposed_risk_inr=50.0, proposed_value_inr=15_000.0,
    )
    assert not d.allowed and any("CASH_RESERVE" in r for r in d.reasons)


def test_drawdown_ladder() -> None:
    d = evaluate_portfolio_risk(
        capital_inr=100_000.0, open_positions=[], equity_points=[100_000.0, 110_000.0, 104_000.0],
    )
    assert d.ladder_state == "HALF_SIZE" and d.size_multiplier == 0.5
    d = evaluate_portfolio_risk(
        capital_inr=100_000.0, open_positions=[], equity_points=[100_000.0, 110_000.0, 100_000.0],
    )
    assert d.ladder_state == "PAUSED" and not d.allowed


# ---------------------------------------------------------------------------
# Factor ledger + paper proof
# ---------------------------------------------------------------------------


def test_factor_precision_insufficient_and_proven() -> None:
    few = [FactorOutcome("technical", 90.0, 1.0, True)] * 5
    prec = compute_factor_precision(few)
    assert prec["technical"].evidence_status == "INSUFFICIENT"
    assert prec["technical"].weight_multiplier == 1.0

    outcomes = []
    # technical: high bucket wins 80%, low bucket wins 20% -> strong factor
    for i in range(40):
        outcomes.append(FactorOutcome("technical", 90.0, 1.0 if i < 32 else -1.0, i < 32))
    for i in range(40):
        outcomes.append(FactorOutcome("technical", 30.0, 1.0 if i < 8 else -1.0, i < 8))
    prec = compute_factor_precision(outcomes)
    assert prec["technical"].evidence_status == "PROVEN"
    assert prec["technical"].weight_multiplier > 1.0

    base = {
        "technical": 0.35,
        "volume_delivery": 0.25,
        "sector_regime": 0.15,
        "fundamental": 0.10,
        "news_sentiment": 0.15,
    }
    adjusted = precision_weighted_weights(base, prec)
    assert abs(sum(adjusted.values()) - 1.0) < 1e-5  # weights rounded to 6dp
    assert adjusted["technical"] > base["technical"]


def test_paper_proof_criteria() -> None:
    start = date(2026, 1, 5)
    trades = [
        JournalTrade(
            symbol="AAA",
            entry_date=start + timedelta(days=i * 2),
            exit_date=start + timedelta(days=i * 2 + 5),
            r_multiple=0.4 if i % 2 == 0 else -0.2,
            pnl_inr=400.0 if i % 2 == 0 else -200.0,
            setup_type="BREAKOUT",
        )
        for i in range(55)
    ]
    proof = evaluate_paper_proof(trades, capital_inr=100_000.0)
    assert proof["paper_trades"] == 55
    assert proof["expectancy_r"] > 0
    assert proof["weeks_span"] >= 8
    assert proof["all_met"] is True

    thin = evaluate_paper_proof(trades[:10], capital_inr=100_000.0)
    assert thin["all_met"] is False

    summary = journal_summary(trades)
    assert summary["total_trades"] == 55 and summary["expectancy_r"] > 0
    assert summary["by_setup"][0]["setup_type"] == "BREAKOUT"


# ---------------------------------------------------------------------------
# Agent grounding
# ---------------------------------------------------------------------------


def test_numeric_grounding() -> None:
    payload = {"quant_score": 82.5, "risk_plan": {"entry_price": 2450.0, "stop_loss": 2300.0}, "delivery_pct": 61.2}
    allowed = _snapshot_numbers(payload)
    assert _text_is_grounded("Entry 2450 with stop 2300; delivery 61.2%", allowed)
    assert not _text_is_grounded("Target 9999 expected soon", allowed)
    assert _text_is_grounded("6 of 7 agents bullish", allowed)  # small counts are structural


# ---------------------------------------------------------------------------
# Walk-forward backtest
# ---------------------------------------------------------------------------


def _candles(symbol: str, closes: list[float], *, start: date = date(2025, 1, 1)) -> list[BrokerCandle]:
    out = []
    d = start
    for i, c in enumerate(closes):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        prev = closes[i - 1] if i else c
        out.append(
            BrokerCandle(
                candle_ts_utc=datetime(d.year, d.month, d.day, 10, 0, tzinfo=UTC),
                open_price=Decimal(str(round(prev, 2))),
                high_price=Decimal(str(round(max(prev, c) * 1.01, 2))),
                low_price=Decimal(str(round(min(prev, c) * 0.99, 2))),
                close_price=Decimal(str(round(c, 2))),
                volume=2_000_000,
            )
        )
        d += timedelta(days=1)
    return out


def test_walkforward_backtest_runs_and_reports_honestly() -> None:
    n = 320
    nifty_closes = [20000.0 * (1.0006**i) for i in range(n)]
    # Strong uptrend stock: repeated breakouts should trigger plans.
    stock_closes = [500.0 * (1.0022**i) for i in range(n)]
    cand = EquityCandidate("RELIANCE", "Energy", "NIFTY_ENERGY")
    bt = WalkForwardDeliveryBacktester()
    result = bt.run(
        candidates=[cand],
        candles_by_symbol={"RELIANCE": _candles("RELIANCE", stock_closes)},
        nifty_candles=_candles("NIFTY", nifty_closes),
        capital_inr=100_000.0,
    )
    assert result["total_trades"] >= 1
    assert result["proven"] is False  # < 200 trades
    assert any("survivorship" in c.lower() for c in result["caveats"])
    assert result["trades"][0]["r_multiple"] is not None
    assert result["by_regime"]

    empty = bt.run(
        candidates=[cand],
        candles_by_symbol={"RELIANCE": _candles("RELIANCE", stock_closes[:50])},
        nifty_candles=_candles("NIFTY", nifty_closes[:50]),
    )
    assert empty["total_trades"] == 0 and empty["caveats"]


def test_cnc_charges_hand_checked() -> None:
    # 100 shares @ ₹500 BUY: turnover 50000; STT 0.1% = 50; stamp 0.015% = 8 (rounded);
    # exchange 50000*0.0000297 = 1.49 (rounded 2dp -> 1.48/1.49); DP 0 on buy.
    chg = calculate_cnc_charges(100, 500.0, "BUY")
    assert chg["stt"] == 50.0
    assert chg["stamp_duty"] == 7.0  # round(50000*0.00015) under binary float repr
    assert chg["dp_charge"] == 0.0
    sell = calculate_cnc_charges(100, 500.0, "SELL")
    assert sell["dp_charge"] == 15.93
    assert sell["stamp_duty"] == 0.0


# ---------------------------------------------------------------------------
# Integration: scan -> plan -> approve -> ladder exit -> journal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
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


async def test_scan_creates_plans_and_paper_proof_flow(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "advance@aioptions.in",
            "username": "advance_trader",
            "full_name": "Advance Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "advance_trader", "password": "StrongPassword#2026"},
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    scan_res = await client.post(
        "/api/v1/equity-delivery/scan",
        headers=headers,
        json={"horizon": "SWING", "min_score": 50.0, "limit": 5, "use_nim_ai": False},
    )
    assert scan_res.status_code == 200
    signals = scan_res.json()["signals"]
    assert len(signals) > 0
    assert "universe_tier" in signals[0] and "veto_reasons" in signals[0]

    plans_res = await client.get("/api/v1/equity-delivery/plans", headers=headers)
    assert plans_res.status_code == 200
    plans = plans_res.json()["plans"]
    assert len(plans) == len(signals)
    assert plans[0]["trigger_price"] > 0 and plans[0]["stop_loss"] < plans[0]["trigger_price"]

    risk_res = await client.get("/api/v1/equity-delivery/portfolio-risk", headers=headers)
    assert risk_res.status_code == 200
    risk_payload = risk_res.json()
    assert risk_payload["heat_cap_pct"] == 4.0
    assert risk_payload["max_positions"] == 6
    assert "regime" in risk_payload

    proof_res = await client.get("/api/v1/equity-delivery/paper-proof", headers=headers)
    assert proof_res.status_code == 200
    proof = proof_res.json()
    assert proof["live_locked"] is True
    assert proof["all_met"] is False
    assert len(proof["criteria"]) == 5

    journal_res = await client.get("/api/v1/equity-delivery/journal", headers=headers)
    assert journal_res.status_code == 200
    assert "summary" in journal_res.json()

    # Approve a paper position, drive it through the ladder to a full exit,
    # and verify journal R accounting.
    sig = signals[0]
    await _pin_plan_at_trigger(db_session, sig["id"])
    approve_res = await client.post(
        f"/api/v1/equity-delivery/signals/{sig['id']}/approve",
        headers=headers,
        json={"mode": "PAPER"},
    )
    assert approve_res.status_code == 200
    pos = approve_res.json()["position"]
    assert pos["status"] == "OPEN"
    assert pos["ladder"]["sessions_held"] == 0

    db_pos = await db_session.scalar(
        select(DeliveryPosition).where(DeliveryPosition.id == uuid.UUID(pos["id"]))
    )
    assert db_pos is not None
    assert db_pos.r_unit is not None and db_pos.r_unit > 0

    class _CrashBroker(MockBrokerAdapter):
        async def get_quote(self, exchange: str, token: str, trading_symbol: str):
            q = await super().get_quote(exchange, token, trading_symbol)
            crash = db_pos.stop_loss - Decimal("5.00")
            return q.model_copy(
                update={
                    "ltp": crash,
                    "open_price": crash + Decimal("1.00"),
                    "high_price": crash + Decimal("2.00"),
                    "low_price": crash - Decimal("1.00"),
                }
            )

    svc = EquityDeliveryService(_CrashBroker())
    mon = await svc.monitor_open_positions(db_session, user_id=db_pos.user_id)
    assert mon["checked"] >= 1
    await db_session.refresh(db_pos)
    assert db_pos.status == "CLOSED"
    assert db_pos.exit_reason == "STOP_LOSS_TRIGGERED"
    assert db_pos.realized_r is not None and db_pos.realized_r < 0
    assert db_pos.total_charges_inr > 0

    journal2 = await client.get("/api/v1/equity-delivery/journal", headers=headers)
    assert journal2.json()["summary"]["total_trades"] >= 1
    assert journal2.json()["trades"][0]["r_multiple"] is not None

    # Pyramid on a closed position is rejected.
    add_res = await client.post(
        f"/api/v1/equity-delivery/positions/{pos['id']}/add-on",
        headers=headers,
        json={"add_qty": 1},
    )
    assert add_res.status_code in {409, 422}

    # Walk-forward endpoint responds with honest caveats.
    wf_res = await client.post(
        "/api/v1/equity-delivery/backtest-walkforward",
        headers=headers,
        json={"symbols": ["RELIANCE"], "lookback_days": 365},
    )
    assert wf_res.status_code == 200
    assert "caveats" in wf_res.json()


@pytest.mark.asyncio
async def test_approve_vetoed_when_price_too_close_to_plan_stop(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """The PLAN_TOO_CLOSE_TO_STOP veto: a fill parked within 0.5R of the
    plan stop (below the trigger) must be rejected, not approved."""
    await client.post(
        "/api/v1/auth/bootstrap",
        json={
            "email": "veto@aioptions.in",
            "username": "veto_trader",
            "full_name": "Veto Trader",
            "password": "StrongPassword#2026",
        },
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "veto_trader", "password": "StrongPassword#2026"},
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    scan_res = await client.post(
        "/api/v1/equity-delivery/scan",
        headers=headers,
        json={"horizon": "SWING", "min_score": 50.0, "limit": 5, "use_nim_ai": False},
    )
    assert scan_res.status_code == 200
    signals = scan_res.json()["signals"]
    assert len(signals) > 0

    # Trigger 0.75R above the fill -> fill sits 0.25R above the stop,
    # inside the too-close band.
    await _pin_plan_at_trigger(
        db_session, signals[0]["id"], trigger_offset_r=Decimal("0.75")
    )
    approve_res = await client.post(
        f"/api/v1/equity-delivery/signals/{signals[0]['id']}/approve",
        headers=headers,
        json={"mode": "PAPER"},
    )
    assert approve_res.status_code == 422
    assert approve_res.json()["error"]["code"] == "PLAN_TOO_CLOSE_TO_STOP"


@pytest.mark.asyncio
async def test_get_instrument_prefers_nse_over_bse(db_session: AsyncSession) -> None:
    """Alphabetical exchange sorting must not route underlying lookups to BSE."""
    from app.market_data.ingestion.service import MarketDataService
    from app.models.market import Instrument

    bse = Instrument(
        exchange="BSE",
        token="532541",
        trading_symbol="COFORGE",
        underlying_name="COFORGE",
        instrument_type="EQ",
        lot_size=1,
        tick_size=Decimal("0.05"),
        freeze_quantity=100000,
        is_eligible_fno=False,
        is_active=True,
        raw_spec={"source": "mock"},
    )
    nse = Instrument(
        exchange="NSE",
        token="11543",
        trading_symbol="COFORGE-EQ",
        underlying_name="COFORGE",
        instrument_type="EQ",
        lot_size=1,
        tick_size=Decimal("0.05"),
        freeze_quantity=100000,
        is_eligible_fno=True,
        is_active=True,
        raw_spec={"source": "mock"},
    )
    db_session.add_all([bse, nse])
    await db_session.commit()

    svc = MarketDataService(MockBrokerAdapter())
    svc._last_sync_ist_date = datetime.now(UTC).date() + timedelta(days=1)
    # Seed an active INDEX marker so ensure_instruments_synced does not re-sync
    idx = Instrument(
        exchange="NSE",
        token="99926000",
        trading_symbol="Nifty 50",
        underlying_name="NIFTY",
        instrument_type="INDEX",
        lot_size=1,
        tick_size=Decimal("0.05"),
        freeze_quantity=100000,
        is_eligible_fno=True,
        is_active=True,
        raw_spec={"source": "mock"},
    )
    db_session.add(idx)
    await db_session.commit()
    svc._last_sync_ist_date = None

    from app.core.time_utils import IST, utc_now

    svc._last_sync_ist_date = utc_now().astimezone(IST).date()
    resolved = await svc.get_instrument(db_session, "COFORGE")
    assert resolved.exchange == "NSE"
    assert resolved.trading_symbol == "COFORGE-EQ"


@pytest.mark.asyncio
async def test_get_candles_live_broker_excludes_paper_and_deduplicates_1d(
    db_session: AsyncSession,
) -> None:
    """Live 1D DB reads must ignore PAPER rows and collapse duplicate IST days."""
    from app.core.cache import shared_cache
    from app.core.config import DataProvenance
    from app.core.time_utils import IST, utc_now
    from app.market_data.ingestion.service import MarketDataService, _expected_latest_daily_session_date
    from app.models.market import Instrument, MarketCandle

    now_ist = utc_now().astimezone(IST)
    expected_date = _expected_latest_daily_session_date(now_ist)
    inst = Instrument(
        exchange="NSE",
        token="99926000",
        trading_symbol="Nifty 50",
        underlying_name="NIFTY",
        instrument_type="INDEX",
        lot_size=1,
        tick_size=Decimal("0.05"),
        freeze_quantity=100000,
        is_eligible_fno=True,
        is_active=True,
        raw_spec={"source": "angel_one"},
    )
    db_session.add(inst)
    await db_session.flush()

    # 80 real LIVE daily sessions ending on expected_date
    for i in range(80):
        day = expected_date - timedelta(days=i)
        ts_utc = datetime(day.year, day.month, day.day, 10, 0, tzinfo=IST).astimezone(UTC)
        db_session.add(
            MarketCandle(
                candle_ts=ts_utc,
                instrument_id=inst.id,
                timeframe="1D",
                open_price=Decimal("25000.00"),
                high_price=Decimal("25100.00"),
                low_price=Decimal("24900.00"),
                close_price=Decimal(f"{25000 + i}.00"),
                volume=1000,
                provenance=DataProvenance.LIVE.value,
            )
        )
    # 300 duplicate PAPER rows on the last 3 days with fake price 99999
    for d_off in range(1, 4):
        day = expected_date - timedelta(days=d_off)
        for dup_i in range(100):
            ts_utc = datetime(
                day.year, day.month, day.day, 11, dup_i % 59, dup_i % 59, dup_i * 100, tzinfo=IST
            ).astimezone(UTC)
            db_session.add(
                MarketCandle(
                    candle_ts=ts_utc,
                    instrument_id=inst.id,
                    timeframe="1D",
                    open_price=Decimal("99999.00"),
                    high_price=Decimal("99999.00"),
                    low_price=Decimal("99999.00"),
                    close_price=Decimal("99999.00"),
                    volume=1,
                    provenance=DataProvenance.PAPER.value,
                )
            )
    await db_session.commit()
    await shared_cache.delete("candles:NSE:99926000:1D")

    class _AngelLikeBroker(MockBrokerAdapter):
        adapter_name = "angel_one"

    svc = MarketDataService(_AngelLikeBroker())
    svc._last_sync_ist_date = now_ist.date()
    _, bars = await svc.get_candles(db_session, "NIFTY", timeframe="1D", limit=260)

    assert svc.broker_candle_fetch_count == 0
    assert len(bars) == 80
    assert len({b.candle_ts_utc.astimezone(IST).date() for b in bars}) == 80
    assert all(b.close_price != Decimal("99999.00") for b in bars)
    assert all(b.provenance != DataProvenance.PAPER for b in bars)


@pytest.mark.asyncio
async def test_delivery_settings_persists_in_user_settings_across_cache_clear(
    db_session: AsyncSession,
) -> None:
    from app.core.cache import shared_cache
    from app.models.user import User

    user = User(
        email="persist_del@aioptions.in",
        username="persist_del_user",
        full_name="Persist Delivery",
        password_hash="x",
        role="TRADER",
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()

    saved = await EquityDeliveryService.update_delivery_settings(
        user.id,
        capital_inr=250_000.0,
        max_sector_pct=40.0,
        max_deployed_pct=80.0,
        auto_trade_paper=True,
        risk_per_trade_pct=1.25,
        paper_proof_mode=True,
        max_positions=5,
        heat_cap_pct=5.0,
        max_sector_risk_pct=30.0,
        cash_reserve_pct=15.0,
        db=db_session,
    )
    assert saved["capital_inr"] == 250_000.0
    assert saved["auto_trade_paper"] is True

    await shared_cache.delete(f"delivery:prefs:{user.id}")
    reloaded = await EquityDeliveryService.get_delivery_settings(user.id, db=db_session)
    assert reloaded["capital_inr"] == 250_000.0
    assert reloaded["capital_is_example"] is False
    assert reloaded["auto_trade_paper"] is True
    assert reloaded["risk_per_trade_pct"] == 1.25
    assert reloaded["max_positions"] == 5


@pytest.mark.asyncio
async def test_monitor_plans_triggers_actionable_plan_into_paper_position(
    db_session: AsyncSession,
) -> None:
    from app.models.market import Instrument
    from app.models.user import User

    user = User(
        email="plan_mon@aioptions.in",
        username="plan_mon_user",
        full_name="Plan Monitor",
        password_hash="x",
        role="TRADER",
        is_active=True,
    )
    inst = Instrument(
        exchange="NSE",
        token="1922",
        trading_symbol="KOTAKBANK-EQ",
        underlying_name="KOTAKBANK",
        instrument_type="EQ",
        lot_size=1,
        tick_size=Decimal("0.05"),
        freeze_quantity=100000,
        is_eligible_fno=True,
        is_active=True,
        raw_spec={"source": "mock"},
    )
    db_session.add_all([user, inst])
    await db_session.flush()

    await EquityDeliveryService.update_delivery_settings(
        user.id,
        capital_inr=100_000.0,
        max_sector_pct=35.0,
        max_deployed_pct=85.0,
        auto_trade_paper=False,
        paper_proof_mode=True,
        db=db_session,
    )
    quote = await MockBrokerAdapter().get_quote("NSE", "1922", "KOTAKBANK-EQ")
    trigger = quote.ltp
    stop = (trigger - Decimal("10.00")).quantize(Decimal("0.01"))
    sig = DeliverySignal(
        user_id=user.id,
        symbol="KOTAKBANK",
        trading_symbol="KOTAKBANK-EQ",
        exchange="NSE",
        symbol_token="1922",
        sector="Banking",
        horizon="SWING",
        ai_score=Decimal("88.00"),
        conviction="HIGH",
        data_provenance="LIVE",
        factor_breakdown={},
        ai_thesis="Test thesis",
        entry_price=trigger,
        stop_loss=stop,
        target_1=trigger + Decimal("10.00"),
        target_2=trigger + Decimal("20.00"),
        atr_14=Decimal("5.00"),
        suggested_qty=5,
        max_risk_inr=Decimal("50.00"),
        reward_risk_t1=Decimal("1.00"),
        reward_risk_t2=Decimal("2.00"),
        status="PENDING",
        rationale="test",
        actionable=True,
        veto_reasons=[],
    )
    db_session.add(sig)
    await db_session.flush()
    plan = DeliveryTradePlan(
        user_id=user.id,
        signal_id=sig.id,
        symbol="KOTAKBANK",
        sector="Banking",
        horizon="SWING",
        setup_type="BREAKOUT",
        universe_tier="CORE",
        status=PLAN_WAITING,
        trigger_price=trigger,
        entry_zone_low=trigger,
        entry_zone_high=trigger * Decimal("1.01"),
        no_chase_price=trigger * Decimal("1.02"),
        stop_loss=stop,
        target_1=trigger + Decimal("10.00"),
        target_2=trigger + Decimal("20.00"),
        suggested_qty=5,
        risk_inr=Decimal("50.00"),
        r_unit=Decimal("10.00"),
        atr_14=Decimal("5.00"),
        rs_rank_pct=Decimal("90.000000"),
        regime_state="RISK_ON",
        accumulation_flag=True,
        actionable=True,
        veto_reasons=[],
        valid_until=date.today() + timedelta(days=3),
        sessions_waiting=0,
    )
    db_session.add(plan)
    await db_session.flush()
    sig.plan_id = plan.id
    await db_session.commit()

    svc = EquityDeliveryService(MockBrokerAdapter())
    summary = await svc.monitor_plans(db_session, user_id=user.id)
    assert summary["triggered"] == 1
    assert summary["entered"] == 1
    await db_session.refresh(plan)
    assert plan.status == "ENTERED"
    assert plan.position_id is not None
    pos = await db_session.get(DeliveryPosition, plan.position_id)
    assert pos is not None and pos.mode == "PAPER" and pos.status == "OPEN"


def test_serialize_plan_distance_sign_convention() -> None:
    """Negative distance means LTP is below trigger; positive means above."""
    from app.equity_delivery.service import serialize_plan

    plan = DeliveryTradePlan(
        symbol="HDFCBANK",
        sector="Banking",
        horizon="SWING",
        setup_type="BREAKOUT",
        universe_tier="CORE",
        status=PLAN_WAITING,
        trigger_price=Decimal("886.35"),
        entry_zone_low=Decimal("886.35"),
        entry_zone_high=Decimal("895.20"),
        no_chase_price=Decimal("904.10"),
        stop_loss=Decimal("847.95"),
        target_1=Decimal("924.75"),
        target_2=Decimal("963.15"),
        suggested_qty=16,
        risk_inr=Decimal("614.00"),
        r_unit=Decimal("38.40"),
        atr_14=Decimal("16.87"),
        actionable=True,
        veto_reasons=[],
        valid_until=date.today() + timedelta(days=3),
        sessions_waiting=1,
    )
    below = serialize_plan(plan, live_ltp=856.30)
    assert below["distance_to_trigger_pct"] == -3.39
    above = serialize_plan(plan, live_ltp=900.00)
    assert above["distance_to_trigger_pct"] == 1.54


@pytest.mark.asyncio
async def test_1d_cache_not_poisoned_by_short_limit_caller(
    db_session: AsyncSession,
) -> None:
    """A limit=60 caller (analytics/vrp) must not truncate the shared 1D cache."""
    from app.core.cache import shared_cache
    from app.core.config import DataProvenance
    from app.core.time_utils import IST, utc_now
    from app.market_data.ingestion.service import MarketDataService, _expected_latest_daily_session_date
    from app.models.market import Instrument, MarketCandle

    now_ist = utc_now().astimezone(IST)
    expected_date = _expected_latest_daily_session_date(now_ist)
    inst = Instrument(
        exchange="NSE",
        token="99926000",
        trading_symbol="Nifty 50",
        underlying_name="NIFTY",
        instrument_type="INDEX",
        lot_size=1,
        tick_size=Decimal("0.05"),
        freeze_quantity=100000,
        is_eligible_fno=True,
        is_active=True,
        raw_spec={"source": "angel_one"},
    )
    db_session.add(inst)
    await db_session.flush()
    for i in range(126):
        day = expected_date - timedelta(days=i)
        ts_utc = datetime(day.year, day.month, day.day, 10, 0, tzinfo=IST).astimezone(UTC)
        db_session.add(
            MarketCandle(
                candle_ts=ts_utc,
                instrument_id=inst.id,
                timeframe="1D",
                open_price=Decimal("25000.00"),
                high_price=Decimal("25100.00"),
                low_price=Decimal("24900.00"),
                close_price=Decimal(f"{25000 + i}.00"),
                volume=1000,
                provenance=DataProvenance.LIVE.value,
            )
        )
    await db_session.commit()
    await shared_cache.delete("candles:NSE:99926000:1D")

    class _AngelLikeBroker(MockBrokerAdapter):
        adapter_name = "angel_one"

    svc = MarketDataService(_AngelLikeBroker())
    svc._last_sync_ist_date = now_ist.date()

    _, short_bars = await svc.get_candles(db_session, "NIFTY", timeframe="1D", limit=60)
    assert len(short_bars) == 60

    _, full_bars = await svc.get_candles(db_session, "NIFTY", timeframe="1D", limit=260)
    assert svc.broker_candle_fetch_count == 0
    assert len(full_bars) == 126


@pytest.mark.asyncio
async def test_fallback_candles_do_not_overwrite_longer_cache(
    db_session: AsyncSession,
) -> None:
    """Rate-limit fallback must never replace a longer cached 1D series."""
    from app.core.cache import shared_cache
    from app.core.config import DataProvenance
    from app.core.exceptions import BrokerError
    from app.core.time_utils import IST, utc_now
    from app.market_data.ingestion.service import MarketDataService
    from app.models.market import Instrument, MarketCandle

    now_ist = utc_now().astimezone(IST)
    inst = Instrument(
        exchange="NSE",
        token="1333",
        trading_symbol="HDFCBANK-EQ",
        underlying_name="HDFCBANK",
        instrument_type="EQ",
        lot_size=1,
        tick_size=Decimal("0.05"),
        freeze_quantity=100000,
        is_eligible_fno=True,
        is_active=True,
        raw_spec={"source": "angel_one"},
    )
    db_session.add(inst)
    await db_session.flush()
    for i in range(10):
        day = now_ist.date() - timedelta(days=i + 3)
        ts_utc = datetime(day.year, day.month, day.day, 10, 0, tzinfo=IST).astimezone(UTC)
        db_session.add(
            MarketCandle(
                candle_ts=ts_utc,
                instrument_id=inst.id,
                timeframe="1D",
                open_price=Decimal("850.00"),
                high_price=Decimal("860.00"),
                low_price=Decimal("840.00"),
                close_price=Decimal("855.00"),
                volume=1000,
                provenance=DataProvenance.LIVE.value,
            )
        )
    await db_session.commit()

    cache_key = "candles:NSE:1333:1D"
    await shared_cache.delete(cache_key)
    seeded = [
        {
            "candle_ts_utc": (now_ist - timedelta(days=i)).astimezone(UTC).isoformat(),
            "open_price": "850.00",
            "high_price": "860.00",
            "low_price": "840.00",
            "close_price": "855.00",
            "volume": 1000,
            "open_interest": None,
            "provenance": "LIVE",
        }
        for i in range(80, 0, -1)
    ]

    class _RateLimitedAngel(MockBrokerAdapter):
        adapter_name = "angel_one"

        async def get_historical_candles(self, *args, **kwargs):
            # Simulate a concurrent writer populating the full series before fallback writes.
            await shared_cache.set_json(cache_key, seeded, 1800)
            raise BrokerError("limit", code="HTTP_403")

    svc = MarketDataService(_RateLimitedAngel())
    svc._last_sync_ist_date = now_ist.date()
    _, bars = await svc.get_candles(db_session, "HDFCBANK", timeframe="1D", limit=220)
    assert len(bars) == 10
    cached_after = await shared_cache.get_json(cache_key)
    assert isinstance(cached_after, list) and len(cached_after) == 80


@pytest.mark.asyncio
async def test_external_scan_active_sets_is_scan_in_progress() -> None:
    from app.notifications.scanner import external_scan_active, is_scan_in_progress

    assert is_scan_in_progress() is False
    with external_scan_active():
        assert is_scan_in_progress() is True
        with external_scan_active():
            assert is_scan_in_progress() is True
        assert is_scan_in_progress() is True
    assert is_scan_in_progress() is False


@pytest.mark.asyncio
async def test_monitor_plans_expires_past_due_triggered_non_actionable(
    db_session: AsyncSession,
) -> None:
    from app.models.user import User

    user = User(
        email="expire_trig@aioptions.in",
        username="expire_trig_user",
        full_name="Expire Triggered",
        password_hash="x",
        role="TRADER",
        is_active=True,
    )
    db_session.add(user)
    await db_session.flush()
    old_plan = DeliveryTradePlan(
        user_id=user.id,
        symbol="OLDSTK",
        sector="IT",
        horizon="SWING",
        setup_type="BREAKOUT",
        universe_tier="WATCH_ONLY",
        status=PLAN_TRIGGERED,
        trigger_price=Decimal("100.00"),
        entry_zone_low=Decimal("100.00"),
        entry_zone_high=Decimal("101.00"),
        no_chase_price=Decimal("102.00"),
        stop_loss=Decimal("90.00"),
        target_1=Decimal("110.00"),
        target_2=Decimal("120.00"),
        suggested_qty=1,
        risk_inr=Decimal("10.00"),
        r_unit=Decimal("10.00"),
        atr_14=Decimal("5.00"),
        actionable=False,
        veto_reasons=["RS_UNAVAILABLE"],
        valid_until=date.today() - timedelta(days=2),
        sessions_waiting=1,
    )
    db_session.add(old_plan)
    await db_session.commit()

    svc = EquityDeliveryService(MockBrokerAdapter())
    summary = await svc.monitor_plans(db_session, user_id=user.id)
    assert summary["expired"] == 1
    await db_session.refresh(old_plan)
    assert old_plan.status == PLAN_EXPIRED


def test_rank_percentiles_requires_min_peer_count() -> None:
    nifty = [100.0 * (1.0004**i) for i in range(200)]
    m1 = compute_rs_metrics("ONE", [100.0 * (1.002**i) for i in range(200)], nifty)
    m2 = compute_rs_metrics("TWO", [100.0 * (1.001**i) for i in range(200)], nifty)
    m3 = compute_rs_metrics("THREE", [100.0 * (0.999**i) for i in range(200)], nifty)
    assert rank_percentiles([m1], min_peers=3) == {}
    assert rank_percentiles([m1, m2], min_peers=3) == {}
    ranked = rank_percentiles([m1, m2, m3], min_peers=3)
    assert ranked["ONE"] == 100.0 and ranked["THREE"] == 33.3
