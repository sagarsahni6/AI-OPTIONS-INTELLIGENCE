"""Small-account scalp/0DTE shadow gate: ledger evidence must be able to unlock it.

Regression coverage for the dead-gate wiring bug: the gate's ``shadow_proven``
test read only TradeJournal expectancy, but blocked scalp candidates never
execute and therefore never produce journal rows. Settled shadow-ledger
counterfactuals are the evidence source that can actually accumulate.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.time_utils import utc_now
from app.models.shadow import ShadowCandidate
from app.risk.profit_gates import (
    SCALP_SHADOW_GATE_CODE,
    SCALP_SHADOW_REQUIRED_SAMPLES,
    compute_shadow_ledger_expectancy_stats,
    ledger_expectancy_from_rows,
)
from app.shadow.service import shadow_summary

SCALP = "VWAP_BREAKOUT_SCALP"


def _settled_row(
    *,
    strategy_code: str = SCALP,
    decision: str = "VETOED",
    veto_reasons: list[str] | None = None,
    net_pnl: str = "586.22",
    lots_settled: int = 1,
    days_ago: int = 1,
    capital_inr: str = "25000.00",
    quality_score: str = "80.00",
    strike: int = 25000,
) -> ShadowCandidate:
    # Single BUY leg: entry fill 100.00, exit 110.00, lot 65.
    # Gross/lot = 650.00; 1-lot charges = 63.78 (hand-computed in
    # test_track2b_audit_fixes); net/lot = 586.22.
    now = utc_now()
    ts = now - timedelta(days=days_ago)
    sym = f"NIFTY{strike}CE"
    gross_per_lot = Decimal("650.00")
    return ShadowCandidate(
        candidate_ref=f"test-{uuid.uuid4().hex[:12]}",
        source="PAPER",
        underlying_name="NIFTY",
        strategy_code=strategy_code,
        market_regime="BULLISH_TREND",
        direction="BULLISH",
        decision=decision,
        executed=False,
        veto_reasons=veto_reasons if veto_reasons is not None else [SCALP_SHADOW_GATE_CODE],
        entry_rule_failures=[],
        quality_score=Decimal(quality_score),
        reward_to_risk=Decimal("1.50"),
        max_loss_per_lot_inr=Decimal("500.00"),
        capital_inr=Decimal(capital_inr),
        suggested_lots=lots_settled,
        legs=[
            {
                "trading_symbol": sym,
                "option_type": "CE",
                "side": "BUY",
                "strike_price": str(strike),
                "expiry_date": "2026-12-31",
                "lot_size": 65,
                "lots": 1,
                "entry_price": "100.00",
            }
        ],
        entry_ts=ts,
        status="SETTLED",
        exit_reason="TARGET_HIT",
        exit_ts=ts + timedelta(minutes=20),
        gross_pnl_inr=gross_per_lot * lots_settled,
        charges_inr=Decimal("63.78") * lots_settled,
        net_pnl_inr=Decimal(net_pnl),
        settlement_marks={
            "lots_settled": lots_settled,
            sym: "110.00",
            "entry_fills": {sym: "100.00"},
        },
    )


async def _seed(db_session, rows: list[ShadowCandidate]) -> None:
    for row in rows:
        db_session.add(row)
    await db_session.commit()


# --- pure row math ------------------------------------------------------------


def test_ledger_expectancy_counts_gate_only_vetoes() -> None:
    # Distinct setups (strikes) across 2 days so C4 dedupe + the
    # 3-per-day evidence cap keep all five.
    rows = [_settled_row(strike=24000 + i * 50, days_ago=1 + (i // 3)) for i in range(5)]
    stats = ledger_expectancy_from_rows(rows, strategy_code=SCALP)
    assert stats.sample_count == 5
    assert stats.net_expectancy_per_lot_inr == Decimal("586.22")
    assert stats.shadow_proven is False  # below the 30-sample bar


def test_ledger_expectancy_excludes_other_vetoes_and_waits() -> None:
    rows = [
        _settled_row(veto_reasons=[SCALP_SHADOW_GATE_CODE, "COST_COVERAGE_TOO_LOW"]),
        _settled_row(veto_reasons=["EXPECTANCY_HURDLE_NOT_MET"]),
        _settled_row(decision="WAIT", veto_reasons=[]),
        _settled_row(decision="CAPITAL_INFEASIBLE", veto_reasons=[]),
    ]
    stats = ledger_expectancy_from_rows(rows, strategy_code=SCALP)
    assert stats.sample_count == 0
    assert stats.net_expectancy_per_lot_inr is None


def test_ledger_expectancy_normalizes_per_lot() -> None:
    # H5: a 2-lot settlement is repriced at 1 lot (charges recomputed), so
    # both rows contribute the same 1-lot net of 586.22.
    rows = [
        _settled_row(net_pnl="1172.44", lots_settled=2, strike=25000),
        _settled_row(strike=25050),
    ]
    stats = ledger_expectancy_from_rows(rows, strategy_code=SCALP)
    assert stats.sample_count == 2
    assert stats.net_expectancy_per_lot_inr == Decimal("586.22")


def test_ledger_expectancy_proven_at_30_positive() -> None:
    # C4/M8/H-17: 30 distinct setups, 3 per IST day over 10 days
    # (per-day evidence cap is 3).
    rows = [
        _settled_row(strike=24000 + i * 50, days_ago=1 + (i // 3))
        for i in range(SCALP_SHADOW_REQUIRED_SAMPLES)
    ]
    stats = ledger_expectancy_from_rows(rows, strategy_code=SCALP)
    assert stats.sample_count == SCALP_SHADOW_REQUIRED_SAMPLES
    assert stats.distinct_days == 10
    assert stats.shadow_proven is True


def test_ledger_expectancy_not_proven_when_negative() -> None:
    rows = [
        _settled_row(net_pnl="-80.00", strike=24000 + i * 50, days_ago=1 + (i // 3))
        for i in range(SCALP_SHADOW_REQUIRED_SAMPLES)
    ]
    # Negative rows: exit below entry so repriced net is negative.
    for row in rows:
        sym = row.legs[0]["trading_symbol"]
        row.gross_pnl_inr = Decimal("-16.22")
        row.settlement_marks = {"lots_settled": 1, sym: "99.75", "entry_fills": {sym: "100.00"}}
    stats = ledger_expectancy_from_rows(rows, strategy_code=SCALP)
    assert stats.net_expectancy_per_lot_inr is not None and stats.net_expectancy_per_lot_inr < 0
    assert stats.shadow_proven is False


# --- DB-backed stats ------------------------------------------------------------


@pytest.mark.asyncio
async def test_compute_shadow_ledger_stats_from_db(db_session) -> None:
    await _seed(db_session, [_settled_row(days_ago=i + 1) for i in range(30)])
    stats = await compute_shadow_ledger_expectancy_stats(db_session, strategy_code=SCALP)
    assert stats.sample_count == 30
    assert stats.shadow_proven is True


@pytest.mark.asyncio
async def test_compute_shadow_ledger_stats_ignores_other_strategies(db_session) -> None:
    await _seed(db_session, [_settled_row(strategy_code="IRON_CONDOR", days_ago=i + 1) for i in range(30)])
    stats = await compute_shadow_ledger_expectancy_stats(db_session, strategy_code=SCALP)
    assert stats.sample_count == 0
    assert stats.shadow_proven is False


@pytest.mark.asyncio
async def test_compute_shadow_ledger_stats_respects_lookback(db_session) -> None:
    await _seed(db_session, [_settled_row(days_ago=120 + i) for i in range(30)])
    stats = await compute_shadow_ledger_expectancy_stats(db_session, strategy_code=SCALP)
    assert stats.sample_count == 0


# --- summary surface ------------------------------------------------------------


@pytest.mark.asyncio
async def test_shadow_summary_reports_scalp_gate_progress(db_session) -> None:
    await _seed(db_session, [_settled_row(strike=24000 + i * 50, days_ago=1 + (i // 3)) for i in range(12)])
    summary = await shadow_summary(db_session)
    gate = {row["strategy_code"]: row for row in summary["scalp_gate"]}
    assert SCALP in gate
    assert gate[SCALP]["settled_samples"] == 12
    assert gate[SCALP]["required_samples"] == SCALP_SHADOW_REQUIRED_SAMPLES
    assert gate[SCALP]["proven"] is False
    assert "EXPIRY_ZERO_DTE_DECAY" in gate
