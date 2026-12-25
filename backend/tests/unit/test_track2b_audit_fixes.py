"""Track 2B audit regression tests (shadow ledger / settlement / calibration / ML).

Each test pins one audit finding (C1-C4, H1-H8, M5-M8, L1-L2) with
hand-computed expectations where the fix is numeric.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from app.core.time_utils import utc_now
from app.ml.features import (
    build_indicator_context_from_ohlcv,
    build_options_feature_vector,
)
from app.ml.trainer import _remaining_session_em_pts, evaluate_shadow_model_performance
from app.models.ml import MLShadowPrediction
from app.models.shadow import ShadowCandidate
from app.risk.profit_gates import (
    SCALP_SHADOW_GATE_CODE,
    _reprice_net_per_lot_at_one_lot,
    evaluate_calibrated_expectancy_gate,
    evaluate_expectancy_hurdle_r,
    ledger_expectancy_from_rows,
)
from app.shadow.calibration import (
    FEATURE_NAMES,
    calibrated_probability,
    fit_calibrator,
    predict_with_state,
    set_active_calibrator,
)
from app.shadow.meta_labeling import (
    build_meta_label_dataset,
    fold_medians,
    purged_day_grouped_splits,
    vectorize_fold,
)
from app.shadow.service import (
    _group_stats,
    compute_validation_block,
    extract_features,
    record_candidate_dict,
    settle_due_candidates,
    shadow_summary,
)
from app.shadow.settlement import EXPIRED_NO_DATA_REASON, settle_candidate, tick_round

IST_0930 = datetime(2026, 12, 21, 4, 0, tzinfo=UTC)  # 09:30 IST


def _leg(
    *,
    symbol: str = "NIFTY29DEC2625000CE",
    option_type: str = "CE",
    side: str = "BUY",
    strike: str = "25000",
    expiry: str = "2026-12-31",
    entry_price: str = "100.00",
    lot_size: int = 65,
) -> dict:
    return {
        "trading_symbol": symbol,
        "option_type": option_type,
        "side": side,
        "strike_price": strike,
        "expiry_date": expiry,
        "lot_size": lot_size,
        "lots": 1,
        "entry_price": entry_price,
    }


def _snap(ts: datetime, spot: str | None, marks: dict | None = None) -> dict:
    return {
        "ts": ts,
        "spot": Decimal(spot) if spot is not None else None,
        "marks": marks or {},
    }


# ---------------------------------------------------------------------------
# C1: calibrated gate feature contract
# ---------------------------------------------------------------------------


def _engine_like_record(*, quality: str, pop: str, ev: str, rank: str) -> dict:
    return {
        "candidate_id": "cand-x",
        "strategy_code": "BULL_PUT_SPREAD",
        "underlying_name": "NIFTY",
        "direction": "BULLISH",
        "quality_score": quality,
        "rank_score": rank,
        "status": "CANDIDATE",
        "capital_feasible": True,
        "suggested_lots": 1,
        "max_loss_per_lot_inr": "5200.00",
        "expected_value_inr": ev,
        "prob_of_profit_pct": pop,
        "reward_to_risk": "0.25",
        "legs": [_leg(side="SELL", entry_price="20.00"), _leg(side="BUY", entry_price="8.00")],
        "score_breakdown": {
            "regime_compatibility_pts": 25.0,
            "liquidity_spread_pts": 16.0,
            "reward_to_risk_pts": 12.0,
            "volatility_fit_pts": 15.0,
            "historical_expectancy_pts": 12.0,
            "quant_edge_pts": 4.0,
        },
    }


def test_c1_gate_features_cover_all_calibration_feature_names() -> None:
    features = extract_features(_engine_like_record(quality="80", pop="72", ev="500", rank="80"))
    for name in FEATURE_NAMES:
        assert features.get(name) is not None, f"missing calibration feature {name}"


def test_c1_opposite_candidates_yield_different_probabilities() -> None:
    import random

    rng = random.Random(3)  # noqa: S311 - deterministic test data
    rows = []
    for i in range(600):
        score = rng.uniform(40, 95)
        p_win = 0.15 + (score - 40) / 55 * 0.70
        label = 1 if rng.random() < p_win else 0
        rows.append(
            {
                "features": {
                    "weighted_score": score,
                    "agreement": rng.uniform(0, 1),
                    "quality_score": score,
                    "pop_pct": rng.uniform(35, 85),
                    "ev_ratio": rng.uniform(-0.1, 0.5),
                    "cost_ratio": rng.uniform(0.02, 0.3),
                },
                "label": label,
                "day": f"2026-11-{(i % 25) + 1:02d}",
                "setup_signature": f"sig-{i}",
            }
        )
    state = fit_calibrator(rows)
    assert state is not None and state["active"] is True, state["gate_notes"]
    set_active_calibrator(state)
    try:
        strong = calibrated_probability(
            extract_features(_engine_like_record(quality="92", pop="80", ev="900", rank="92"))
        )
        weak = calibrated_probability(
            extract_features(_engine_like_record(quality="42", pop="38", ev="-300", rank="42"))
        )
        assert strong is not None and weak is not None
        assert strong > weak + 0.2  # not a constant (the C1 bug returned identical p)
    finally:
        set_active_calibrator(None)


def test_l2_weighted_score_uses_rank_score() -> None:
    features = extract_features(_engine_like_record(quality="80", pop="70", ev="100", rank="75"))
    assert features["weighted_score"] == 75.0
    assert features["quality_score"] == 80.0


# ---------------------------------------------------------------------------
# C2: futures/equity never settle or record as options
# ---------------------------------------------------------------------------


def test_c2_long_future_never_settles_as_put() -> None:
    fut_leg = _leg(option_type="FUT", strike="25000", entry_price="25000")
    entry = IST_0930
    path = [
        _snap(entry + timedelta(days=3), "25100"),  # +100 pts, past expiry
    ]
    result = settle_candidate(
        legs=[fut_leg],
        entry_ts=entry,
        price_path=path,
        strategy_code="FUTURES_MOMENTUM",
        max_loss_per_lot_inr=Decimal("6500"),
    )
    assert result is None  # rejected, not -16L R


@pytest.mark.asyncio
async def test_c2_non_options_candidate_not_recorded(db_session) -> None:
    record = _engine_like_record(quality="70", pop="60", ev="100", rank="70")
    record["asset_class"] = "FUTURES"
    record["legs"] = [_leg(option_type="FUT", strike="25000", entry_price="25000")]
    row = await record_candidate_dict(db_session, record, source="PAPER", entry_ts=IST_0930)
    assert row is None


# ---------------------------------------------------------------------------
# C3: ML feature bar completeness
# ---------------------------------------------------------------------------


def _bars(n: int, *, last_close: float, start_epoch: float = 1767225600.0) -> pd.DataFrame:
    rows = []
    for i in range(n):
        close = 25000.0 + i  # gentle uptrend
        if i == n - 1:
            close = last_close
        rows.append(
            {
                "ts": start_epoch + i * 300,
                "open": close - 1,
                "high": close + 2,
                "low": close - 2,
                "close": close,
                "volume": 1000,
            }
        )
    return pd.DataFrame(rows)


def test_c3_in_progress_bar_is_excluded() -> None:
    df = _bars(40, last_close=26000.0)  # final bar spikes +1000
    last_start = float(df["ts"].iloc[-1])
    ctx_during = build_indicator_context_from_ohlcv(df, as_of_epoch=last_start + 60)
    ctx_after = build_indicator_context_from_ohlcv(df, as_of_epoch=last_start + 300)
    # During the bar, features must not see the spike: RSI from the gentle
    # uptrend is high but bounded; after completion the spike is included
    # and MACD jumps materially.
    assert ctx_during["macd_histogram"] is not None and ctx_after["macd_histogram"] is not None
    assert ctx_after["macd_histogram"] > ctx_during["macd_histogram"] + 5
    # VWAP during the bar reflects only completed bars (near 25020, not 26000).
    assert ctx_during["vwap"] is not None and ctx_during["vwap"] < 25100


# ---------------------------------------------------------------------------
# C4: setup-level dedupe
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c4_same_setup_recorded_30x_counts_once(db_session) -> None:
    record = _engine_like_record(quality="70", pop="60", ev="100", rank="70")
    first = None
    for i in range(30):
        rec = dict(record)
        rec["candidate_id"] = f"scan-{i}"  # fresh uuid per scan, like production
        row = await record_candidate_dict(
            db_session, rec, source="PAPER", entry_ts=IST_0930 + timedelta(minutes=3 * i)
        )
        assert row is not None
        if first is None:
            first = row
        else:
            assert row.id == first.id
    await db_session.commit()
    from sqlalchemy import select

    rows = (await db_session.scalars(select(ShadowCandidate))).all()
    assert len(rows) == 1


def _settled_scalp_row(
    *,
    net: str = "586.22",
    gross: str = "650.00",
    lots_settled: int = 1,
    entry_ts: datetime | None = None,
    strike: str = "25000",
    symbol: str | None = None,
    exit_px: str = "110.00",
    entry_px: str = "100.00",
    entry_fills: dict | None = None,
) -> ShadowCandidate:
    sym = symbol or f"NIFTY{strike}CE"
    ts = entry_ts or utc_now()
    return ShadowCandidate(
        candidate_ref=f"ref-{uuid.uuid4().hex[:10]}",
        source="PAPER",
        underlying_name="NIFTY",
        strategy_code="VWAP_BREAKOUT_SCALP",
        market_regime="BULLISH_TREND",
        direction="BULLISH",
        decision="VETOED",
        executed=False,
        veto_reasons=[SCALP_SHADOW_GATE_CODE],
        entry_rule_failures=[],
        # H-17 eligibility: small-account capital context + quality gates.
        capital_inr=Decimal("25000.00"),
        quality_score=Decimal("80.00"),
        reward_to_risk=Decimal("1.50"),
        max_loss_per_lot_inr=Decimal("500.00"),
        suggested_lots=lots_settled,
        legs=[_leg(symbol=sym, strike=strike, entry_price=entry_px)],
        entry_ts=ts,
        status="SETTLED",
        exit_reason="TARGET_HIT",
        exit_ts=ts + timedelta(minutes=20),
        gross_pnl_inr=Decimal(gross),
        charges_inr=Decimal("63.78"),
        net_pnl_inr=Decimal(net),
        settlement_marks={
            "lots_settled": lots_settled,
            sym: exit_px,
            "entry_fills": entry_fills if entry_fills is not None else {sym: entry_px},
        },
        features={},
    )


def test_c4_scalp_proof_same_setup_30x_one_day_not_proven() -> None:
    base = utc_now()
    rows = [_settled_scalp_row(entry_ts=base) for _ in range(30)]  # identical setup+day
    stats = ledger_expectancy_from_rows(rows, strategy_code="VWAP_BREAKOUT_SCALP")
    assert stats.sample_count == 1  # duplicates count once
    assert stats.shadow_proven is False


def test_c4_m8_scalp_proof_needs_distinct_days_and_ci() -> None:
    base = utc_now() - timedelta(days=10)
    # 30 distinct setups on ONE day: still not proven (needs >=5 days;
    # the H-17 per-day cap also counts only 3).
    one_day = [
        _settled_scalp_row(entry_ts=base, strike=str(24000 + i * 50)) for i in range(30)
    ]
    stats = ledger_expectancy_from_rows(one_day, strategy_code="VWAP_BREAKOUT_SCALP")
    assert stats.sample_count == 3
    assert stats.distinct_days == 1
    assert stats.shadow_proven is False

    # 30 distinct setups, 3/day over 10 days, all +586.22: proven
    # (CI lower = mean; expectancy clears the 15%-of-max-loss hurdle).
    spread = [
        _settled_scalp_row(entry_ts=base + timedelta(days=i // 3), strike=str(24000 + i * 50))
        for i in range(30)
    ]
    stats = ledger_expectancy_from_rows(spread, strategy_code="VWAP_BREAKOUT_SCALP")
    assert stats.distinct_days == 10
    assert stats.shadow_proven is True

    # 29 small losses + 1 large win over 10 days: mean > 0 but CI lower < 0.
    skewed = [
        _settled_scalp_row(
            entry_ts=base + timedelta(days=i // 3),
            strike=str(24000 + i * 50),
            net="-100.00",
            gross="-36.22",
            exit_px="99.44",
        )
        for i in range(29)
    ]
    skewed.append(
        _settled_scalp_row(
            entry_ts=base + timedelta(days=9),
            strike="26000",
            net="5000.00",
            gross="5063.78",
            exit_px="177.90",
        )
    )
    stats = ledger_expectancy_from_rows(skewed, strategy_code="VWAP_BREAKOUT_SCALP")
    assert stats.net_expectancy_per_lot_inr is not None and stats.net_expectancy_per_lot_inr > 0
    assert stats.shadow_proven is False  # CI lower bound <= 0


# ---------------------------------------------------------------------------
# H1: expiry settlement spot discipline
# ---------------------------------------------------------------------------


def _condor_legs() -> list[dict]:
    return [
        _leg(symbol="NIFTY31DEC2624900PE", option_type="PE", side="SELL", strike="24900", entry_price="20.00"),
        _leg(symbol="NIFTY31DEC2624800PE", option_type="PE", side="BUY", strike="24800", entry_price="8.00"),
        _leg(symbol="NIFTY31DEC2625100CE", option_type="CE", side="SELL", strike="25100", entry_price="20.00"),
        _leg(symbol="NIFTY31DEC2625200CE", option_type="CE", side="BUY", strike="25200", entry_price="8.00"),
    ]


def test_h1_expiry_settles_at_expiry_day_spot_not_next_day() -> None:
    entry = datetime(2026, 12, 30, 4, 0, tzinfo=UTC)  # 09:30 IST Dec 30
    expiry_day_1520 = datetime(2026, 12, 31, 9, 50, tzinfo=UTC)  # 15:20 IST Dec 31
    next_day = datetime(2027, 1, 1, 4, 0, tzinfo=UTC)
    path = [
        _snap(expiry_day_1520, "25000"),  # all legs worthless at 25000
        _snap(next_day, "24480"),  # next-day crash must NOT be borrowed
    ]
    result = settle_candidate(
        legs=_condor_legs(),
        entry_ts=entry,
        price_path=path,
        strategy_code="IRON_CONDOR",
        holding_mode="SWING",
        max_loss_per_lot_inr=Decimal("5000"),
    )
    assert result is not None
    assert result.exit_reason == "EXPIRY_SETTLEMENT"
    assert result.exit_ts == expiry_day_1520
    # Credit 24 pts x 65 = 1560 gross before entry charges; at 24480 the
    # short 24900 PE would be 420 ITM -> gross deeply negative. Positive
    # gross proves the expiry-day spot was used.
    assert result.gross_pnl_inr > Decimal("1000")


def test_h1_no_expiry_day_spot_after_1515_is_expired_no_data() -> None:
    entry = datetime(2026, 12, 30, 4, 0, tzinfo=UTC)
    expiry_day_1400 = datetime(2026, 12, 31, 8, 30, tzinfo=UTC)  # 14:00 IST
    next_day = datetime(2027, 1, 1, 4, 0, tzinfo=UTC)
    path = [_snap(expiry_day_1400, "25000"), _snap(next_day, "24480")]
    result = settle_candidate(
        legs=_condor_legs(),
        entry_ts=entry,
        price_path=path,
        strategy_code="IRON_CONDOR",
        holding_mode="SWING",
        max_loss_per_lot_inr=Decimal("5000"),
    )
    assert result is not None
    assert result.exit_reason == EXPIRED_NO_DATA_REASON
    assert result.r_multiple is None


# ---------------------------------------------------------------------------
# H2: train/serve skew neutralization + remaining-session EM
# ---------------------------------------------------------------------------


def test_h2_neutralized_features_identical_both_sides() -> None:
    base_ctx = {
        "spot_price": 25000,
        "direction": "BULLISH",
        "strategy_category": "BUYING",
        "mtf_alignment_score": 40,
        "adx_14": 26,
        "rsi_14": 58,
    }
    vec_a, map_a = build_options_feature_vector(
        {**base_ctx, "order_flow_ratio": 0.9, "vix_level": 22.0, "vix_change_pct": 5.0, "breadth_score": 80}
    )
    vec_b, map_b = build_options_feature_vector(
        {**base_ctx, "order_flow_ratio": -0.9, "vix_level": 11.0, "vix_change_pct": -3.0, "breadth_score": -80}
    )
    assert np.allclose(vec_a, vec_b)
    assert map_a["order_flow_imbalance"] == 0.0
    assert map_a["vix_level"] == 14.0 and map_b["vix_level"] == 14.0
    assert map_a["breadth_score"] == 0.0


def test_h2_remaining_session_em_matches_serving_formula() -> None:
    # 12:27:30 IST -> 182.5 mins remain of 390 -> frac 0.4679, sqrt 0.684.
    # one_day_em = 25000 * 0.12 / sqrt(252) = 188.98; remaining = 129.3.
    as_of = datetime(2026, 12, 21, 6, 57, 30, tzinfo=UTC)  # Mon 12:27:30 IST
    em = _remaining_session_em_pts(spot=25000.0, atm_iv_pct=12.0, full_em_pts=None, as_of_utc=as_of)
    assert em is not None
    assert abs(em - 129.27) < 0.5
    # Full EM cap binds when smaller than one-day EM.
    em_capped = _remaining_session_em_pts(spot=25000.0, atm_iv_pct=12.0, full_em_pts=100.0, as_of_utc=as_of)
    assert em_capped is not None and abs(em_capped - 68.41) < 0.5


def test_h2_session_vwap_resets_per_ist_day() -> None:
    # Day 1 bars at 24000, day 2 bars at 25000: session VWAP must reflect
    # day 2 only (rolling-20 VWAP would blend both days).
    start = datetime(2026, 12, 21, 3, 45, tzinfo=UTC)  # 09:15 IST
    rows = []
    for i in range(25):
        rows.append(
            {
                "ts": (start + timedelta(minutes=5 * i)).timestamp(),
                "open": 24000.0, "high": 24010.0, "low": 23990.0, "close": 24000.0, "volume": 1000,
            }
        )
    day2 = start + timedelta(days=1)
    for i in range(25):
        rows.append(
            {
                "ts": (day2 + timedelta(minutes=5 * i)).timestamp(),
                "open": 25000.0, "high": 25010.0, "low": 24990.0, "close": 25000.0, "volume": 1000,
            }
        )
    df = pd.DataFrame(rows)
    as_of = (day2 + timedelta(minutes=125)).timestamp()
    ctx = build_indicator_context_from_ohlcv(df, as_of_epoch=as_of)
    assert ctx["vwap"] is not None
    assert abs(ctx["vwap"] - 25000.0) < 1.0


# ---------------------------------------------------------------------------
# H3: ML shadow evaluation honesty
# ---------------------------------------------------------------------------


def _prediction(*, version: str, ts: datetime, prob: str, basis: str | None = None) -> MLShadowPrediction:
    return MLShadowPrediction(
        id=uuid.uuid4(),
        artifact_name="options_meta_lgbm",
        model_version=version,
        underlying_name="NIFTY",
        strategy_code="BULL_PUT_SPREAD",
        direction="BULLISH",
        feature_ts=ts,
        predicted_prob_pct=Decimal(prob),
        raw_prob=Decimal("0.60"),
        shadow_only=True,
        model_active=False,
        features_payload={"evaluation_basis": basis} if basis else {},
    )


@pytest.mark.asyncio
async def test_h3_shadow_eval_filters_version_and_requires_candidate_evidence(db_session) -> None:
    base = utc_now() - timedelta(days=40)
    # 40 candidate-settled predictions for v2 across 30 IST days.
    for i in range(40):
        ts = base + timedelta(days=i % 30, hours=1)
        db_session.add(_prediction(version="v2", ts=ts, prob="70.00"))
        cand = ShadowCandidate(
            candidate_ref=f"cand-{i}",
            source="PAPER",
            underlying_name="NIFTY",
            strategy_code="BULL_PUT_SPREAD",
            market_regime="TRENDING_UP",
            direction="BULLISH",
            decision="TAKEN",
            executed=False,
            veto_reasons=[],
            entry_rule_failures=[],
            suggested_lots=1,
            legs=[_leg()],
            entry_ts=ts,
            status="SETTLED",
            exit_reason="TARGET_HIT",
            exit_ts=ts + timedelta(minutes=30),
            net_pnl_inr=Decimal("300.00") if i % 2 == 0 else Decimal("-100.00"),
            settlement_marks={"lots_settled": 1},
            features={},
        )
        db_session.add(cand)
    # 10 predictions from predecessor v1 must be excluded.
    for i in range(10):
        db_session.add(_prediction(version="v1", ts=base + timedelta(days=i), prob="70.00"))
    await db_session.commit()

    result = await evaluate_shadow_model_performance(
        db_session, artifact_name="options_meta_lgbm", model_version="v2", decision_threshold=0.60
    )
    assert result["excluded_other_version_predictions"] == 10
    assert result["candidate_settled_predictions"] == 40
    assert result["evaluation_basis"] == "CANDIDATE_STRUCTURES"
    assert result["decision_threshold_pct"] == 60.0
    assert result["threshold_source"] == "artifact_decision_threshold"
    # Baseline: (20*300 + 20*(-100))/40 = 100. All probs 70 >= 60 -> filtered = baseline -> delta 0.
    assert result["baseline_expectancy_inr"] == 100.0
    assert result["expectancy_delta_inr"] == 0.0
    assert result["shadow_days"] == 30


@pytest.mark.asyncio
async def test_h3_proxy_only_evidence_cannot_promote(db_session) -> None:
    base = utc_now() - timedelta(days=10)
    for i in range(5):
        p = _prediction(version="v9", ts=base + timedelta(days=i), prob="80.00", basis="PROXY_LONG_ATM")
        p.outcome_evaluated = True
        p.realized_pnl_inr = Decimal("500.00")
        p.realized_label = 1
        db_session.add(p)
    await db_session.commit()
    result = await evaluate_shadow_model_performance(
        db_session, artifact_name="options_meta_lgbm", model_version="v9", decision_threshold=0.60
    )
    assert result["evaluation_basis"] == "PROXY_LONG_ATM"
    assert result["expectancy_delta_inr"] is None
    assert result["promotion_eligible"] is False


# ---------------------------------------------------------------------------
# H4: validation block
# ---------------------------------------------------------------------------


def _validation_row(*, executed: bool, day_offset: int, ref: str, shadow_net: str) -> ShadowCandidate:
    ts = datetime(2026, 11, 2, 4, 0, tzinfo=UTC) + timedelta(days=day_offset)
    return ShadowCandidate(
        candidate_ref=ref,
        source="PAPER",
        underlying_name="NIFTY",
        strategy_code="IRON_CONDOR",
        market_regime="SIDEWAYS_RANGE",
        direction="NEUTRAL",
        decision="TAKEN" if executed else "VETOED",
        executed=executed,
        veto_reasons=[],
        entry_rule_failures=[],
        suggested_lots=1,
        max_loss_per_lot_inr=Decimal("5000"),
        capital_inr=Decimal("100000"),
        legs=[_leg()],
        entry_ts=ts,
        status="SETTLED",
        exit_reason="TARGET_HIT",
        exit_ts=ts + timedelta(hours=2),
        net_pnl_inr=Decimal(shadow_net),
        r_multiple=Decimal("0.5"),
        settlement_marks={"lots_settled": 1},
        features={},
    )


def test_h4_validation_counts_paper_days_and_journal_pnl() -> None:
    rows = []
    # 28 vetoed-only days + 2 paper days.
    for d in range(28):
        rows.append(_validation_row(executed=False, day_offset=d, ref=f"v{d}", shadow_net="1000"))
    paper = [
        _validation_row(executed=True, day_offset=28, ref="p1", shadow_net="1000"),
        _validation_row(executed=True, day_offset=29, ref="p2", shadow_net="1000"),
    ]
    rows.extend(paper)
    journal = {
        "p1": (Decimal("-500.00"), paper[0].exit_ts),
        "p2": (Decimal("-500.00"), paper[1].exit_ts),
    }
    block = compute_validation_block(rows, journal_pnl_by_candidate_ref=journal)
    assert block["shadow_days"] == 2  # vetoed-only days never count
    assert block["settled_trades"] == 2
    assert block["journal_linked_trades"] == 2
    # Journal PnL (-500) wins over shadow settlement (+1000).
    assert block["net_expectancy_inr"] == -500.0
    assert block["net_expectancy_r"] == -0.1  # -500 / (5000 x 1 lot)
    assert block["gates"]["expectancy_positive"] is False
    assert block["drawdown_basis"] == "closed_trade_realized_only_concurrent_mtm_excluded"
    # DD: equity 100000 -> 99000 peak-to-trough 1.0%.
    assert block["max_drawdown_pct"] == 1.0
    assert block["base_capital_source"] == "latest_paper_trade_capital"

    # Current capital overrides the recorded base.
    block2 = compute_validation_block(
        rows, journal_pnl_by_candidate_ref=journal, current_capital_inr=Decimal("50000")
    )
    assert block2["base_capital_inr"] == 50000.0
    assert block2["max_drawdown_pct"] == 2.0


def test_h4_unlinked_paper_trades_excluded_from_pnl() -> None:
    rows = [_validation_row(executed=True, day_offset=0, ref="p1", shadow_net="1000")]
    block = compute_validation_block(rows, journal_pnl_by_candidate_ref={})
    assert block["journal_linked_trades"] == 0
    assert block["journal_unlinked_trades"] == 1
    assert block["net_expectancy_inr"] is None  # shadow PnL never substituted
    assert block["all_gates_met"] is False


# ---------------------------------------------------------------------------
# H5: R units + 1-lot charge repricing (hand-computed)
# ---------------------------------------------------------------------------


def test_h5_one_lot_repricing_hand_computed() -> None:
    # Single BUY leg, entry fill 100.00, exit 110.00, lot 65.
    # Charges at 1 lot (hand-computed):
    #  entry BUY: brokerage 20 + exch 2.28 + sebi 0.01 + stamp 0.20 + GST 4.01 = 26.50
    #  exit SELL @110: turnover 7150; brokerage 20 + STT 10.72 + exch 2.50
    #    + sebi 0.01 + GST 4.05 = 37.28
    #  total 63.78. Gross/lot = 10 x 65 = 650. Net 1-lot = 586.22.
    # At 5 lots charges total 130.08 -> naive per-lot net = 623.98 (overstated).
    row = _settled_scalp_row(
        net="3119.92", gross="3250.00", lots_settled=5, exit_px="110.00", entry_px="100.00"
    )
    repriced = _reprice_net_per_lot_at_one_lot(row)
    assert repriced == Decimal("586.22")
    stats = ledger_expectancy_from_rows([row], strategy_code="VWAP_BREAKOUT_SCALP")
    assert stats.net_expectancy_per_lot_inr == Decimal("586.22")


def test_h5_expectancy_hurdle_r_units() -> None:
    passed, _ = evaluate_expectancy_hurdle_r(expectancy_r=Decimal("0.20"))
    assert passed is True  # 0.20R >= 0.15 hurdle
    passed, _ = evaluate_expectancy_hurdle_r(expectancy_r=Decimal("0.10"))
    assert passed is False
    passed, _ = evaluate_expectancy_hurdle_r(expectancy_r=None)
    assert passed is False


# ---------------------------------------------------------------------------
# H6: meta-label interval purge + fold medians
# ---------------------------------------------------------------------------


def test_h6_purge_by_label_interval() -> None:
    # 20 entry days; one SWING row entered day 3 exits day 12 (inside later
    # test blocks). It must never appear in a train set whose test block
    # intersects [day3, day12] expanded by the embargo.
    base = datetime(2026, 11, 2).date()
    rows = []
    for d in range(20):
        day = (base + timedelta(days=d)).isoformat()
        rows.append(
            {
                "features": {"weighted_score": 60.0},
                "label": 1,
                "r_multiple": 0.5,
                "day": day,
                "exit_day": day,
                "decision": "TAKEN",
                "strategy_code": "SWING_THETA_CONDOR",
            }
        )
    swing_idx = 3
    rows[swing_idx]["exit_day"] = (base + timedelta(days=12)).isoformat()
    ds = build_meta_label_dataset(rows)
    assert ds["max_holding_days"] == 9
    splits = purged_day_grouped_splits(ds["days"], n_splits=5, embargo_days=1, exit_days=ds["exit_days"])
    assert splits
    for train_idx, test_idx in splits:
        test_days = [ds["days"][i] for i in test_idx]
        t0, t1 = min(test_days), max(test_days)
        if swing_idx in train_idx:
            # Interval [day3, day12] must be clear of [t0-9d, t1+9d].
            from datetime import date as _date

            lo = _date.fromisoformat(t0) - timedelta(days=9)
            hi = _date.fromisoformat(t1) + timedelta(days=9)
            entry_d = _date.fromisoformat(ds["days"][swing_idx])
            exit_d = _date.fromisoformat(ds["exit_days"][swing_idx])
            assert exit_d < lo or entry_d > hi


def test_h6_fold_medians_exclude_test_fold() -> None:
    rows = []
    for i in range(10):
        rows.append(
            {
                "features": {"weighted_score": float(i * 10)},  # 0..90
                "label": i % 2,
                "r_multiple": 0.5,
                "day": f"2026-11-{i + 1:02d}",
                "exit_day": f"2026-11-{i + 1:02d}",
                "decision": "TAKEN",
                "strategy_code": "X",
            }
        )
    ds = build_meta_label_dataset(rows)
    train_idx = [0, 1, 2, 3]  # weighted_score 0,10,20,30 -> median 15
    medians = fold_medians(ds, train_idx)
    assert medians["weighted_score"] == 15.0
    assert ds["medians"]["weighted_score"] == 45.0  # full-data median differs
    vec = vectorize_fold(ds, train_idx, [9])
    names = ds["feature_names"]
    assert vec[0][names.index("weighted_score")] == 90.0


# ---------------------------------------------------------------------------
# H7: calibration gates
# ---------------------------------------------------------------------------


def _cal_rows(n: int, *, days: int = 25, seed: int = 5) -> list[dict]:
    import random

    rng = random.Random(seed)  # noqa: S311 - deterministic test data
    rows = []
    for i in range(n):
        score = rng.uniform(40, 95)
        p_win = 0.15 + (score - 40) / 55 * 0.70
        rows.append(
            {
                "features": {
                    "weighted_score": score,
                    "agreement": rng.uniform(0, 1),
                    "quality_score": score,
                    "pop_pct": rng.uniform(35, 85),
                    "ev_ratio": rng.uniform(-0.1, 0.5),
                    "cost_ratio": rng.uniform(0.02, 0.3),
                },
                "label": 1 if rng.random() < p_win else 0,
                "day": f"2026-11-{(i % days) + 1:02d}",
                "setup_signature": f"sig-{i}",
            }
        )
    return rows


def test_h7_holdout_below_100_blocks_activation() -> None:
    # 250 rows / 25 days -> holdout ~75 rows < 100: inactive despite skill.
    state = fit_calibrator(_cal_rows(250))
    assert state is not None
    assert state["n_holdout"] < 100
    assert state["active"] is False


def test_h7_refit_on_all_data_after_gating() -> None:
    state = fit_calibrator(_cal_rows(600))
    assert state is not None and state["active"] is True, state["gate_notes"]
    assert state["n_refit"] == state["n_total"] == 600
    assert state["n_train"] < 600  # evaluation used the train split only
    assert "gate_brier_skill_worse_method" in state


def test_h7_distinct_days_gate() -> None:
    # 600 rows but only 3 distinct days -> C4 day-diversity gate blocks.
    state = fit_calibrator(_cal_rows(600, days=3))
    assert state is not None
    assert state["distinct_days"] == 3
    assert state["active"] is False


# ---------------------------------------------------------------------------
# H8 / M10: settlement tick robustness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m10_stuck_open_row_age_expires(db_session) -> None:
    old = utc_now() - timedelta(days=10)
    row = ShadowCandidate(
        candidate_ref="stuck-1",
        source="PAPER",
        underlying_name="NIFTY",
        strategy_code="IRON_CONDOR",
        market_regime="SIDEWAYS_RANGE",
        direction="NEUTRAL",
        decision="TAKEN",
        executed=False,
        veto_reasons=[],
        entry_rule_failures=[],
        suggested_lots=1,
        legs=[_leg(expiry="", symbol="NIFTY25000CE")],  # no expiry anywhere (symbol carries none either): previously OPEN forever
        entry_ts=old,
        status="OPEN",
        settlement_marks={},
        mark_path=[],
        features={},
    )
    db_session.add(row)
    await db_session.commit()
    counts = await settle_due_candidates(
        db_session, marks_by_symbol={}, spot_by_underlying={}, now_utc=utc_now()
    )
    await db_session.commit()
    assert counts["expired_no_data"] == 1
    await db_session.refresh(row)
    assert row.status == "EXPIRED_NO_DATA"


@pytest.mark.asyncio
async def test_h8_truncated_mark_path_expires_instead_of_settling(db_session) -> None:
    row = ShadowCandidate(
        candidate_ref="trunc-1",
        source="PAPER",
        underlying_name="NIFTY",
        strategy_code="IRON_CONDOR",
        market_regime="SIDEWAYS_RANGE",
        direction="NEUTRAL",
        decision="TAKEN",
        executed=False,
        veto_reasons=[],
        entry_rule_failures=[],
        suggested_lots=1,
        legs=[_leg()],
        entry_ts=utc_now() - timedelta(hours=1),
        status="OPEN",
        settlement_marks={"mark_path_truncated": True},
        mark_path=[],
        features={},
    )
    db_session.add(row)
    await db_session.commit()
    counts = await settle_due_candidates(
        db_session,
        marks_by_symbol={"NIFTY29DEC2625000CE": (Decimal("90"), Decimal("92"))},
        spot_by_underlying={"NIFTY": Decimal("25000")},
        now_utc=utc_now(),
    )
    await db_session.commit()
    assert counts["expired_no_data"] == 1
    await db_session.refresh(row)
    assert row.status == "EXPIRED_NO_DATA"
    assert row.net_pnl_inr is None


# ---------------------------------------------------------------------------
# M5: calibrated EV does not double-subtract costs
# ---------------------------------------------------------------------------


def test_m5_calibrated_ev_no_double_cost_subtraction(monkeypatch) -> None:
    import app.risk.profit_gates as pg

    monkeypatch.setattr(pg, "_load_calibrated_probability_fn", lambda: (lambda feats: 0.6))
    result = evaluate_calibrated_expectancy_gate(
        features={},
        win_inr=Decimal("1000"),
        loss_inr=Decimal("500"),
        round_trip_cost_inr=Decimal("200"),
        max_loss_inr=Decimal("1000"),
    )
    # p=0.6 net-of-cost: EV = 0.6*1000 - 0.4*500 = 400 (NOT 400-200=200).
    assert result["calibrated_ev_inr"] == Decimal("400.00")
    assert result["passed"] is True  # hurdle = 0.15*1000 = 150


# ---------------------------------------------------------------------------
# M6: predict_with_state hard-fails on feature mismatch
# ---------------------------------------------------------------------------


def test_m6_predict_with_state_rejects_mismatched_state() -> None:
    state = fit_calibrator(_cal_rows(600))
    assert state is not None
    bad = dict(state)
    bad["feature_names"] = list(reversed(state["feature_names"]))
    # Reversed names still match weight count, but medians/weights now pair
    # wrongly — the dimension check alone cannot catch order swaps, so use
    # a truncated name list for the hard-fail assertion.
    bad["feature_names"] = state["feature_names"][:-1]
    with pytest.raises(ValueError):
        predict_with_state(bad, {"weighted_score": 80.0})
    missing = dict(state)
    missing["feature_names"] = []
    with pytest.raises(ValueError):
        predict_with_state(missing, {"weighted_score": 80.0})


# ---------------------------------------------------------------------------
# M7: explicit denominators
# ---------------------------------------------------------------------------


def test_m7_group_stats_denominators() -> None:
    rows = []
    cases = [(Decimal("1.0"), Decimal("500")), (None, Decimal("-200")), (Decimal("-1.0"), Decimal("-300"))]
    for i, (r_mult, net) in enumerate(cases):
        row = _validation_row(executed=True, day_offset=i, ref=f"g{i}", shadow_net=str(net))
        row.r_multiple = r_mult
        rows.append(row)
    stats = _group_stats(rows)
    assert stats["n_settled"] == 3
    assert stats["n_with_r"] == 2
    assert stats["n_with_pnl"] == 3
    assert stats["n_without_r"] == 1
    assert stats["expectancy_r"] == 0.0  # (1 + -1)/2
    assert stats["win_rate"] == round(1 / 3, 4)  # over n_with_pnl


# ---------------------------------------------------------------------------
# M8: summary window == gate window
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m8_summary_uses_gate_window(db_session) -> None:
    old = utc_now() - timedelta(days=120)
    for i in range(5):
        db_session.add(_settled_scalp_row(entry_ts=old, strike=str(24000 + i * 50)))
    await db_session.commit()
    summary = await shadow_summary(db_session)
    gate = {row["strategy_code"]: row for row in summary["scalp_gate"]}
    assert gate["VWAP_BREAKOUT_SCALP"]["settled_samples"] == 0  # outside 90d window
    assert gate["VWAP_BREAKOUT_SCALP"]["proven"] is False


# ---------------------------------------------------------------------------
# L1: true 5-paise tick rounding
# ---------------------------------------------------------------------------


def test_l1_tick_rounding_produces_valid_ticks() -> None:
    assert tick_round(Decimal("10.02")) == Decimal("10.00")
    assert tick_round(Decimal("10.03")) == Decimal("10.05")
    assert tick_round(Decimal("5.99")) == Decimal("6.00")
    assert tick_round(Decimal("11.02")) == Decimal("11.00")
    # Settlement exit marks are tick-valid.
    entry = IST_0930
    path = [
        _snap(
            entry + timedelta(minutes=30),
            "25000",
            {"NIFTY29DEC2625000CE": (Decimal("130.02"), Decimal("131.01"))},
        )
    ]
    result = settle_candidate(
        legs=[_leg()],
        entry_ts=entry,
        price_path=path,
        strategy_code="LONG_CALL_MOMENTUM",
        target_price=Decimal("125"),
        max_loss_per_lot_inr=Decimal("6500"),
    )
    assert result is not None
    mark = Decimal(result.exit_marks["NIFTY29DEC2625000CE"])
    assert (mark * 20) == (mark * 20).to_integral_value()  # multiple of 0.05
