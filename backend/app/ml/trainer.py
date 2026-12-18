"""Purged Walk-Forward LightGBM trainer, recorded option-chain label builder, shadow evaluator & promotion gate."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, roc_auc_score
from sklearn.model_selection import TimeSeriesSplit
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import to_utc, utc_now
from app.ml.features import (
    DELIVERY_FEATURE_NAMES,
    OPTIONS_FEATURE_NAMES,
    build_training_matrix_5m,
    build_training_matrix_daily,
    extract_options_features_from_context,
)
from app.ml.models import (
    compute_file_sha256,
    current_ml_library_versions,
    evaluate_promotion_gate,
    get_delivery_meta_model,
    get_options_meta_model,
)
from app.models.market import Instrument, MarketCandle, OptionChainSnapshot
from app.models.ml import MLShadowPrediction

logger = get_logger(__name__)


def _extract_atm_leg(chain_payload: dict[str, Any], atm_strike: float, opt_type: str) -> dict[str, Any] | None:
    strikes = chain_payload.get("strikes") or []
    best_leg: dict[str, Any] | None = None
    best_dist: float | None = None
    for row in strikes:
        try:
            k = float(row.get("strike_price") or 0)
        except (TypeError, ValueError):
            continue
        leg = row.get(opt_type)
        if not isinstance(leg, dict):
            continue
        dist = abs(k - atm_strike)
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_leg = leg
    return best_leg


def _find_strike_leg(chain_payload: dict[str, Any], strike_str: Any, opt_type: str) -> dict[str, Any] | None:
    target = str(strike_str)
    for row in chain_payload.get("strikes") or []:
        if str(row.get("strike_price")) == target and isinstance(row.get(opt_type), dict):
            return dict(row[opt_type])
    return None


def _mid_or_ltp(leg: dict[str, Any] | None) -> float:
    if not leg:
        return 0.0
    try:
        bid = float(leg.get("bid_price") or 0)
        ask = float(leg.get("ask_price") or 0)
        if bid > 0 and ask > 0 and ask >= bid:
            return 0.5 * (bid + ask)
        return float(leg.get("ltp") or 0)
    except (TypeError, ValueError):
        return 0.0


async def build_option_chain_outcome_dataset(
    db: AsyncSession,
    *,
    horizon_minutes: int = 30,
    target_return_pct: float = 12.0,
    slippage_bps: float = 15.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, dict[str, Any]]:
    """Construct labeled F&O dataset from REAL recorded OptionChainSnapshot outcomes (never spot proxies)."""
    snaps = (
        await db.scalars(
            select(OptionChainSnapshot).order_by(
                OptionChainSnapshot.underlying_name.asc(),
                OptionChainSnapshot.expiry_date.asc(),
                OptionChainSnapshot.snapshot_ts.asc(),
            )
        )
    ).all()

    by_series: dict[tuple[str, Any], list[OptionChainSnapshot]] = {}
    for s in snaps:
        by_series.setdefault((s.underlying_name, s.expiry_date), []).append(s)

    x_rows: list[np.ndarray] = []
    y_rows: list[int] = []
    t_rows: list[int] = []
    r_rows: list[float] = []
    min_ts: str | None = None
    max_ts: str | None = None

    horizon_delta = timedelta(minutes=max(1, horizon_minutes))
    cost_frac = (slippage_bps / 10000.0) * 2.0 + 0.0025  # Round-trip spread + STT/fees

    for (_u_name, exp_dt), series in by_series.items():
        if len(series) < 2:
            continue
        series_ts = [to_utc(s.snapshot_ts) for s in series]
        for idx, cur in enumerate(series):
            cur_ts = series_ts[idx]
            target_ts = cur_ts + horizon_delta
            fut: OptionChainSnapshot | None = None
            for j in range(idx + 1, len(series)):
                if series_ts[j] >= target_ts:
                    if (series_ts[j] - cur_ts) <= timedelta(hours=3):
                        fut = series[j]
                    break
            if fut is None:
                continue

            payload = cur.chain_payload if isinstance(cur.chain_payload, dict) else {}
            fut_payload = fut.chain_payload if isinstance(fut.chain_payload, dict) else {}
            pcr_oi = float(cur.pcr_oi) if cur.pcr_oi is not None else 1.0
            opt_type = "CE" if pcr_oi >= 1.0 else "PE"
            direction = "BULLISH" if opt_type == "CE" else "BEARISH"

            entry_leg = _extract_atm_leg(payload, float(cur.atm_strike), opt_type)
            if not entry_leg:
                continue
            ask_entry = float(entry_leg.get("ask_price") or entry_leg.get("ltp") or 0.0)
            if ask_entry <= 0.0:
                continue

            fut_leg = _find_strike_leg(fut_payload, entry_leg.get("strike_price", cur.atm_strike), opt_type)
            if fut_leg is None:
                fut_leg = _extract_atm_leg(fut_payload, float(cur.atm_strike), opt_type)
            bid_exit = float((fut_leg or {}).get("bid_price") or (fut_leg or {}).get("ltp") or 0.0)
            if bid_exit <= 0.0:
                continue

            gross_ret = (bid_exit - ask_entry) / ask_entry
            net_ret = gross_ret - cost_frac
            label = 1 if (net_ret * 100.0) >= target_return_pct * 0.5 and net_ret > 0 else 0
            net_r = max(-1.5, min(3.0, (net_ret * 100.0) / max(1.0, target_return_pct)))

            dte_days = max(0, (exp_dt - cur_ts.date()).days)
            iv_skew = payload.get("iv_skew_25d")
            atm_iv = payload.get("atm_iv")

            feat_vec, _ = extract_options_features_from_context(
                spot_price=cur.spot_price,
                direction=direction,
                strategy_category="BUYING",
                leg_count=1,
                reward_to_risk=1.8,
                mtf_alignment_score=20 if direction == "BULLISH" else -20,
                adx_14=22.0,
                adx_rising=True,
                plus_di=25.0 if direction == "BULLISH" else 16.0,
                minus_di=16.0 if direction == "BULLISH" else 25.0,
                rsi_14=56.0 if direction == "BULLISH" else 44.0,
                macd_histogram=0.5 if direction == "BULLISH" else -0.5,
                vwap=cur.spot_price,
                vwap_cross_count_12=1,
                choppiness_index=45.0,
                bb_width_pct=1.4,
                atr_14=float(cur.spot_price) * 0.004,
                volume_ratio=1.2,
                order_flow_ratio=0.1,
                total_net_gex=None,
                gamma_flip_strike=None,
                pcr_oi=pcr_oi,
                iv_skew_25d=float(iv_skew) if iv_skew is not None else None,
                vrp_pct=None,
                iv_percentile=None,
                oi_resistance_strike=None,
                oi_support_strike=None,
                dte_days=dte_days,
                vix_level=float(atm_iv) if atm_iv is not None else 14.0,
                vix_change_pct=0.0,
                breadth_score=10.0 if direction == "BULLISH" else -10.0,
                breakeven_dist_pts=ask_entry,
                remaining_em_pts=float(cur.spot_price) * 0.01,
            )
            x_rows.append(feat_vec)
            y_rows.append(label)
            t_rows.append(int(cur_ts.timestamp()))
            r_rows.append(float(net_r))

            iso = cur_ts.isoformat()
            if min_ts is None or iso < min_ts:
                min_ts = iso
            if max_ts is None or iso > max_ts:
                max_ts = iso

    if not x_rows:
        return (
            np.empty((0, len(OPTIONS_FEATURE_NAMES)), dtype=np.float32),
            np.empty((0,), dtype=np.int32),
            np.empty((0,), dtype=np.int64),
            np.empty((0,), dtype=np.float32),
            {
                "label_source": "option_chain_snapshots",
                "source": "option_chain_snapshots",
                "date_range": "empty",
                "label_definition": f"Forward {horizon_minutes}m option ATM bid/ask net return > 0",
            },
        )

    return (
        np.vstack(x_rows).astype(np.float32),
        np.asarray(y_rows, dtype=np.int32),
        np.asarray(t_rows, dtype=np.int64),
        np.asarray(r_rows, dtype=np.float32),
        {
            "label_source": "option_chain_snapshots",
            "source": "option_chain_snapshots",
            "date_range": f"{min_ts}..{max_ts}",
            "label_definition": (
                f"Forward {horizon_minutes}m recorded option contract net return after spread & costs"
            ),
        },
    )


async def evaluate_shadow_model_performance(
    db: AsyncSession,
    *,
    artifact_name: str = "options_meta_lgbm",
    horizon_minutes: int = 30,
) -> dict[str, Any]:
    """Settle & compute shadow-mode duration (days) and expectancy delta vs baseline."""
    rows = (
        await db.scalars(
            select(MLShadowPrediction)
            .where(MLShadowPrediction.artifact_name == artifact_name)
            .order_by(MLShadowPrediction.feature_ts.asc())
        )
    ).all()
    if not rows:
        return {
            "artifact_name": artifact_name,
            "total_predictions": 0,
            "evaluated_predictions": 0,
            "shadow_days": 0,
            "baseline_expectancy_inr": 0.0,
            "filtered_expectancy_inr": 0.0,
            "expectancy_delta_inr": 0.0,
            "promotion_eligible": False,
        }

    # Attempt settlement against recorded OptionChainSnapshot rows for unevaluated rows
    horizon_delta = timedelta(minutes=horizon_minutes)
    settled_new = 0
    for r in rows:
        if r.outcome_evaluated:
            continue
        ts_utc = to_utc(r.feature_ts)
        entry_snap = await db.scalar(
            select(OptionChainSnapshot)
            .where(
                OptionChainSnapshot.underlying_name == r.underlying_name,
                OptionChainSnapshot.snapshot_ts >= ts_utc - timedelta(minutes=2),
                OptionChainSnapshot.snapshot_ts <= ts_utc + timedelta(minutes=2),
            )
            .order_by(OptionChainSnapshot.snapshot_ts.asc())
            .limit(1)
        )
        exit_snap = await db.scalar(
            select(OptionChainSnapshot)
            .where(
                OptionChainSnapshot.underlying_name == r.underlying_name,
                OptionChainSnapshot.snapshot_ts >= ts_utc + horizon_delta,
                OptionChainSnapshot.snapshot_ts <= ts_utc + horizon_delta + timedelta(minutes=60),
            )
            .order_by(OptionChainSnapshot.snapshot_ts.asc())
            .limit(1)
        )
        if entry_snap and exit_snap:
            opt_t = "PE" if r.direction == "BEARISH" else "CE"
            e_leg = _extract_atm_leg(entry_snap.chain_payload, float(entry_snap.atm_strike), opt_t)
            x_leg = _find_strike_leg(
                exit_snap.chain_payload,
                (e_leg or {}).get("strike_price", entry_snap.atm_strike),
                opt_t,
            ) or _extract_atm_leg(exit_snap.chain_payload, float(exit_snap.atm_strike), opt_t)
            entry_px = _mid_or_ltp(e_leg)
            exit_px = _mid_or_ltp(x_leg)
            if entry_px > 0 and exit_px > 0:
                ret_pct = ((exit_px - entry_px) / entry_px) * 100.0
                r.realized_return_pct = round(ret_pct, 4)  # type: ignore[assignment]
                r.realized_pnl_inr = round((exit_px - entry_px) * 65.0, 2)  # type: ignore[assignment]
                r.realized_label = 1 if exit_px > entry_px else 0
                r.outcome_evaluated = True
                r.evaluated_at = utc_now()
                settled_new += 1

    if settled_new > 0:
        await db.commit()

    evaluated = [r for r in rows if r.outcome_evaluated and r.realized_pnl_inr is not None]
    first_ts = to_utc(rows[0].feature_ts)
    last_ts = to_utc(rows[-1].feature_ts)
    shadow_days = max(0, (last_ts - first_ts).days)

    if not evaluated:
        return {
            "artifact_name": artifact_name,
            "total_predictions": len(rows),
            "evaluated_predictions": 0,
            "shadow_days": shadow_days,
            "baseline_expectancy_inr": 0.0,
            "filtered_expectancy_inr": 0.0,
            "expectancy_delta_inr": 0.0,
            "promotion_eligible": False,
        }

    all_pnls = [float(r.realized_pnl_inr) for r in evaluated]
    min_prob = float(get_settings().ml_min_win_prob_pct)
    filt_pnls = [float(r.realized_pnl_inr) for r in evaluated if float(r.predicted_prob_pct) >= min_prob]
    base_exp = sum(all_pnls) / len(all_pnls)
    filt_exp = (sum(filt_pnls) / len(filt_pnls)) if filt_pnls else base_exp
    delta_exp = filt_exp - base_exp
    min_days = int(get_settings().ml_min_shadow_days)
    return {
        "artifact_name": artifact_name,
        "total_predictions": len(rows),
        "evaluated_predictions": len(evaluated),
        "shadow_days": shadow_days,
        "baseline_expectancy_inr": round(base_exp, 2),
        "filtered_expectancy_inr": round(filt_exp, 2),
        "expectancy_delta_inr": round(delta_exp, 2),
        "promotion_eligible": shadow_days >= min_days and delta_exp > 0.0 and len(evaluated) >= 30,
    }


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
    min_roc_auc: float = 0.55,
    min_profit_factor: float = 1.10,
    min_shadow_days: int = 28,
    label_source: str = "underlying_candle_proxy",
    provenance_source: str = "market_candles",
    date_range: str | None = None,
    label_definition: str = "Triple-barrier candle return label",
    shadow_eval: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Chronological purged TimeSeriesSplit OOS training + SHA-256 + strict promotion gate."""
    n = len(y)
    if n < 250 or len(np.unique(y)) < 2:
        return {
            "artifact": artifact_name,
            "promoted": False,
            "shadow_only": True,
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
            "shadow_only": True,
            "sample_count": int(n),
            "reason": "INSUFFICIENT_OOF_FOLDS",
        }

    oof_raw_arr = np.asarray(oof_raw, dtype=np.float64).reshape(-1, 1)
    oof_y_arr = np.asarray(oof_y, dtype=int)
    oof_r_arr = np.asarray(oof_r, dtype=float)

    calibrator = LogisticRegression(C=1.0, max_iter=500)
    calibrator.fit(oof_raw_arr, oof_y_arr)
    oof_probs = np.clip(calibrator.predict_proba(oof_raw_arr)[:, 1], 0.01, 0.99)

    oos_auc = float(roc_auc_score(oof_y_arr, oof_probs))
    oos_brier = float(brier_score_loss(oof_y_arr, oof_probs))
    base_wr = float(np.mean(oof_y_arr) * 100.0)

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

    lib_versions = current_ml_library_versions()
    eff_range = date_range or f"epoch:{int(ts.min())}..{int(ts.max())}"
    eff_shadow_eval = shadow_eval if isinstance(shadow_eval, dict) else {
        "shadow_days": 0,
        "evaluated_predictions": 0,
        "expectancy_delta_inr": 0.0,
    }

    metadata: dict[str, Any] = {
        "artifact": artifact_name,
        "version": f"lgbm-{utc_now().strftime('%Y%m%d%H%M')}",
        "trained_at_utc": utc_now().isoformat(),
        "promoted": True,
        "shadow_only": False,
        "label_source": label_source,
        "library_versions": lib_versions,
        "provenance": {
            "source": provenance_source,
            "date_range": eff_range,
            "label_definition": label_definition,
            "label_source": label_source,
            "library_versions": lib_versions,
        },
        "shadow_eval": eff_shadow_eval,
        "sample_count": int(n),
        "oof_samples": int(len(oof_y_arr)),
        "oos_roc_auc": round(oos_auc, 4),
        "oos_brier_score": round(oos_brier, 4),
        "baseline_win_rate_pct": round(base_wr, 2),
        "filtered_win_rate_pct": sel_wr,
        "oos_profit_factor": oos_pf,
        "filtered_trades_count": int(len(sel_r)),
        "top_features": importances,
        "gate_thresholds": {
            "min_roc_auc": min_roc_auc,
            "min_profit_factor": min_profit_factor,
            "min_shadow_days": min_shadow_days,
            "required_label_source": "option_chain_snapshots",
        },
    }

    gate_ok, blockers = evaluate_promotion_gate(
        metadata,
        min_roc_auc=min_roc_auc,
        min_shadow_days=min_shadow_days,
        min_profit_factor=min_profit_factor,
    )
    metadata["promoted"] = gate_ok
    metadata["shadow_only"] = not gate_ok
    metadata["promotion_blockers"] = blockers

    model_dir.mkdir(parents=True, exist_ok=True)
    joblib_path = model_dir / f"{artifact_name}.joblib"
    meta_path = model_dir / f"{artifact_name}.meta.json"

    # Persist joblib bundle when OOF evaluation finishes (for shadow mode or active promoted mode)
    joblib.dump(
        {
            "booster": final_clf.booster_,
            "calibrator": calibrator,
            "feature_names": list(feature_names),
            "metadata": metadata,
        },
        joblib_path,
        compress=3,
    )
    metadata["sha256"] = compute_file_sha256(joblib_path)
    meta_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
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


