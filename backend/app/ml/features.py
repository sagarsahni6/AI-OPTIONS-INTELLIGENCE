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


def _leg_float(leg: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = leg.get(key)
        if value is not None and value != "":
            parsed = _sf(value, float("nan"))
            if math.isfinite(parsed):
                return parsed
    return None


def compute_chain_feature_context(chain_payload: dict[str, Any] | None, *, spot_price: float) -> dict[str, Any]:
    """Derive real chain features (GEX/flip/PCR/skew/walls) from recorded strikes.

    Used by both serving (when a chain payload is supplied) and training (over
    recorded OptionChainSnapshot payloads) so the two paths cannot drift.
    """
    payload = chain_payload or {}
    spot = max(1.0, float(spot_price or 1.0))
    strikes = payload.get("strikes") or []
    total_gex = _sf(payload.get("total_net_gex"), float("nan")) if payload.get("total_net_gex") is not None else None
    strike_gex: list[tuple[float, float]] = []
    call_oi_total = 0.0
    put_oi_total = 0.0
    call_walls: list[tuple[float, float]] = []
    put_walls: list[tuple[float, float]] = []
    call_25: list[tuple[float, float]] = []
    put_25: list[tuple[float, float]] = []
    bid_qty_total = 0.0
    ask_qty_total = 0.0
    atm_iv = _sf(payload.get("atm_iv"), float("nan")) if payload.get("atm_iv") is not None else None

    for row in strikes:
        if not isinstance(row, dict):
            continue
        strike = _sf(row.get("strike_price") if row.get("strike_price") is not None else row.get("strike"), 0.0)
        if strike <= 0:
            continue
        row_gex = _sf(row.get("net_gex"), float("nan")) if row.get("net_gex") is not None else None
        leg_gex_sum = 0.0
        has_leg_gex = False
        for opt_type in ("CE", "PE"):
            leg = row.get(opt_type) or row.get(opt_type.lower())
            if not isinstance(leg, dict):
                continue
            oi = _leg_float(leg, "open_interest", "oi") or 0.0
            if opt_type == "CE":
                call_oi_total += oi
                if oi > 0:
                    call_walls.append((oi, strike))
            else:
                put_oi_total += oi
                if oi > 0:
                    put_walls.append((oi, strike))
            bid_qty_total += _leg_float(leg, "bid_qty", "bid_quantity") or 0.0
            ask_qty_total += _leg_float(leg, "ask_qty", "ask_quantity") or 0.0
            leg_gex = _leg_float(leg, "gex")
            if leg_gex is None:
                gamma = _leg_float(leg, "gamma")
                lot_size = _leg_float(leg, "lot_size") or 1.0
                if gamma is not None and oi > 0:
                    leg_gex = gamma * oi * lot_size * spot * spot * 0.01
                    if opt_type == "PE":
                        leg_gex = -leg_gex
            if leg_gex is not None:
                leg_gex_sum += leg_gex
                has_leg_gex = True
            delta = _leg_float(leg, "delta")
            iv = _leg_float(leg, "iv", "implied_volatility")
            if delta is not None and iv is not None:
                if opt_type == "CE" and 0.05 < delta < 0.90:
                    call_25.append((abs(delta - 0.25), iv))
                elif opt_type == "PE" and -0.90 < delta < -0.05:
                    put_25.append((abs(abs(delta) - 0.25), iv))
            if atm_iv is None and abs(strike - spot) <= max(1.0, spot * 0.002) and iv is not None:
                atm_iv = iv
        strike_gex.append((strike, row_gex if row_gex is not None else (leg_gex_sum if has_leg_gex else 0.0)))

    if total_gex is None and strike_gex:
        total_gex = sum(g for _k, g in strike_gex)
    gamma_flip = (
        _sf(payload.get("gamma_flip_strike"), float("nan"))
        if payload.get("gamma_flip_strike") is not None
        else None
    )
    if gamma_flip is None and len(strike_gex) >= 2:
        ordered = sorted(strike_gex)
        best: tuple[float, float] | None = None
        for (k1, g1), (k2, g2) in zip(ordered, ordered[1:], strict=False):
            if (g1 <= 0 <= g2) or (g1 >= 0 >= g2):
                mid = (k1 + k2) / 2.0
                dist = abs(mid - spot)
                if best is None or dist < best[0]:
                    best = (dist, mid)
        gamma_flip = best[1] if best else None

    pcr_oi = _sf(payload.get("pcr_oi"), float("nan")) if payload.get("pcr_oi") is not None else None
    if pcr_oi is None and call_oi_total > 0:
        pcr_oi = put_oi_total / call_oi_total
    skew = _sf(payload.get("iv_skew_25d"), float("nan")) if payload.get("iv_skew_25d") is not None else None
    if skew is None and call_25 and put_25:
        skew = min(put_25)[1] - min(call_25)[1]

    resistance = (
        _sf(payload.get("oi_resistance_strike"), float("nan"))
        if payload.get("oi_resistance_strike") is not None
        else None
    )
    if resistance is None and call_walls:
        above = [(oi, k) for oi, k in call_walls if k > spot]
        resistance = max(above)[1] if above else max(call_walls)[1]
    support = (
        _sf(payload.get("oi_support_strike"), float("nan"))
        if payload.get("oi_support_strike") is not None
        else None
    )
    if support is None and put_walls:
        below = [(oi, k) for oi, k in put_walls if k < spot]
        support = max(below)[1] if below else max(put_walls)[1]

    order_flow_ratio = (bid_qty_total / ask_qty_total) if ask_qty_total > 0 and bid_qty_total > 0 else None
    return {
        "total_net_gex": total_gex,
        "gamma_flip_strike": gamma_flip,
        "pcr_oi": pcr_oi,
        "iv_skew_25d": skew,
        "oi_resistance_strike": resistance,
        "oi_support_strike": support,
        "atm_iv_pct": atm_iv,
        "order_flow_ratio": order_flow_ratio,
    }


def build_options_feature_vector(context: dict[str, Any]) -> tuple[np.ndarray, dict[str, float]]:
    """Single shared 28-feature builder for serving and recorded-chain training."""
    ctx = dict(context)
    spot = max(1.0, _sf(ctx.get("spot_price"), 1.0))
    chain_payload = ctx.get("chain_payload") if isinstance(ctx.get("chain_payload"), dict) else None
    if chain_payload is not None:
        chain_ctx = compute_chain_feature_context(chain_payload, spot_price=spot)
        for key, value in chain_ctx.items():
            if ctx.get(key) is None and value is not None:
                ctx[key] = value
        if ctx.get("vrp_pct") is None and ctx.get("atm_iv_pct") is not None and ctx.get("hv_pct") is not None:
            ctx["vrp_pct"] = _sf(ctx.get("atm_iv_pct")) - _sf(ctx.get("hv_pct"))

    direction = str(ctx.get("direction") or "NEUTRAL").upper()
    dir_sign = 1.0 if direction == "BULLISH" else (-1.0 if direction == "BEARISH" else 0.0)
    sign = dir_sign if dir_sign != 0.0 else 1.0
    mtf_signed = _sf(ctx.get("mtf_alignment_score"), 0.0) * sign
    adx_v = _sf(ctx.get("adx_14"), 18.0)
    adx_rising = ctx.get("adx_rising")
    adx_r = 1.0 if adx_rising is True else (-1.0 if adx_rising is False else 0.0)
    di_spread = (_sf(ctx.get("plus_di"), 20.0) - _sf(ctx.get("minus_di"), 20.0)) * sign
    rsi_v = _sf(ctx.get("rsi_14"), 50.0)
    macd_pct = (_sf(ctx.get("macd_histogram"), 0.0) / spot * 100.0) * sign
    vwap_v = _sf(ctx.get("vwap"), spot)
    vwap_dist_pct = ((spot - vwap_v) / spot * 100.0) * sign
    chop_v = _sf(ctx.get("choppiness_index"), 50.0)
    bb_w = _sf(ctx.get("bb_width_pct"), 1.5)
    atr_pct = (_sf(ctx.get("atr_14"), spot * 0.004) / spot) * 100.0
    vol_r = _sf(ctx.get("volume_ratio"), 1.0)
    of_v = _sf(ctx.get("order_flow_ratio"), 0.0) * sign

    gex_val = _sf(ctx.get("total_net_gex"), 0.0)
    gex_sign = 1.0 if gex_val > 0 else (-1.0 if gex_val < 0 else 0.0)
    flip_raw = ctx.get("gamma_flip_strike")
    flip_dist = (((spot - _sf(flip_raw, spot)) / spot * 100.0) * sign) if flip_raw is not None else 0.0
    pcr_v = _sf(ctx.get("pcr_oi"), 1.0)
    skew_v = _sf(ctx.get("iv_skew_25d"), 0.0)
    vrp_v = _sf(ctx.get("vrp_pct"), 0.0)
    ivp_v = _sf(ctx.get("iv_percentile"), 50.0)

    headroom_pct = 2.0
    res_k = _sf(ctx.get("oi_resistance_strike"), 0.0)
    sup_k = _sf(ctx.get("oi_support_strike"), 0.0)
    if direction == "BULLISH" and res_k > 0.0:
        headroom_pct = (res_k - spot) / spot * 100.0
    elif direction == "BEARISH" and sup_k > 0.0:
        headroom_pct = (spot - sup_k) / spot * 100.0
    elif direction == "NEUTRAL" and res_k > 0.0 and sup_k > 0.0:
        headroom_pct = min((res_k - spot) / spot * 100.0, (spot - sup_k) / spot * 100.0)

    cat_u = str(ctx.get("strategy_category") or "BUYING").upper()
    cat_code = 2.0 if cat_u == "DEFINED_RISK_SELLING" else (1.0 if cat_u == "SCALPING" else 0.0)
    be_raw = ctx.get("breakeven_dist_pts")
    em_raw = ctx.get("remaining_em_pts")
    be_ratio = (
        _sf(be_raw, 0.0) / max(1.0, _sf(em_raw, 100.0)) if (be_raw is not None and em_raw is not None) else 0.5
    )

    values = [
        mtf_signed,
        adx_v,
        adx_r,
        di_spread,
        rsi_v,
        macd_pct,
        vwap_dist_pct,
        float(_sf(ctx.get("vwap_cross_count_12"), 0.0)),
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
        float(max(0, _sf(ctx.get("dte_days"), 2.0))),
        _sf(ctx.get("vix_level"), 14.0),
        _sf(ctx.get("vix_change_pct"), 0.0),
        _sf(ctx.get("breadth_score"), 0.0) * sign,
        cat_code,
        float(max(1, int(_sf(ctx.get("leg_count"), 1.0)))),
        max(0.1, min(10.0, _sf(ctx.get("reward_to_risk"), 1.5))),
        max(0.0, min(5.0, be_ratio)),
    ]
    feat_map = dict(zip(OPTIONS_FEATURE_NAMES, values, strict=True))
    return np.asarray(values, dtype=np.float64), feat_map


def build_indicator_context_from_ohlcv(df: pd.DataFrame, *, as_of_epoch: float) -> dict[str, Any]:
    """Causal indicator context at a timestamp from 5m OHLCV candles.

    Returns only values computable from candles at or before ``as_of_epoch``;
    missing values stay ``None`` for the shared builder's neutral imputation.
    """
    empty: dict[str, Any] = {
        "mtf_alignment_score": None,
        "adx_14": None,
        "adx_rising": None,
        "plus_di": None,
        "minus_di": None,
        "rsi_14": None,
        "macd_histogram": None,
        "vwap": None,
        "vwap_cross_count_12": 0,
        "choppiness_index": None,
        "bb_width_pct": None,
        "atr_14": None,
        "volume_ratio": None,
    }
    if df is None or len(df) == 0 or "ts" not in df.columns:
        return empty
    frame = df[df["ts"].astype(float) <= float(as_of_epoch)].copy()
    if len(frame) < 20:
        return empty
    close = frame["close"].astype(float)
    high = frame["high"].astype(float)
    low = frame["low"].astype(float)
    vol = frame["volume"].astype(float).clip(lower=1.0) if "volume" in frame else pd.Series(1.0, index=frame.index)

    ema9 = close.ewm(span=9, adjust=False).mean()
    ema20 = close.ewm(span=20, adjust=False).mean()
    ema45 = close.ewm(span=45, adjust=False).mean()
    ema180 = close.ewm(span=min(180, len(close)), adjust=False).mean()
    delta = close.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rsi14 = (100.0 - (100.0 / (1.0 + gain / loss.replace(0.0, np.nan)))).fillna(50.0)
    prev_c = close.shift(1).fillna(close)
    tr = pd.concat([(high - low), (high - prev_c).abs(), (low - prev_c).abs()], axis=1).max(axis=1)
    atr14 = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean().bfill()
    up_m = high.diff().fillna(0.0)
    dn_m = (-low.diff()).fillna(0.0)
    plus_dm = np.where((up_m > dn_m) & (up_m > 0), up_m, 0.0)
    minus_dm = np.where((dn_m > up_m) & (dn_m > 0), dn_m, 0.0)
    atr_safe = atr14.replace(0.0, np.nan)
    pdi = 100.0 * pd.Series(plus_dm, index=frame.index).ewm(alpha=1.0 / 14.0, adjust=False).mean() / atr_safe
    mdi = 100.0 * pd.Series(minus_dm, index=frame.index).ewm(alpha=1.0 / 14.0, adjust=False).mean() / atr_safe
    dx = 100.0 * (pdi - mdi).abs() / (pdi + mdi).replace(0.0, np.nan)
    adx14 = dx.ewm(alpha=1.0 / 14.0, adjust=False).mean().fillna(18.0)
    macd_hist = (close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean())
    macd_hist = macd_hist - macd_hist.ewm(span=9, adjust=False).mean()
    bb_width = (
        (4.0 * close.rolling(20, min_periods=5).std().fillna(0.0))
        / close.replace(0.0, np.nan)
        * 100.0
    ).fillna(1.5)
    vol_ratio = (vol / vol.rolling(20, min_periods=5).mean().replace(0.0, 1.0)).fillna(1.0)
    tp = (high + low + close) / 3.0
    vwap20 = (tp * vol).rolling(20, min_periods=5).sum() / vol.rolling(20, min_periods=5).sum().replace(0.0, 1.0)
    vwap_cross = (close > vwap20).astype(int).diff().abs().fillna(0.0).rolling(12, min_periods=1).sum()
    hi14 = high.rolling(14, min_periods=5).max()
    lo14 = low.rolling(14, min_periods=5).min()
    chop_ratio = (tr.rolling(14, min_periods=5).sum() / (hi14 - lo14).replace(0.0, np.nan)).clip(lower=1.0)
    chop = (100.0 * np.log10(chop_ratio) / math.log10(14.0)).fillna(50.0)

    px = float(close.iloc[-1])
    mtf = (
        (30.0 if float(ema9.iloc[-1]) > float(ema20.iloc[-1]) else -30.0)
        + (35.0 if px > float(ema45.iloc[-1]) else -35.0)
        + (35.0 if px > float(ema180.iloc[-1]) else -35.0)
    )
    return {
        "mtf_alignment_score": mtf,
        "adx_14": float(adx14.iloc[-1]),
        "adx_rising": bool(float(adx14.iloc[-1]) > float(adx14.iloc[-4])) if len(adx14) >= 4 else None,
        "plus_di": float(pdi.fillna(20.0).iloc[-1]),
        "minus_di": float(mdi.fillna(20.0).iloc[-1]),
        "rsi_14": float(rsi14.iloc[-1]),
        "macd_histogram": float(macd_hist.iloc[-1]),
        "vwap": float(vwap20.iloc[-1]) if math.isfinite(float(vwap20.iloc[-1])) else px,
        "vwap_cross_count_12": int(float(vwap_cross.iloc[-1])),
        "choppiness_index": float(chop.iloc[-1]),
        "bb_width_pct": float(bb_width.iloc[-1]),
        "atr_14": float(atr14.iloc[-1]),
        "volume_ratio": float(vol_ratio.iloc[-1]),
    }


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
    """Build deterministic 28-feature vector via the shared serving/training builder."""
    return build_options_feature_vector(
        {
            "spot_price": spot_price,
            "direction": direction,
            "strategy_category": strategy_category,
            "leg_count": leg_count,
            "reward_to_risk": reward_to_risk,
            "mtf_alignment_score": mtf_alignment_score,
            "adx_14": adx_14,
            "adx_rising": adx_rising,
            "plus_di": plus_di,
            "minus_di": minus_di,
            "rsi_14": rsi_14,
            "macd_histogram": macd_histogram,
            "vwap": vwap,
            "vwap_cross_count_12": vwap_cross_count_12,
            "choppiness_index": choppiness_index,
            "bb_width_pct": bb_width_pct,
            "atr_14": atr_14,
            "volume_ratio": volume_ratio,
            "order_flow_ratio": order_flow_ratio,
            "total_net_gex": total_net_gex,
            "gamma_flip_strike": gamma_flip_strike,
            "pcr_oi": pcr_oi,
            "iv_skew_25d": iv_skew_25d,
            "vrp_pct": vrp_pct,
            "iv_percentile": iv_percentile,
            "oi_resistance_strike": oi_resistance_strike,
            "oi_support_strike": oi_support_strike,
            "dte_days": dte_days,
            "vix_level": vix_level,
            "vix_change_pct": vix_change_pct,
            "breadth_score": breadth_score,
            "breakeven_dist_pts": breakeven_dist_pts,
            "remaining_em_pts": remaining_em_pts,
        }
    )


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
    """Deprecated: options training requires recorded chain payloads.

    A candle-only matrix cannot supply real GEX/PCR/VRP/IVP/wall features, so
    this returns an empty matrix instead of fabricating proxy features. Use
    ``build_option_chain_outcome_dataset`` with ``build_options_feature_vector``.
    """
    del df, horizon_bars, rr_target, friction_pct
    return (
        np.empty((0, len(OPTIONS_FEATURE_NAMES))),
        np.empty((0,), dtype=int),
        np.empty((0,), dtype=float),
        np.empty((0,), dtype=float),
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
        # Candle history has no delivery-% or fundamentals; use neutral missing
        # imputations through the shared serving builder rather than inventing
        # company fundamentals. Delivery artifacts stay shadow-only until
        # retrained with recorded fundamentals.
        vec_arr, _feat = extract_delivery_features_from_inputs(
            price=float(px),
            ema20=float(e20_arr[i]),
            ema50=float(e50_arr[i]),
            ema200=float(e200_arr[i]),
            weekly_daily_mtf=float(wk_mtf),
            rsi_14=float(rsi_arr[i]),
            adx_14=float(adx_arr[i]),
            bb_width_pct=float(bbw_arr[i]),
            atr_14=float(atr_i),
            volume_ratio=float(vr_arr[i]),
            up_down_vol_ratio=float(udr_arr[i]),
            delivery_pct=50.0,
            range_pos_20d=float(rp_arr[i]),
            rs_vs_nifty_20d=float(r20_arr[i] / 100.0),
            roe_pct=0.0,
            debt_to_equity=0.0,
            eps_growth_pct=0.0,
            pe_vs_sector=1.0,
            horizon="SWING",
        )
        rows_x.append([float(v) for v in vec_arr])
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
