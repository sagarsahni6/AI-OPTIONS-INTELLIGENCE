"""Zero-look-ahead feature engineering for F&O Options and Equity Delivery ML Meta-Models."""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd

OPTIONS_FEATURE_NAMES: tuple[str, ...] = (
    "mtf_alignment",
    "adx_14",
    "adx_rising",
    "di_spread",
    "rsi_14",
    "macd_hist_pct",
    "vwap_dist_pct",
    "vwap_cross_count_12",
    "choppiness_index",
    "bb_width_pct",
    "atr_pct",
    "volume_ratio",
    "order_flow_imbalance",
    "net_gex_sign",
    "gamma_flip_dist_pct",
    "pcr_oi",
    "iv_skew_25d",
    "vrp_pct",
    "ivp_pct",
    "wall_headroom_pct",
    "dte_days",
    "vix_level",
    "vix_chg_pct",
    "breadth_score",
    "strategy_cat_code",
    "leg_count",
    "reward_to_risk",
    "be_to_rem_em_ratio",
)

DELIVERY_FEATURE_NAMES: tuple[str, ...] = (
    "ema20_dist_pct",
    "ema50_dist_pct",
    "ema200_dist_pct",
    "weekly_daily_mtf",
    "rsi_14",
    "adx_14",
    "bb_width_pct",
    "atr_pct",
    "volume_ratio",
    "up_down_vol_ratio",
    "delivery_pct",
    "range_pos_20d",
    "rs_vs_nifty_20d",
    "roe_pct",
    "debt_to_equity",
    "eps_growth_pct",
    "pe_vs_sector",
    "horizon_code",
)


