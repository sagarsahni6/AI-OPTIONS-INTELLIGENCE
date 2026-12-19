from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.learning import compute_learning_scoreboard
from app.core.config import get_settings
from app.core.time_utils import utc_now
from app.ml.features import (
    DELIVERY_FEATURE_NAMES,
    OPTIONS_FEATURE_NAMES,
    extract_delivery_features_from_inputs,
    extract_options_features_from_context,
)
from app.ml.models import get_options_meta_model
from app.ml.trainer import _purged_walk_forward_train
from app.models.trading import TradeJournal
from app.models.user import User
from app.strategies.base import StrategyLegBlueprint
from app.strategies.registry import STRATEGY_BY_CODE
from app.strategies.scoring import QuantEdgeContext, score_strategy_candidate


def _make_dummy_leg(side: str = "BUY", opt: str = "CE") -> StrategyLegBlueprint:
    return StrategyLegBlueprint(
        token="1001",
        trading_symbol=f"NIFTY25000{opt}",
        option_type=opt,
        side=side,
        strike_price=Decimal("25000"),
        expiry_date=date.today() + timedelta(days=2),
        lot_size=75,
        lots=1,
        entry_price=Decimal("120.00"),
        bid_price=Decimal("119.50"),
        ask_price=Decimal("120.50"),
        liquidity_score=Decimal("85.0"),
        delta=Decimal("0.50"),
        gamma=Decimal("0.002"),
        theta=Decimal("-12.0"),
        vega=Decimal("11.0"),
    )


def test_feature_extractors_shapes_and_no_nans() -> None:
    vec_opt, map_opt = extract_options_features_from_context(
        spot_price=Decimal("25000"),
        direction="BULLISH",
        strategy_category="BUYING",
        leg_count=1,
        reward_to_risk=Decimal("1.8"),
        mtf_alignment_score=40,
        adx_14=Decimal("26.5"),
        adx_rising=True,
        plus_di=Decimal("28"),
        minus_di=Decimal("14"),
        rsi_14=Decimal("58"),
        macd_histogram=Decimal("4.2"),
        vwap=Decimal("24950"),
        vwap_cross_count_12=1,
        choppiness_index=Decimal("42"),
        bb_width_pct=Decimal("1.2"),
        atr_14=Decimal("32"),
        volume_ratio=Decimal("1.4"),
        order_flow_ratio=0.18,
        total_net_gex=Decimal("-1000"),
        gamma_flip_strike=Decimal("24900"),
        pcr_oi=Decimal("1.15"),
        iv_skew_25d=Decimal("1.5"),
        vrp_pct=Decimal("-1.2"),
        iv_percentile=Decimal("40"),
        oi_resistance_strike=Decimal("25400"),
        oi_support_strike=Decimal("24800"),
        dte_days=2,
        vix_level=Decimal("14.5"),
        vix_change_pct=Decimal("-1.0"),
        breadth_score=35.0,
        breakeven_dist_pts=Decimal("90"),
        remaining_em_pts=Decimal("180"),
    )
    assert vec_opt.shape == (len(OPTIONS_FEATURE_NAMES),)
    assert np.all(np.isfinite(vec_opt))
    assert map_opt["adx_14"] == 26.5

    vec_del, _ = extract_delivery_features_from_inputs(
        price=1500.0,
        ema20=1460.0,
        ema50=1410.0,
        ema200=1320.0,
        weekly_daily_mtf=75.0,
        rsi_14=61.0,
        adx_14=24.0,
        bb_width_pct=6.5,
        atr_14=25.0,
        volume_ratio=1.6,
        up_down_vol_ratio=1.45,
        delivery_pct=56.0,
        range_pos_20d=0.84,
        rs_vs_nifty_20d=0.04,
        roe_pct=21.0,
        debt_to_equity=0.2,
        eps_growth_pct=19.0,
        pe_vs_sector=0.92,
        horizon="SWING",
    )
    assert vec_del.shape == (len(DELIVERY_FEATURE_NAMES),)
    assert np.all(np.isfinite(vec_del))


