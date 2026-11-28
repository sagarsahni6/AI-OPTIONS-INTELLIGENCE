from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.indicators.engine import IndicatorBundle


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
) -> RegimeClassification:
    """Classify market regime deterministically from price/EMA/VWAP/ADX/ATR structure."""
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
    if atr_pct >= Decimal("0.90") or (hv_20_pct is not None and hv_20_pct >= Decimal("25.0")):
        vol_regime = "HIGH"
    elif atr_pct <= Decimal("0.20"):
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

    if adx >= Decimal("22"):
        evidence.append(f"ADX(14) confirms directional momentum ({adx})")
        if bullish_score > bearish_score:
            bullish_score += 20
        elif bearish_score > bullish_score:
            bearish_score += 20
    else:
        evidence.append(f"ADX(14) indicates weak/rangebound momentum ({adx})")

    net_strength = Decimal(str(max(bullish_score, bearish_score)))

    if vol_regime == "HIGH" and adx < Decimal("20"):
        regime = "HIGH_VOLATILITY"
        bias = "NEUTRAL"
        invalidations.append("ATR% drops below 0.70% or clear trend emerges")
    elif bullish_score >= 60 and bullish_score > bearish_score + 15:
        regime = "BULLISH_TREND"
        bias = "BULLISH"
        invalidations.append(f"Close drops below VWAP ({vwap}) or EMA20 ({ema20})")
    elif bearish_score >= 60 and bearish_score > bullish_score + 15:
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