async def train_options_model_from_recorded_chains(
    db: AsyncSession,
    *,
    model_dir: str | None = None,
) -> dict[str, Any]:
    """Train Options Meta-Model strictly from recorded OptionChainSnapshot outcomes + shadow gate."""
    settings = get_settings()
    out_dir = Path(model_dir or settings.ml_model_dir)
    x, y, ts, net_r, prov_info = await build_option_chain_outcome_dataset(db)
    shadow_eval = await evaluate_shadow_model_performance(db, artifact_name="options_meta_lgbm")

    if len(y) == 0:
        return {
            "artifact": "options_meta_lgbm",
            "promoted": False,
            "shadow_only": True,
            "sample_count": 0,
            "reason": "NO_RECORDED_OPTION_CHAIN_OUTCOMES",
            "shadow_eval": shadow_eval,
        }

    meta = _purged_walk_forward_train(
        x=x,
        y=y,
        ts=ts,
        net_r=net_r,
        feature_names=OPTIONS_FEATURE_NAMES,
        artifact_name="options_meta_lgbm",
        model_dir=out_dir,
        purge_gap_samples=20,
        min_roc_auc=float(settings.ml_min_oos_auc),
        min_shadow_days=int(settings.ml_min_shadow_days),
        label_source="option_chain_snapshots",
        provenance_source=str(prov_info["source"]),
        date_range=str(prov_info["date_range"]),
        label_definition=str(prov_info["label_definition"]),
        shadow_eval=shadow_eval,
    )
    get_options_meta_model().invalidate()
    return meta


