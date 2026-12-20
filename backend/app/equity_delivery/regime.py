"""Nifty regime gate for Equity Delivery: 50/200 DMA trend + breadth.

Downtrend regimes block or half-size new delivery longs — most delivery
losses come from buying dips in falling markets. Missing data is labelled
UNAVAILABLE and half-sizes (never silently treated as bullish).
"""

from __future__ import annotations

from dataclasses import dataclass

RISK_ON = "RISK_ON"
NEUTRAL = "NEUTRAL"
RISK_OFF = "RISK_OFF"
UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class RegimeDecision:
    state: str  # RISK_ON | NEUTRAL | RISK_OFF | UNAVAILABLE
    size_multiplier: float  # 1.0 | 0.5 | 0.0
    allows_new_longs: bool
    price: float | None
    sma_50: float | None
    sma_200: float | None
    breadth_score: float | None
    reasons: tuple[str, ...]
    data_status: str  # FULL | PARTIAL | UNAVAILABLE

    def to_dict(self) -> dict:
        return {
            "state": self.state,
            "size_multiplier": self.size_multiplier,
            "allows_new_longs": self.allows_new_longs,
            "price": self.price,
            "sma_50": self.sma_50,
            "sma_200": self.sma_200,
            "breadth_score": self.breadth_score,
            "reasons": list(self.reasons),
            "data_status": self.data_status,
        }


def _sma(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    window = values[-period:]
    return round(sum(window) / period, 2)


def compute_regime(
    nifty_closes: list[float],
    *,
    breadth_score: float | None = None,
) -> RegimeDecision:
    """Classify the delivery regime from Nifty closes and optional breadth.

    breadth_score: -100..+100 advance/decline breadth (market_pulse), or
    None when unavailable.
    """
    closes = [float(c) for c in nifty_closes if c and float(c) > 0]
    if len(closes) < 50:
        return RegimeDecision(
            state=UNAVAILABLE,
            size_multiplier=0.5,
            allows_new_longs=True,
            price=closes[-1] if closes else None,
            sma_50=None,
            sma_200=None,
            breadth_score=breadth_score,
            reasons=("NIFTY_HISTORY_INSUFFICIENT: fewer than 50 closes; half-size until data is available",),
            data_status="UNAVAILABLE",
        )

    price = closes[-1]
    sma50 = _sma(closes, 50)
    sma200 = _sma(closes, 200)
    reasons: list[str] = []
    data_status = "FULL" if sma200 is not None else "PARTIAL"

    above_50 = sma50 is not None and price > sma50
    above_200 = sma200 is not None and price > sma200
    golden = sma50 is not None and sma200 is not None and sma50 > sma200

    if sma200 is not None:
        reasons.append(
            f"NIFTY {price:.0f} vs 50DMA {sma50:.0f} / 200DMA {sma200:.0f}"
        )
    else:
        reasons.append(f"NIFTY {price:.0f} vs 50DMA {sma50:.0f}; 200DMA unavailable (partial history)")

    breadth_weak = breadth_score is not None and breadth_score < -25.0
    breadth_strong = breadth_score is not None and breadth_score > 25.0
    if breadth_score is not None:
        reasons.append(f"Breadth score {breadth_score:+.0f}")
    else:
        reasons.append("Breadth unavailable")

    # RISK_OFF: below both averages, or below 200DMA with weak breadth.
    if sma200 is not None and not above_200 and not above_50:
        reasons.append("Below 50DMA and 200DMA: downtrend — new delivery longs blocked")
        return RegimeDecision(
            state=RISK_OFF,
            size_multiplier=0.0,
            allows_new_longs=False,
            price=price,
            sma_50=sma50,
            sma_200=sma200,
            breadth_score=breadth_score,
            reasons=tuple(reasons),
            data_status=data_status,
        )
    if sma200 is not None and not above_200 and breadth_weak:
        reasons.append("Below 200DMA with weak breadth: new delivery longs blocked")
        return RegimeDecision(
            state=RISK_OFF,
            size_multiplier=0.0,
            allows_new_longs=False,
            price=price,
            sma_50=sma50,
            sma_200=sma200,
            breadth_score=breadth_score,
            reasons=tuple(reasons),
            data_status=data_status,
        )
    if sma200 is None and not above_50:
        reasons.append("Below 50DMA (200DMA unavailable): half-size only")
        return RegimeDecision(
            state=NEUTRAL,
            size_multiplier=0.5,
            allows_new_longs=True,
            price=price,
            sma_50=sma50,
            sma_200=sma200,
            breadth_score=breadth_score,
            reasons=tuple(reasons),
            data_status=data_status,
        )

    # RISK_ON: above 200DMA (or 50DMA when 200 unavailable) with structure.
    if above_50 and (above_200 or sma200 is None) and (golden or sma200 is None) and not breadth_weak:
        reasons.append("Uptrend structure intact: full size permitted")
        return RegimeDecision(
            state=RISK_ON,
            size_multiplier=1.0,
            allows_new_longs=True,
            price=price,
            sma_50=sma50,
            sma_200=sma200,
            breadth_score=breadth_score,
            reasons=tuple(reasons),
            data_status=data_status,
        )

    reasons.append("Mixed trend signals: half-size")
    if breadth_strong:
        reasons.append("Breadth supportive but trend structure incomplete")
    return RegimeDecision(
        state=NEUTRAL,
        size_multiplier=0.5,
        allows_new_longs=True,
        price=price,
        sma_50=sma50,
        sma_200=sma200,
        breadth_score=breadth_score,
        reasons=tuple(reasons),
        data_status=data_status,
    )