def _sf(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        v = float(val)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def extract_options_features_from_context(
    *,
    spot_price: float | Decimal,
    direction: str,
    strategy_category: str,
    leg_count: int,
    reward_to_risk: float | Decimal,
    mtf_alignment_score: float | int | None,
    adx_14: float | Decimal | None,
    adx_rising: bool | None,
    plus_di: float | Decimal | None,
    minus_di: float | Decimal | None,
    rsi_14: float | Decimal | None,
    macd_histogram: float | Decimal | None,
    vwap: float | Decimal | None,
    vwap_cross_count_12: int,
    choppiness_index: float | Decimal | None,
    bb_width_pct: float | Decimal | None,
    atr_14: float | Decimal | None,
    volume_ratio: float | Decimal | None,
    order_flow_ratio: float | Decimal | None,
    total_net_gex: float | Decimal | None,
    gamma_flip_strike: float | Decimal | None,
    pcr_oi: float | Decimal | None,
    iv_skew_25d: float | Decimal | None,
    vrp_pct: float | Decimal | None,
    iv_percentile: float | Decimal | None,
    oi_resistance_strike: float | Decimal | None,
    oi_support_strike: float | Decimal | None,
    dte_days: int | None,
    vix_level: float | Decimal | None,
    vix_change_pct: float | Decimal | None,
    breadth_score: float | Decimal | None,
    breakeven_dist_pts: float | Decimal | None,
    remaining_em_pts: float | Decimal | None,
) -> tuple[np.ndarray, dict[str, float]]:
    """Build deterministic 28-feature vector for F&O meta-model inference."""
    spot = max(1.0, _sf(spot_price, 1.0))
    dir_sign = 1.0 if direction == "BULLISH" else (-1.0 if direction == "BEARISH" else 0.0)
    mtf_signed = _sf(mtf_alignment_score, 0.0) * (dir_sign if dir_sign != 0.0 else 1.0)
    adx_v = _sf(adx_14, 18.0)
    adx_r = 1.0 if adx_rising is True else (-1.0 if adx_rising is False else 0.0)
    di_spread = (_sf(plus_di, 20.0) - _sf(minus_di, 20.0)) * (dir_sign if dir_sign != 0.0 else 1.0)
    rsi_v = _sf(rsi_14, 50.0)
    macd_pct = (_sf(macd_histogram, 0.0) / spot * 100.0) * (dir_sign if dir_sign != 0.0 else 1.0)
    vwap_v = _sf(vwap, spot)
    vwap_dist_pct = ((spot - vwap_v) / spot * 100.0) * (dir_sign if dir_sign != 0.0 else 1.0)
    chop_v = _sf(choppiness_index, 50.0)
    bb_w = _sf(bb_width_pct, 1.5)
    atr_pct = (_sf(atr_14, spot * 0.004) / spot) * 100.0
    vol_r = _sf(volume_ratio, 1.0)
    of_v = _sf(order_flow_ratio, 0.0) * (dir_sign if dir_sign != 0.0 else 1.0)

    gex_val = _sf(total_net_gex, 0.0)
    gex_sign = 1.0 if gex_val > 0 else (-1.0 if gex_val < 0 else 0.0)
    flip_dist = (
        ((spot - _sf(gamma_flip_strike, spot)) / spot * 100.0) * (dir_sign if dir_sign != 0.0 else 1.0)
        if gamma_flip_strike is not None
        else 0.0
    )
    pcr_v = _sf(pcr_oi, 1.0)
    skew_v = _sf(iv_skew_25d, 0.0)
    vrp_v = _sf(vrp_pct, 0.0)
    ivp_v = _sf(iv_percentile, 50.0)

    headroom_pct = 2.0
    res_k = _sf(oi_resistance_strike, 0.0)
    sup_k = _sf(oi_support_strike, 0.0)
    if direction == "BULLISH" and res_k > 0.0:
        headroom_pct = (res_k - spot) / spot * 100.0
    elif direction == "BEARISH" and sup_k > 0.0:
        headroom_pct = (spot - sup_k) / spot * 100.0

    cat_u = (strategy_category or "BUYING").upper()
    cat_code = 2.0 if cat_u == "DEFINED_RISK_SELLING" else (1.0 if cat_u == "SCALPING" else 0.0)
    be_ratio = (
        _sf(breakeven_dist_pts, 0.0) / max(1.0, _sf(remaining_em_pts, 100.0))
        if (breakeven_dist_pts is not None and remaining_em_pts is not None)
        else 0.5
    )

    values = [
        mtf_signed,
        adx_v,
        adx_r,
        di_spread,
        rsi_v,
        macd_pct,
        vwap_dist_pct,
        float(vwap_cross_count_12),
        chop_v,
        bb_w,
        atr_pct,
        vol_r,
        of_v,
        gex_sign,
        flip_dist,
        pcr_v,
        skew_v,
        vrp_v,
        ivp_v,
        max(-5.0, min(10.0, headroom_pct)),
        float(max(0, _sf(dte_days, 2.0))),
        _sf(vix_level, 14.0),
        _sf(vix_change_pct, 0.0),
        _sf(breadth_score, 0.0) * (dir_sign if dir_sign != 0.0 else 1.0),
        cat_code,
        float(max(1, leg_count)),
        max(0.1, min(10.0, _sf(reward_to_risk, 1.5))),
        max(0.0, min(5.0, be_ratio)),
    ]
    feat_map = dict(zip(OPTIONS_FEATURE_NAMES, values, strict=True))
    return np.asarray(values, dtype=np.float64), feat_map


def extract_delivery_features_from_inputs(
    *,
    price: float,
    ema20: float,
    ema50: float,
    ema200: float,
    weekly_daily_mtf: float,
    rsi_14: float,
    adx_14: float | None,
    bb_width_pct: float | None,
    atr_14: float,
    volume_ratio: float,
    up_down_vol_ratio: float,
    delivery_pct: float,
    range_pos_20d: float,
    rs_vs_nifty_20d: float,
    roe_pct: float,
    debt_to_equity: float,
    eps_growth_pct: float,
    pe_vs_sector: float,
    horizon: str,
) -> tuple[np.ndarray, dict[str, float]]:
    """Build deterministic 18-feature vector for Equity Delivery ML ranker."""
    px = max(1.0, float(price))
    h_u = (horizon or "SWING").upper()
    h_code = 2.0 if h_u == "BREAKOUT_RADAR" else (1.0 if h_u == "POSITIONAL" else 0.0)
    values = [
        (px - float(ema20 or px)) / px * 100.0,
        (px - float(ema50 or px)) / px * 100.0,
        (px - float(ema200 or px)) / px * 100.0,
        float(weekly_daily_mtf),
        float(rsi_14),
        float(adx_14 if adx_14 is not None else 18.0),
        float(bb_width_pct if bb_width_pct is not None else 10.0),
        (float(atr_14) / px) * 100.0,
        float(volume_ratio),
        float(up_down_vol_ratio),
        float(delivery_pct),
        float(range_pos_20d),
        float(rs_vs_nifty_20d) * 100.0,
        float(roe_pct),
        float(debt_to_equity),
        float(eps_growth_pct),
        float(pe_vs_sector),
        h_code,
    ]
    return np.asarray(values, dtype=np.float64), dict(zip(DELIVERY_FEATURE_NAMES, values, strict=True))


def build_training_matrix_5m(
    df: pd.DataFrame,
    *,
    horizon_bars: int = 16,
    rr_target: float = 1.45,
    friction_pct: float = 0.0010,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Build strictly causal 5m intraday feature matrix + triple-barrier directional outcomes."""
    if len(df) < 80:
        return (
            np.empty((0, len(OPTIONS_FEATURE_NAMES))),
            np.empty((0,), dtype=int),
            np.empty((0,), dtype=float),
            np.empty((0,), dtype=float),
        )

    close = df["close"].astype(float)
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    vol = df["volume"].astype(float).clip(lower=1.0)
    ts = df["ts"].astype("int64")

    ema9 = close.ewm(span=9, adjust=False).mean()
    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rs = gain / loss.replace(0.0, np.nan)
    rsi14 = (100.0 - (100.0 / (1.0 + rs))).fillna(50.0)

    prev_c = close.shift(1).fillna(close)
    tr = pd.concat([(high - low), (high - prev_c).abs(), (low - prev_c).abs()], axis=1).max(axis=1)
    atr14 = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean().bfill()

    up_m = high.diff().fillna(0.0)
    dn_m = (-low.diff()).fillna(0.0)
    plus_dm = np.where((up_m > dn_m) & (up_m > 0), up_m, 0.0)
    minus_dm = np.where((dn_m > up_m) & (dn_m > 0), dn_m, 0.0)
    atr_safe = atr14.replace(0.0, np.nan)
    pdi = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=1.0 / 14.0, adjust=False).mean() / atr_safe
    mdi = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=1.0 / 14.0, adjust=False).mean() / atr_safe
    dx = 100.0 * (pdi - mdi).abs() / (pdi + mdi).replace(0.0, np.nan)
    adx14 = dx.ewm(alpha=1.0 / 14.0, adjust=False).mean().fillna(18.0)
    adx_slope = (adx14 - adx14.shift(3)).fillna(0.0)

    macd_line = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    macd_hist = macd_line - macd_line.ewm(span=9, adjust=False).mean()

    bb_std = close.rolling(20, min_periods=5).std().fillna(0.0)
    bb_width_pct = ((4.0 * bb_std) / close.replace(0.0, np.nan) * 100.0).fillna(1.5)

    vol_sma = vol.rolling(20, min_periods=5).mean().replace(0.0, 1.0)
    vol_ratio = (vol / vol_sma).fillna(1.0)

    # Rolling intraday VWAP proxy over 20-bar session window
    tp = (high + low + close) / 3.0
    vwap_20 = (tp * vol).rolling(20, min_periods=5).sum() / vol.rolling(20, min_periods=5).sum().replace(0.0, 1.0)
    above_vwap = (close > vwap_20).astype(int)
    vwap_cross = above_vwap.diff().abs().fillna(0.0).rolling(12, min_periods=1).sum()

    hi14 = high.rolling(14, min_periods=5).max()
    lo14 = low.rolling(14, min_periods=5).min()
    tr_sum14 = tr.rolling(14, min_periods=5).sum()
    rng14 = (hi14 - lo14).replace(0.0, np.nan)
    chop = (100.0 * np.log10((tr_sum14 / rng14).clip(lower=1.0)) / math.log10(14.0)).fillna(50.0)

    # Causal multi-timeframe alignment proxy (5m vs 15m/60m EMA equivalents)
    ema_15m = close.ewm(span=45, adjust=False).mean()
    ema_60m = close.ewm(span=180, adjust=False).mean()

    c_arr = close.to_numpy()
    h_arr = high.to_numpy()
    l_arr = low.to_numpy()
    a_arr = atr14.to_numpy()
    e9_arr = ema9.to_numpy()
    e20_arr = ema20.to_numpy()
    e50_arr = ema50.to_numpy()
    e15_arr = ema_15m.to_numpy()
    e60_arr = ema_60m.to_numpy()
    vw_arr = vwap_20.to_numpy()
    adx_arr = adx14.to_numpy()
    adxs_arr = adx_slope.to_numpy()
    pdi_arr = pdi.fillna(20.0).to_numpy()
    mdi_arr = mdi.fillna(20.0).to_numpy()
    rsi_arr = rsi14.to_numpy()
    mh_arr = macd_hist.to_numpy()
    vwc_arr = vwap_cross.to_numpy()
    chop_arr = chop.to_numpy()
    bbw_arr = bb_width_pct.to_numpy()
    vr_arr = vol_ratio.to_numpy()
    ts_arr = ts.to_numpy()

    rows_x: list[list[float]] = []
    rows_y: list[int] = []
    rows_ts: list[float] = []
    rows_ret: list[float] = []

    n = len(c_arr)
    for i in range(60, n - horizon_bars - 1):
        px = c_arr[i]
        atr_i = max(px * 0.0015, a_arr[i])
        if px <= 0 or atr_i <= 0:
            continue
        # Evaluate candidate directional bias cleanly from EMA9 vs EMA20 & VWAP
        if e9_arr[i] > e20_arr[i] and px >= vw_arr[i] * 0.998:
            dir_s = 1.0
        elif e9_arr[i] < e20_arr[i] and px <= vw_arr[i] * 1.002:
            dir_s = -1.0
        else:
            continue

        risk_pts = atr_i * 1.4
        tgt_pts = risk_pts * rr_target
        sl_lvl = px - (dir_s * risk_pts)
        tgt_lvl = px + (dir_s * tgt_pts)

        # Triple barrier forward simulation strictly for label generation
        outcome = 0
        realized_r = -1.0
        for j in range(i + 1, i + 1 + horizon_bars):
            if dir_s > 0:
                if l_arr[j] <= sl_lvl:
                    outcome = 0
                    realized_r = -1.0 - (friction_pct * px / risk_pts)
                    break
                if h_arr[j] >= tgt_lvl:
                    outcome = 1
                    realized_r = rr_target - (friction_pct * px / risk_pts)
                    break
            else:
                if h_arr[j] >= sl_lvl:
                    outcome = 0
                    realized_r = -1.0 - (friction_pct * px / risk_pts)
                    break
                if l_arr[j] <= tgt_lvl:
                    outcome = 1
                    realized_r = rr_target - (friction_pct * px / risk_pts)
                    break
        else:
            end_px = c_arr[i + horizon_bars]
            raw_r = ((end_px - px) * dir_s) / risk_pts - (friction_pct * px / risk_pts)
            outcome = 1 if raw_r > 0.2 else 0
            realized_r = max(-1.0, min(rr_target, raw_r))

        mtf_s = (
            (30.0 if (e9_arr[i] - e20_arr[i]) * dir_s > 0 else -30.0)
            + (35.0 if (px - e15_arr[i]) * dir_s > 0 else -35.0)
            + (35.0 if (px - e60_arr[i]) * dir_s > 0 else -35.0)
        )
        atr_pct = (atr_i / px) * 100.0
        vec = [
            mtf_s,
            float(adx_arr[i]),
            1.0 if adxs_arr[i] > 0 else (-1.0 if adxs_arr[i] < 0 else 0.0),
            float((pdi_arr[i] - mdi_arr[i]) * dir_s),
            float(rsi_arr[i]),
            float((mh_arr[i] / px * 100.0) * dir_s),
            float(((px - vw_arr[i]) / px * 100.0) * dir_s),
            float(vwc_arr[i]),
            float(chop_arr[i]),
            float(bbw_arr[i]),
            float(atr_pct),
            float(vr_arr[i]),
            0.0,
            -1.0 if adx_arr[i] >= 22.0 else 1.0,
            float(((px - e50_arr[i]) / px * 100.0) * dir_s),
            1.05 if dir_s > 0 else 0.92,
            0.0,
            -0.5 if atr_pct > 0.35 else 1.0,
            45.0,
            1.2,
            2.0,
            14.5,
            0.0,
            mtf_s * 0.4,
            0.0,
            2.0,
            rr_target,
            0.5,
        ]
        rows_x.append(vec)
        rows_y.append(outcome)
        rows_ts.append(float(ts_arr[i]))
        rows_ret.append(float(realized_r))

    if not rows_x:
        return (
            np.empty((0, len(OPTIONS_FEATURE_NAMES))),
            np.empty((0,), dtype=int),
            np.empty((0,), dtype=float),
            np.empty((0,), dtype=float),
        )
    return (
        np.asarray(rows_x, dtype=np.float64),
        np.asarray(rows_y, dtype=int),
        np.asarray(rows_ts, dtype=float),
        np.asarray(rows_ret, dtype=float),
    )


def build_training_matrix_daily(
    df: pd.DataFrame,
    *,
    horizon_days: int = 12,
    rr_target: float = 1.6,
    friction_pct: float = 0.0024,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Build strictly causal 1D Equity Delivery feature matrix + triple-barrier CNC outcomes."""
    if len(df) < 70:
        return (
            np.empty((0, len(DELIVERY_FEATURE_NAMES))),
            np.empty((0,), dtype=int),
            np.empty((0,), dtype=float),
            np.empty((0,), dtype=float),
        )

    close = df["close"].astype(float)
    open_p = df["open"].astype(float)
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    vol = df["volume"].astype(float).clip(lower=1.0)
    ts = df["ts"].astype("int64")

    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()
    ema200 = close.ewm(span=min(200, len(close)), adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rs = gain / loss.replace(0.0, np.nan)
    rsi14 = (100.0 - (100.0 / (1.0 + rs))).fillna(50.0)

    prev_c = close.shift(1).fillna(close)
    tr = pd.concat([(high - low), (high - prev_c).abs(), (low - prev_c).abs()], axis=1).max(axis=1)
    atr14 = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean().bfill()

    up_m = high.diff().fillna(0.0)
    dn_m = (-low.diff()).fillna(0.0)
    plus_dm = np.where((up_m > dn_m) & (up_m > 0), up_m, 0.0)
    minus_dm = np.where((dn_m > up_m) & (dn_m > 0), dn_m, 0.0)
    atr_safe = atr14.replace(0.0, np.nan)
    pdi = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=1.0 / 14.0, adjust=False).mean() / atr_safe
    mdi = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=1.0 / 14.0, adjust=False).mean() / atr_safe
    dx = 100.0 * (pdi - mdi).abs() / (pdi + mdi).replace(0.0, np.nan)
    adx14 = dx.ewm(alpha=1.0 / 14.0, adjust=False).mean().fillna(18.0)

    bb_std = close.rolling(20, min_periods=5).std().fillna(0.0)
    bb_width_pct = ((4.0 * bb_std) / close.replace(0.0, np.nan) * 100.0).fillna(8.0)

    vol_sma = vol.rolling(20, min_periods=5).mean().replace(0.0, 1.0)
    vol_ratio = (vol / vol_sma).fillna(1.0)

    up_v = (vol * (close >= open_p).astype(float)).rolling(15, min_periods=3).sum()
    dn_v = (vol * (close < open_p).astype(float)).rolling(15, min_periods=3).sum().replace(0.0, 1.0)
    up_dn_ratio = (up_v / dn_v).clip(upper=5.0).fillna(1.2)

    hi20 = high.rolling(20, min_periods=5).max()
    lo20 = low.rolling(20, min_periods=5).min()
    rng_pos = ((close - lo20) / (hi20 - lo20).replace(0.0, np.nan)).clip(0.0, 1.0).fillna(0.5)
    ret20 = ((close - close.shift(20)) / close.shift(20).replace(0.0, np.nan) * 100.0).fillna(0.0)

    c_arr = close.to_numpy()
    h_arr = high.to_numpy()
    l_arr = low.to_numpy()
    a_arr = atr14.to_numpy()
    e20_arr = ema20.to_numpy()
    e50_arr = ema50.to_numpy()
    e200_arr = ema200.to_numpy()
    rsi_arr = rsi14.to_numpy()
    adx_arr = adx14.to_numpy()
    bbw_arr = bb_width_pct.to_numpy()
    vr_arr = vol_ratio.to_numpy()
    udr_arr = up_dn_ratio.to_numpy()
    rp_arr = rng_pos.to_numpy()
    r20_arr = ret20.to_numpy()
    ts_arr = ts.to_numpy()

    rows_x: list[list[float]] = []
    rows_y: list[int] = []
    rows_ts: list[float] = []
    rows_ret: list[float] = []

    n = len(c_arr)
    for i in range(52, n - horizon_days - 1):
        px = c_arr[i]
        atr_i = max(px * 0.008, a_arr[i])
        if px <= 0 or atr_i <= 0:
            continue
        if px < e50_arr[i] * 0.96:
            continue

        risk_pts = atr_i * 1.8
        tgt_pts = risk_pts * rr_target
        sl_lvl = px - risk_pts
        tgt_lvl = px + tgt_pts

        outcome = 0
        realized_r = -1.0
        for j in range(i + 1, i + 1 + horizon_days):
            if l_arr[j] <= sl_lvl:
                outcome = 0
                realized_r = -1.0 - (friction_pct * px / risk_pts)
                break
            if h_arr[j] >= tgt_lvl:
                outcome = 1
                realized_r = rr_target - (friction_pct * px / risk_pts)
                break
        else:
            end_px = c_arr[i + horizon_days]
            raw_r = (end_px - px) / risk_pts - (friction_pct * px / risk_pts)
            outcome = 1 if raw_r > 0.25 else 0
            realized_r = max(-1.0, min(rr_target, raw_r))

        wk_mtf = 75.0 if px > e20_arr[i] > e50_arr[i] else (55.0 if px > e50_arr[i] else 35.0)
        est_del = min(78.0, 38.0 + udr_arr[i] * 12.0)
        vec = [
            float((px - e20_arr[i]) / px * 100.0),
            float((px - e50_arr[i]) / px * 100.0),
            float((px - e200_arr[i]) / px * 100.0),
            float(wk_mtf),
            float(rsi_arr[i]),
            float(adx_arr[i]),
            float(bbw_arr[i]),
            float((atr_i / px) * 100.0),
            float(vr_arr[i]),
            float(udr_arr[i]),
            float(est_del),
            float(rp_arr[i]),
            float(r20_arr[i]),
            18.0,
            0.3,
            18.0,
            0.95,
            0.0,
        ]
        rows_x.append(vec)
        rows_y.append(outcome)
        rows_ts.append(float(ts_arr[i]))
        rows_ret.append(float(realized_r))

    if not rows_x:
        return (
            np.empty((0, len(DELIVERY_FEATURE_NAMES))),
            np.empty((0,), dtype=int),
            np.empty((0,), dtype=float),
            np.empty((0,), dtype=float),
        )
    return (
        np.asarray(rows_x, dtype=np.float64),
        np.asarray(rows_y, dtype=int),
        np.asarray(rows_ts, dtype=float),
        np.asarray(rows_ret, dtype=float),
    )
