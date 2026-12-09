from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal

from app.indicators.engine import IndicatorBundle
from app.volatility.metrics import bars_per_day


@dataclass(slots=True)
class RegimeClassification:
    regime: str  # BULLISH_TREND, BEARISH_TREND, SIDEWAYS_RANGE, HIGH_VOLATILITY, INSUFFICIENT_DATA
    bias: str  # BULLISH, BEARISH, NEUTRAL
    trend_strength: Decimal  # 0..100
    volatility_regime: str  # LOW, NORMAL, HIGH
    supporting_evidence: list[str]
    invalidating_conditions: list[str]


def classify_market_regime(
    indicators: IndicatorBundle,
    *,
    hv_20_pct: Decimal | None = None,
    higher_tf_indicators: IndicatorBundle | None = None,
    secondary_htf_indicators: IndicatorBundle | None = None,
    atm_iv_pct: Decimal | None = None,
    dte_days: int | None = None,
) -> RegimeClassification:
    """Classify market regime deterministically from price/EMA/VWAP/ADX/ATR + optional MTF confluence."""
    if (
        indicators.candle_count < 20
        or indicators.latest_close is None
        or indicators.ema_9 is None
        or indicators.ema_20 is None
        or indicators.vwap is None
    ):
        return RegimeClassification(
            regime="INSUFFICIENT_DATA",
            bias="NEUTRAL",
            trend_strength=Decimal("0.00"),
            volatility_regime="UNKNOWN",
            supporting_evidence=["Fewer than 20 candles available for regime detection"],
            invalidating_conditions=["Wait for minimum 20 validated bars"],
        )

    close = indicators.latest_close
    ema9 = indicators.ema_9
    ema20 = indicators.ema_20
    vwap = indicators.vwap
    rsi = indicators.rsi_14 or Decimal("50.0")
    adx = indicators.adx_14 or Decimal("15.0")
    atr = indicators.atr_14 or Decimal("0.0")

    atr_pct = (atr / close * Decimal("100")) if close > Decimal("0") else Decimal("0")
    daily_scale = Decimal(str(round(math.sqrt(bars_per_day(indicators.timeframe)), 4)))
    eq_daily_atr_pct = atr_pct * daily_scale
    if eq_daily_atr_pct >= Decimal("1.80") or (hv_20_pct is not None and hv_20_pct >= Decimal("25.0")):
        vol_regime = "HIGH"
    elif eq_daily_atr_pct <= Decimal("0.55") and (hv_20_pct is None or hv_20_pct <= Decimal("11.0")):
        vol_regime = "LOW"
    else:
        vol_regime = "NORMAL"

    evidence: list[str] = []
    invalidations: list[str] = []

    bullish_score = 0
    bearish_score = 0

    if close > vwap:
        bullish_score += 25
        evidence.append(f"Spot ({close}) above session VWAP ({vwap})")
    elif close < vwap:
        bearish_score += 25
        evidence.append(f"Spot ({close}) below session VWAP ({vwap})")

    if ema9 > ema20:
        bullish_score += 25
        evidence.append(f"EMA9 ({ema9}) > EMA20 ({ema20})")
    elif ema9 < ema20:
        bearish_score += 25
        evidence.append(f"EMA9 ({ema9}) < EMA20 ({ema20})")

    if indicators.ema_50 is not None:
        if ema20 > indicators.ema_50:
            bullish_score += 15
            evidence.append(f"EMA20 ({ema20}) > EMA50 ({indicators.ema_50})")
        elif ema20 < indicators.ema_50:
            bearish_score += 15
            evidence.append(f"EMA20 ({ema20}) < EMA50 ({indicators.ema_50})")

    if rsi >= Decimal("55"):
        bullish_score += 15
        evidence.append(f"RSI(14) bullish at {rsi}")
    elif rsi <= Decimal("45"):
        bearish_score += 15
        evidence.append(f"RSI(14) bearish at {rsi}")

    if indicators.supertrend_direction == "BULLISH":
        bullish_score += 10
        evidence.append(f"Supertrend bullish above {indicators.supertrend}")
    elif indicators.supertrend_direction == "BEARISH":
        bearish_score += 10
        evidence.append(f"Supertrend bearish below {indicators.supertrend}")

    orb_status = indicators.orb.get("status")
    if orb_status == "ORB_BULLISH":
        bullish_score += 10
        evidence.append(f"ORB breakout above {indicators.orb.get('orb_high')}")
    elif orb_status == "ORB_BEARISH":
        bearish_score += 10
        evidence.append(f"ORB breakdown below {indicators.orb.get('orb_low')}")

    plus_di = indicators.plus_di_14
    minus_di = indicators.minus_di_14
    if adx >= Decimal("22"):
        evidence.append(f"ADX(14) confirms directional momentum ({adx})")
        if plus_di is not None and minus_di is not None:
            if plus_di > minus_di and bullish_score >= bearish_score:
                bullish_score += 20
                evidence.append(f"+DI ({plus_di}) > -DI ({minus_di})")
            elif minus_di > plus_di and bearish_score >= bullish_score:
                bearish_score += 20
                evidence.append(f"-DI ({minus_di}) > +DI ({plus_di})")
        elif bullish_score > bearish_score:
            bullish_score += 20
        elif bearish_score > bullish_score:
            bearish_score += 20
    else:
        evidence.append(f"ADX(14) indicates weak/rangebound momentum ({adx})")

    # Multi-timeframe confluence check (e.g., 15m and 60m higher timeframe alignment)
    htf_bull_conflicts = 0
    htf_bear_conflicts = 0
    for htf_ind, htf_bonus in ((higher_tf_indicators, 15), (secondary_htf_indicators, 10)):
        if (
            htf_ind is not None
            and htf_ind.candle_count >= 20
            and htf_ind.ema_9 is not None
            and htf_ind.ema_20 is not None
            and htf_ind.latest_close is not None
        ):
            htf_bull = htf_ind.ema_9 > htf_ind.ema_20 and (htf_ind.vwap is None or htf_ind.latest_close >= htf_ind.vwap)
            htf_bear = htf_ind.ema_9 < htf_ind.ema_20 and (htf_ind.vwap is None or htf_ind.latest_close <= htf_ind.vwap)
            if htf_bull:
                if bullish_score > bearish_score:
                    bullish_score += htf_bonus
                    evidence.append(f"MTF confluence aligned BULLISH ({htf_ind.timeframe})")
                elif bearish_score > bullish_score:
                    bearish_score = max(0, bearish_score - htf_bonus)
                    htf_bear_conflicts += 1
                    invalidations.append(f"Counter-trend vs bullish {htf_ind.timeframe} structure")
            elif htf_bear:
                if bearish_score > bullish_score:
                    bearish_score += htf_bonus
                    evidence.append(f"MTF confluence aligned BEARISH ({htf_ind.timeframe})")
                elif bullish_score > bearish_score:
                    bullish_score = max(0, bullish_score - htf_bonus)
                    htf_bull_conflicts += 1
                    invalidations.append(f"Counter-trend vs bearish {htf_ind.timeframe} structure")

    if atm_iv_pct is not None and hv_20_pct is not None:
        spread = atm_iv_pct - hv_20_pct
        evidence.append(f"IV-HV spread at {spread:+.2f}% (IV={atm_iv_pct}%, HV20={hv_20_pct}%)")

    if dte_days == 0:
        invalidations.append("0-DTE expiry session: heightened gamma & pinning risk")

    vwap_whips = getattr(indicators, "vwap_cross_count_12", 0) or 0
    chop_idx = getattr(indicators, "choppiness_index", None)
    is_vwap_whip = vwap_whips >= 3 and adx < Decimal("24")
    is_high_chop = chop_idx is not None and chop_idx >= Decimal("61.8") and adx < Decimal("22")
    if is_vwap_whip:
        evidence.append(f"VWAP whipsaw detected ({vwap_whips} crosses in 12 bars)")
    if is_high_chop and chop_idx is not None:
        evidence.append(f"Choppiness Index elevated ({chop_idx} >= 61.8)")

    net_strength = Decimal(str(max(bullish_score, bearish_score)))

    di_bull_ok = plus_di is None or minus_di is None or plus_di >= minus_di
    di_bear_ok = plus_di is None or minus_di is None or minus_di >= plus_di
    mtf_bull_ok = htf_bull_conflicts < 2 or (adx >= Decimal("26") and indicators.adx_rising is True)
    mtf_bear_ok = htf_bear_conflicts < 2 or (adx >= Decimal("26") and indicators.adx_rising is True)

    if vol_regime == "HIGH" and adx < Decimal("20"):
        regime = "HIGH_VOLATILITY"
        bias = "NEUTRAL"
        invalidations.append("ATR% drops below 0.70% or clear trend emerges")
    elif is_vwap_whip or is_high_chop:
        regime = "SIDEWAYS_RANGE"
        bias = "NEUTRAL"
        invalidations.append("Break cleanly away from VWAP with ADX >= 24 and directional OI support")
    elif (
        bullish_score >= 60
        and bullish_score > bearish_score + 15
        and (adx >= Decimal("18") or bullish_score >= 75)
        and di_bull_ok
        and mtf_bull_ok
    ):
        regime = "BULLISH_TREND"
        bias = "BULLISH"
        invalidations.append(f"Close drops below VWAP ({vwap}) or EMA20 ({ema20})")
    elif (
        bearish_score >= 60
        and bearish_score > bullish_score + 15
        and (adx >= Decimal("18") or bearish_score >= 75)
        and di_bear_ok
        and mtf_bear_ok
    ):
        regime = "BEARISH_TREND"
        bias = "BEARISH"
        invalidations.append(f"Close reclaims VWAP ({vwap}) and EMA20 ({ema20})")
    else:
        regime = "SIDEWAYS_RANGE"
        bias = "NEUTRAL"
        invalidations.append("Breakout above resistance or below support with volume expansion")

    return RegimeClassification(
        regime=regime,
        bias=bias,
        trend_strength=min(Decimal("100.00"), net_strength),
        volatility_regime=vol_regime,
        supporting_evidence=evidence,
        invalidating_conditions=invalidations,
    )
