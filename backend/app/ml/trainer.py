"""Purged Walk-Forward LightGBM trainer & OOS validator over stored historical market candles."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, roc_auc_score
from sklearn.model_selection import TimeSeriesSplit
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.ml.features import (
    DELIVERY_FEATURE_NAMES,
    OPTIONS_FEATURE_NAMES,
    build_training_matrix_5m,
    build_training_matrix_daily,
)
from app.ml.models import get_delivery_meta_model, get_options_meta_model
from app.models.market import Instrument, MarketCandle

logger = get_logger(__name__)


def _purged_walk_forward_train(
    *,
    x: np.ndarray,
    y: np.ndarray,
    ts: np.ndarray,
    net_r: np.ndarray,
    feature_names: tuple[str, ...],
    artifact_name: str,
    model_dir: Path,
    purge_gap_samples: int = 30,
    min_roc_auc: float = 0.54,
    min_profit_factor: float = 1.10,
) -> dict[str, Any]:
    """Chronological sort, 5-fold purged TimeSeriesSplit OOS evaluation, Platt calibration, and gate."""
    n = len(y)
    if n < 250 or len(np.unique(y)) < 2:
        return {
            "artifact": artifact_name,
            "promoted": False,
            "sample_count": int(n),
            "reason": "INSUFFICIENT_SAMPLES_OR_SINGLE_CLASS",
        }

    order = np.argsort(ts, kind="mergesort")
    x_s = x[order]
    y_s = y[order]
    r_s = net_r[order]

    lgb_params: dict[str, Any] = {
        "n_estimators": 140,
        "learning_rate": 0.04,
        "max_depth": 4,
        "num_leaves": 12,
        "min_child_samples": max(20, min(60, n // 25)),
        "subsample": 0.8,
        "colsample_bytree": 0.8,
        "reg_alpha": 1.0,
        "reg_lambda": 2.0,
        "random_state": 42,
        "verbosity": -1,
    }

    splitter = TimeSeriesSplit(n_splits=min(5, max(3, n // 150)))
    oof_raw: list[float] = []
    oof_y: list[int] = []
    oof_r: list[float] = []

    for train_idx, val_idx in splitter.split(x_s):
        # Apply embargo purge gap between train end and validation start
        if len(train_idx) <= purge_gap_samples:
            continue
        purged_train = train_idx[:-purge_gap_samples]
        if len(np.unique(y_s[purged_train])) < 2 or len(np.unique(y_s[val_idx])) < 2:
            continue

        clf = lgb.LGBMClassifier(**lgb_params)
        clf.fit(x_s[purged_train], y_s[purged_train])
        raw_val = clf.booster_.predict(x_s[val_idx], raw_score=True)
        oof_raw.extend(float(v) for v in raw_val)
        oof_y.extend(int(v) for v in y_s[val_idx])
        oof_r.extend(float(v) for v in r_s[val_idx])

    if len(oof_y) < 100 or len(set(oof_y)) < 2:
        return {
            "artifact": artifact_name,
            "promoted": False,
            "sample_count": int(n),
            "reason": "INSUFFICIENT_OOF_FOLDS",
        }

    oof_raw_arr = np.asarray(oof_raw, dtype=np.float64).reshape(-1, 1)
    oof_y_arr = np.asarray(oof_y, dtype=int)
    oof_r_arr = np.asarray(oof_r, dtype=float)

    # Out-of-fold Platt scaling calibrator
    calibrator = LogisticRegression(C=1.0, max_iter=500)
    calibrator.fit(oof_raw_arr, oof_y_arr)
    oof_probs = np.clip(calibrator.predict_proba(oof_raw_arr)[:, 1], 0.01, 0.99)

    oos_auc = float(roc_auc_score(oof_y_arr, oof_probs))
    oos_brier = float(brier_score_loss(oof_y_arr, oof_probs))
    base_wr = float(np.mean(oof_y_arr) * 100.0)

    # Evaluate filtered OOS profit factor at 54% probability threshold (or top-40% quantile if threshold sparse)
    thresh = 0.54
    mask = oof_probs >= thresh
    if int(np.sum(mask)) < 25:
        thresh = float(np.quantile(oof_probs, 0.60))
        mask = oof_probs >= thresh

    sel_r = oof_r_arr[mask]
    sel_y = oof_y_arr[mask]
    gross_win = float(np.sum(sel_r[sel_r > 0]))
    gross_loss = abs(float(np.sum(sel_r[sel_r < 0])))
    oos_pf = round(gross_win / gross_loss, 3) if gross_loss > 0 else round(max(1.0, gross_win), 3)
    sel_wr = round(float(np.mean(sel_y) * 100.0), 2) if len(sel_y) > 0 else base_wr

    promoted = oos_auc >= min_roc_auc and oos_pf >= min_profit_factor

    # Fit final calibrated booster on chronological dataset
    final_clf = lgb.LGBMClassifier(**lgb_params)
    final_clf.fit(x_s, y_s)

    importances = [
        {"feature": fname, "importance": int(imp)}
        for fname, imp in sorted(
            zip(feature_names, final_clf.booster_.feature_importance(importance_type="gain"), strict=False),
            key=lambda kv: kv[1],
            reverse=True,
        )[:8]
    ]

    metadata = {
        "artifact": artifact_name,
        "version": f"lgbm-{utc_now().strftime('%Y%m%d%H%M')}",
        "trained_at_utc": utc_now().isoformat(),
        "promoted": promoted,
        "sample_count": int(n),
        "oof_samples": int(len(oof_y_arr)),
        "oos_roc_auc": round(oos_auc, 4),
        "oos_brier_score": round(oos_brier, 4),
        "baseline_win_rate_pct": round(base_wr, 2),
        "filtered_win_rate_pct": sel_wr,
        "oos_profit_factor": oos_pf,
        "filtered_trades_count": int(len(sel_r)),
        "top_features": importances,
        "gate_thresholds": {"min_roc_auc": min_roc_auc, "min_profit_factor": min_profit_factor},
    }

    model_dir.mkdir(parents=True, exist_ok=True)
    meta_path = model_dir / f"{artifact_name}.meta.json"
    meta_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    if promoted:
        joblib.dump(
            {
                "booster": final_clf.booster_,
                "calibrator": calibrator,
                "feature_names": list(feature_names),
                "metadata": metadata,
            },
            model_dir / f"{artifact_name}.joblib",
            compress=3,
        )
    return metadata


async def _load_candles_by_symbol(
    db: AsyncSession,
    *,
    timeframe: str,
    limit_per_symbol: int = 1200,
) -> dict[str, pd.DataFrame]:
    rows = (
        await db.execute(
            select(
                Instrument.underlying_name,
                MarketCandle.candle_ts,
                MarketCandle.open_price,
                MarketCandle.high_price,
                MarketCandle.low_price,
                MarketCandle.close_price,
                MarketCandle.volume,
            )
            .join(Instrument, MarketCandle.instrument_id == Instrument.id)
            .where(MarketCandle.timeframe == timeframe)
            .order_by(Instrument.underlying_name, MarketCandle.candle_ts.asc())
        )
    ).all()

    grouped: dict[str, list[dict[str, Any]]] = {}
    for sym, ts, o_px, h_px, l_px, c_px, vol in rows:
        key = str(sym or "").upper()
        grouped.setdefault(key, []).append(
            {
                "ts": int(ts.timestamp()),
                "open": float(o_px),
                "high": float(h_px),
                "low": float(l_px),
                "close": float(c_px),
                "volume": int(vol or 0),
            }
        )
    return {
        sym: pd.DataFrame(items[-limit_per_symbol:])
        for sym, items in grouped.items()
        if len(items) >= 75
    }


async def train_and_validate_meta_models(
    db: AsyncSession,
    *,
    model_dir: str | None = None,
) -> dict[str, Any]:
    """Train & walk-forward-validate both F&O Options and Equity Delivery LightGBM meta-models."""
    settings = get_settings()
    out_dir = Path(model_dir or settings.ml_model_dir)

    # 1. F&O 5m Meta-Model
    bars_5m = await _load_candles_by_symbol(db, timeframe="5m", limit_per_symbol=1500)
    x5_list, y5_list, t5_list, r5_list = [], [], [], []
    for _sym, df in bars_5m.items():
        x_m, y_m, t_m, r_m = build_training_matrix_5m(df)
        if len(y_m) > 0:
            x5_list.append(x_m)
            y5_list.append(y_m)
            t5_list.append(t_m)
            r5_list.append(r_m)

    if x5_list:
        opt_meta = _purged_walk_forward_train(
            x=np.vstack(x5_list),
            y=np.concatenate(y5_list),
            ts=np.concatenate(t5_list),
            net_r=np.concatenate(r5_list),
            feature_names=OPTIONS_FEATURE_NAMES,
            artifact_name="options_meta_lgbm",
            model_dir=out_dir,
            purge_gap_samples=25,
        )
    else:
        opt_meta = {"artifact": "options_meta_lgbm", "promoted": False, "sample_count": 0, "reason": "NO_5M_CANDLES"}

    # 2. Equity Delivery 1D Meta-Model
    bars_1d = await _load_candles_by_symbol(db, timeframe="1D", limit_per_symbol=400)
    x1_list, y1_list, t1_list, r1_list = [], [], [], []
    for _sym, df in bars_1d.items():
        x_m, y_m, t_m, r_m = build_training_matrix_daily(df)
        if len(y_m) > 0:
            x1_list.append(x_m)
            y1_list.append(y_m)
            t1_list.append(t_m)
            r1_list.append(r_m)

    if x1_list:
        del_meta = _purged_walk_forward_train(
            x=np.vstack(x1_list),
            y=np.concatenate(y1_list),
            ts=np.concatenate(t1_list),
            net_r=np.concatenate(r1_list),
            feature_names=DELIVERY_FEATURE_NAMES,
            artifact_name="delivery_meta_lgbm",
            model_dir=out_dir,
            purge_gap_samples=15,
        )
    else:
        del_meta = {"artifact": "delivery_meta_lgbm", "promoted": False, "sample_count": 0, "reason": "NO_1D_CANDLES"}

    get_options_meta_model().invalidate()
    get_delivery_meta_model().invalidate()
    return {
        "status": "COMPLETED",
        "model_dir": str(out_dir),
        "options_meta_model": opt_meta,
        "delivery_meta_model": del_meta,
    }


def get_ml_status_summary() -> dict[str, Any]:
    settings = get_settings()
    return {
        "ml_meta_filter_enabled": settings.ml_meta_filter_enabled,
        "ml_min_win_prob_pct": settings.ml_min_win_prob_pct,
        "model_dir": settings.ml_model_dir,
        "options_meta_model": get_options_meta_model().get_metadata(),
        "delivery_meta_model": get_delivery_meta_model().get_metadata(),
    }
