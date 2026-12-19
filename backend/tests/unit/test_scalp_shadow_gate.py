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
    net_pnl: str = "120.00",
    lots_settled: int = 1,
    days_ago: int = 1,
) -> ShadowCandidate:
    now = utc_now()
    ts = now - timedelta(days=days_ago)
    return ShadowCandidate(
        candidate_ref=f"test-{uuid.uuid4().hex[:12]}",
        source="PAPER",
        underlying_name="NIFTY",
        strategy_code=strategy_code,
        market_regime="TRENDING_UP",
        direction="BULLISH",
        decision=decision,
        executed=False,
        veto_reasons=veto_reasons if veto_reasons is not None else [SCALP_SHADOW_GATE_CODE],
        entry_rule_failures=[],
        suggested_lots=lots_settled,
        legs=[],
        entry_ts=ts,
        status="SETTLED",
        exit_reason="TARGET",
        exit_ts=ts + timedelta(minutes=20),
        net_pnl_inr=Decimal(net_pnl),
        settlement_marks={"lots_settled": lots_settled},
    )


async def _seed(db_session, rows: list[ShadowCandidate]) -> None:
    for row in rows:
        db_session.add(row)
    await db_session.commit()


# --- pure row math ------------------------------------------------------------


def test_ledger_expectancy_counts_gate_only_vetoes() -> None:
    rows = [_settled_row() for _ in range(5)]
    stats = ledger_expectancy_from_rows(rows, strategy_code=SCALP)
    assert stats.sample_count == 5
    assert stats.net_expectancy_per_lot_inr == Decimal("120.00")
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
    rows = [_settled_row(net_pnl="240.00", lots_settled=2), _settled_row(net_pnl="-60.00")]
    stats = ledger_expectancy_from_rows(rows, strategy_code=SCALP)
    assert stats.sample_count == 2
    assert stats.net_expectancy_per_lot_inr == Decimal("30.00")


def test_ledger_expectancy_proven_at_30_positive() -> None:
    rows = [_settled_row() for _ in range(SCALP_SHADOW_REQUIRED_SAMPLES)]
    stats = ledger_expectancy_from_rows(rows, strategy_code=SCALP)
    assert stats.sample_count == SCALP_SHADOW_REQUIRED_SAMPLES
    assert stats.shadow_proven is True


def test_ledger_expectancy_not_proven_when_negative() -> None:
    rows = [_settled_row(net_pnl="-80.00") for _ in range(SCALP_SHADOW_REQUIRED_SAMPLES)]
    stats = ledger_expectancy_from_rows(rows, strategy_code=SCALP)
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
    await _seed(db_session, [_settled_row(strategy_code="IRON_CONDOR") for _ in range(30)])
    stats = await compute_shadow_ledger_expectancy_stats(db_session, strategy_code=SCALP)
    assert stats.sample_count == 0
    assert stats.shadow_proven is False


@pytest.mark.asyncio
async def test_compute_shadow_ledger_stats_respects_lookback(db_session) -> None:
    await _seed(db_session, [_settled_row(days_ago=120) for _ in range(30)])
    stats = await compute_shadow_ledger_expectancy_stats(db_session, strategy_code=SCALP)
    assert stats.sample_count == 0


# --- summary surface ------------------------------------------------------------


@pytest.mark.asyncio
async def test_shadow_summary_reports_scalp_gate_progress(db_session) -> None:
    await _seed(db_session, [_settled_row() for _ in range(12)])
    summary = await shadow_summary(db_session)
    gate = {row["strategy_code"]: row for row in summary["scalp_gate"]}
    assert SCALP in gate
    assert gate[SCALP]["settled_samples"] == 12
    assert gate[SCALP]["required_samples"] == SCALP_SHADOW_REQUIRED_SAMPLES
    assert gate[SCALP]["proven"] is False
    assert "EXPIRY_ZERO_DTE_DECAY" in gate
