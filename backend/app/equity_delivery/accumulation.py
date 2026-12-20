"""Delivery-accumulation signal: delivery % rising + price basing + volume
dry-up (institutional accumulation pattern), scored from real NSE bhavcopy
delivery history. Insufficient history -> UNAVAILABLE, never proxied.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

MIN_DELIVERY_POINTS = 12
ACCUMULATION_FLAG_SCORE = 60.0


@dataclass(frozen=True)
class AccumulationSignal:
    score: float | None  # 0-100, None when unavailable
    flag: bool
    delivery_trend_ratio: float | None  # last5 avg / prior avg delivery %
    base_width_pct: float | None
    volume_dryup_ratio: float | None
    data_status: str  # AVAILABLE | UNAVAILABLE
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "flag": self.flag,
            "delivery_trend_ratio": self.delivery_trend_ratio,
            "base_width_pct": self.base_width_pct,
            "volume_dryup_ratio": self.volume_dryup_ratio,
            "data_status": self.data_status,
            "reasons": list(self.reasons),
        }


def _avg(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def score_accumulation(
    delivery_series: list[dict[str, Any]],
    *,
    closes: list[float],
    volumes: list[float],
) -> AccumulationSignal:
    """delivery_series: chronological [{delivery_pct, delivery_qty}, ...]."""
    pcts = [
        float(p["delivery_pct"])
        for p in delivery_series
        if p.get("delivery_pct") is not None and float(p["delivery_pct"]) > 0
    ]
    if len(pcts) < MIN_DELIVERY_POINTS or len(closes) < 20:
        return AccumulationSignal(
            score=None,
            flag=False,
            delivery_trend_ratio=None,
            base_width_pct=None,
            volume_dryup_ratio=None,
            data_status="UNAVAILABLE",
            reasons=(
                f"Delivery history insufficient ({len(pcts)} points, need {MIN_DELIVERY_POINTS})",
            ),
        )

    recent = pcts[-5:]
    prior = pcts[-20:-5] if len(pcts) >= 20 else pcts[:-5]
    prior_avg = _avg(prior)
    trend_ratio = round(_avg(recent) / prior_avg, 3) if prior_avg > 0 else None

    window = closes[-20:]
    hi, lo = max(window), min(window)
    base_width = round(((hi - lo) / lo) * 100.0, 2) if lo > 0 else None
    price_pos = ((closes[-1] - lo) / (hi - lo)) if hi > lo else 0.5

    dryup_ratio: float | None = None
    if len(volumes) >= 20:
        recent_vol = _avg([float(v) for v in volumes[-5:]])
        prior_vol = _avg([float(v) for v in volumes[-20:-5]])
        dryup_ratio = round(recent_vol / prior_vol, 3) if prior_vol > 0 else None

    score = 30.0
    reasons: list[str] = []
    if trend_ratio is not None:
        if trend_ratio >= 1.25:
            score += 30.0
            reasons.append(f"Delivery % rising ({trend_ratio:.2f}x vs prior 15 sessions)")
        elif trend_ratio >= 1.10:
            score += 18.0
            reasons.append(f"Delivery % firming ({trend_ratio:.2f}x)")
        elif trend_ratio < 0.85:
            score -= 15.0
            reasons.append(f"Delivery % fading ({trend_ratio:.2f}x)")
    if base_width is not None:
        if base_width <= 12.0:
            score += 20.0
            reasons.append(f"Tight price base ({base_width:.1f}% 20-session range)")
        elif base_width <= 20.0:
            score += 10.0
            reasons.append(f"Moderate base ({base_width:.1f}% range)")
        elif base_width > 35.0:
            score -= 10.0
            reasons.append(f"Wide range ({base_width:.1f}%) — no base")
    if 0.35 <= price_pos <= 0.85:
        score += 10.0
        reasons.append("Price holding upper half of base")
    if dryup_ratio is not None:
        if dryup_ratio <= 0.8:
            score += 15.0
            reasons.append(f"Volume dry-up ({dryup_ratio:.2f}x) — supply exhaustion")
        elif dryup_ratio >= 1.6:
            score -= 5.0
            reasons.append(f"Volume climax ({dryup_ratio:.2f}x) — possible distribution")

    score = round(max(0.0, min(100.0, score)), 1)
    flag = score >= ACCUMULATION_FLAG_SCORE and (trend_ratio or 0) >= 1.10
    return AccumulationSignal(
        score=score,
        flag=flag,
        delivery_trend_ratio=trend_ratio,
        base_width_pct=base_width,
        volume_dryup_ratio=dryup_ratio,
        data_status="AVAILABLE",
        reasons=tuple(reasons),
    )