async def train_and_validate_meta_models(
    db: AsyncSession,
    *,
    model_dir: str | None = None,
) -> dict[str, Any]:
    """Train & validate meta-models; candle-proxy models stay shadow-only unless chain labels & shadow gate pass."""
    settings = get_settings()
    out_dir = Path(model_dir or settings.ml_model_dir)

    # Prefer recorded option-chain outcomes when sufficient samples exist; else train candle shadow model
    chain_meta = await train_options_model_from_recorded_chains(db, model_dir=str(out_dir))
    if chain_meta.get("sample_count", 0) >= 250:
        opt_meta = chain_meta
    else:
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
            shadow_eval = await evaluate_shadow_model_performance(db, artifact_name="options_meta_lgbm")
            opt_meta = _purged_walk_forward_train(
                x=np.vstack(x5_list),
                y=np.concatenate(y5_list),
                ts=np.concatenate(t5_list),
                net_r=np.concatenate(r5_list),
                feature_names=OPTIONS_FEATURE_NAMES,
                artifact_name="options_meta_lgbm",
                model_dir=out_dir,
                purge_gap_samples=25,
                min_roc_auc=float(settings.ml_min_oos_auc),
                min_shadow_days=int(settings.ml_min_shadow_days),
                label_source="underlying_candle_proxy",
                provenance_source="market_candles_5m",
                label_definition="5m underlying candle forward return proxy (shadow-only)",
                shadow_eval=shadow_eval,
            )
        else:
            opt_meta = {
                "artifact": "options_meta_lgbm",
                "promoted": False,
                "shadow_only": True,
                "sample_count": 0,
                "reason": "NO_5M_CANDLES",
            }

    # Equity Delivery 1D Meta-Model (candle proxy -> shadow until promoted)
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
        del_shadow = await evaluate_shadow_model_performance(db, artifact_name="delivery_meta_lgbm")
        del_meta = _purged_walk_forward_train(
            x=np.vstack(x1_list),
            y=np.concatenate(y1_list),
            ts=np.concatenate(t1_list),
            net_r=np.concatenate(r1_list),
            feature_names=DELIVERY_FEATURE_NAMES,
            artifact_name="delivery_meta_lgbm",
            model_dir=out_dir,
            purge_gap_samples=15,
            min_roc_auc=float(settings.ml_min_oos_auc),
            min_shadow_days=int(settings.ml_min_shadow_days),
            label_source="underlying_candle_proxy",
            provenance_source="market_candles_1d",
            label_definition="1D equity triple-barrier forward return proxy (shadow-only)",
            shadow_eval=del_shadow,
        )
    else:
        del_meta = {
            "artifact": "delivery_meta_lgbm",
            "promoted": False,
            "shadow_only": True,
            "sample_count": 0,
            "reason": "NO_1D_CANDLES",
        }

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
        "ml_enforce_promotion_gate": settings.ml_enforce_promotion_gate,
        "ml_min_oos_auc": settings.ml_min_oos_auc,
        "ml_min_shadow_days": settings.ml_min_shadow_days,
        "model_dir": settings.ml_model_dir,
        "runtime_library_versions": current_ml_library_versions(),
        "options_meta_model": get_options_meta_model().get_metadata(),
        "delivery_meta_model": get_delivery_meta_model().get_metadata(),
    }


async def get_ml_shadow_report(db: AsyncSession) -> dict[str, Any]:
    recent = (
        await db.scalars(select(MLShadowPrediction).order_by(desc(MLShadowPrediction.feature_ts)).limit(25))
    ).all()
    return {
        "options_shadow_eval": await evaluate_shadow_model_performance(db, artifact_name="options_meta_lgbm"),
        "delivery_shadow_eval": await evaluate_shadow_model_performance(db, artifact_name="delivery_meta_lgbm"),
        "recent_predictions": [
            {
                "id": str(r.id),
                "artifact_name": r.artifact_name,
                "model_version": r.model_version,
                "underlying_name": r.underlying_name,
                "strategy_code": r.strategy_code,
                "direction": r.direction,
                "predicted_prob_pct": str(r.predicted_prob_pct),
                "shadow_only": r.shadow_only,
                "model_active": r.model_active,
                "outcome_evaluated": r.outcome_evaluated,
                "realized_pnl_inr": str(r.realized_pnl_inr) if r.realized_pnl_inr is not None else None,
                "feature_ts": to_utc(r.feature_ts).isoformat(),
            }
            for r in recent
        ],
    }