def test_purged_walk_forward_train_promotes_and_predicts(tmp_path: Path, monkeypatch) -> None:
    rng = np.random.default_rng(42)
    n = 600
    n_feat = len(OPTIONS_FEATURE_NAMES)
    x = rng.normal(0.0, 1.0, size=(n, n_feat)).astype(np.float32)
    # Plant clear monotonic relationship so OOS ROC-AUC > 0.75 & PF > 1.5
    signal = 1.8 * x[:, 0] - 1.2 * x[:, 4] + 0.7 * x[:, 11] + rng.normal(0.0, 0.35, size=n)
    y = (signal > 0.0).astype(np.int32)
    net_r = np.where(y == 1, 1.6, -1.0).astype(np.float32)
    # Spread samples across 20 trading days for day-grouped purged CV.
    day_idx = np.arange(n) // 30
    ts = 1767225600 + day_idx * 86400 + (np.arange(n) % 30) * 600
    monkeypatch.setenv("ML_ARTIFACT_HMAC_KEY", "unit-test-hmac-key")
    get_settings.cache_clear()

    res = _purged_walk_forward_train(
        x=x,
        y=y,
        ts=ts,
        net_r=net_r,
        feature_names=OPTIONS_FEATURE_NAMES,
        artifact_name="options_meta_lgbm",
        model_dir=tmp_path,
        purge_gap_samples=15,
        min_roc_auc=0.55,
        min_profit_factor=1.10,
        label_source="option_chain_snapshots",
        provenance_source="option_chain_snapshots",
        label_definition="synthetic option-chain 30m return outcome",
        artifact_version="lgbm-test-v1",
        shadow_eval={
            "shadow_days": 30,
            "evaluated_predictions": 60,
            "candidate_settled_predictions": 60,
            "evaluation_basis": "CANDIDATE_STRUCTURES",
            "model_version": "lgbm-test-v1",
            "expectancy_delta_inr": 250.0,
        },
    )
    assert res["promoted"] is True
    assert res["shadow_only"] is False
    assert res["oos_roc_auc"] > 0.70

    monkeypatch.setenv("ML_MODEL_DIR", str(tmp_path))
    get_settings.cache_clear()
    model = get_options_meta_model()
    model.invalidate()

    pos_vec = np.zeros(n_feat, dtype=np.float32)
    pos_vec[0] = 2.5
    pos_vec[4] = -2.0
    pred = model.predict_one(pos_vec, fallback_prob_pct=50.0)
    assert pred.model_active is True
    assert pred.shadow_mode is False
    assert pred.win_prob_pct > 65.0
    assert len(pred.top_drivers) == 3
    assert "impact_logit" in pred.top_drivers[0]
    get_settings.cache_clear()


def test_bwb_chop_veto_ml_veto_and_bayesian_shrinkage() -> None:
    # 1. Broken Wing Butterfly in chop / low ADX must be vetoed
    bwb_spec = STRATEGY_BY_CODE["BROKEN_WING_BUTTERFLY"]
    ctx_chop = QuantEdgeContext(
        spot_price=Decimal("25000"),
        adx_14=Decimal("16.5"),
        is_chop_regime=True,
        ml_model_active=True,
        ml_win_prob_pct=36.0,
        ml_min_win_prob_pct=42.0,
        ml_quality_delta=-7.5,
    )
    score_res = score_strategy_candidate(
        spec=bwb_spec,
        market_regime="SIDEWAYS_RANGE",
        legs=[_make_dummy_leg("BUY", "PE")],
        reward_to_risk=Decimal("1.5"),
        atm_iv_pct=Decimal("14"),
        hv_20_pct=Decimal("15"),
        direction="BULLISH",
        quant_context=ctx_chop,
    )
    assert "BWB_REQUIRES_TREND_AND_NO_CHOP" in score_res.breakdown["veto_reasons"]
    assert "ML_LOW_WIN_PROB" in score_res.breakdown["veto_reasons"]
    assert score_res.status == "WAIT"


@pytest.mark.asyncio
async def test_bayesian_shrinkage_and_early_quarantine(db_session: AsyncSession) -> None:
    now = utc_now()
    user = User(
        email="bayes@example.com",
        username="bayes_user",
        full_name="Bayes",
        password_hash="hashed",
        role="TRADER",
    )
    db_session.add(user)
    await db_session.flush()

    # 1 win out of 1 trade for STRATEGY_A -> posterior shrinks toward 50% (around 55.6%), not 100%
    db_session.add(
        TradeJournal(
            user_id=user.id,
            execution_mode="PAPER",
            trading_symbol="NIFTY25000CE",
            underlying_name="NIFTY",
            strategy_code="STRATEGY_A",
            market_regime="BULLISH_TREND",
            outcome_status="WIN",
            net_pnl_inr=Decimal("1440.00"),
            charges_inr=Decimal("60.00"),
            entry_ts=now,
            exit_ts=now,
            decision_snapshot={"exit_reason": "TARGET_REACHED"},
        )
    )
    # 5 straight losses for BROKEN_WING_BUTTERFLY in SIDEWAYS_RANGE -> early quarantine triggers
    for i in range(5):
        trade_ts = now - timedelta(minutes=(i + 1) * 15)
        db_session.add(
            TradeJournal(
                user_id=user.id,
                execution_mode="PAPER",
                trading_symbol=f"NIFTY24500PE_{i}",
                underlying_name="NIFTY",
                strategy_code="BROKEN_WING_BUTTERFLY",
                market_regime="SIDEWAYS_RANGE",
                outcome_status="LOSS",
                net_pnl_inr=Decimal("-1560.00"),
                charges_inr=Decimal("60.00"),
                entry_ts=trade_ts,
                exit_ts=trade_ts,
                decision_snapshot={"exit_reason": "STOP_LOSS_TRIGGERED"},
            )
        )
    await db_session.commit()

    sb = await compute_learning_scoreboard(db_session, lookback_days=30)
    by_code = {row["strategy_code"]: row for row in sb["strategies"]}
    assert 50.0 < by_code["STRATEGY_A"]["posterior_win_rate_pct"] < 65.0
    assert len(sb["quarantined_pairs"]) >= 1
    assert any(q["strategy_code"] == "BROKEN_WING_BUTTERFLY" for q in sb["quarantined_pairs"])
