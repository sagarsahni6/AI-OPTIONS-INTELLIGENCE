"""Factor precision ledger for Equity Delivery (Layer 2 calibration).

Each ensemble factor earns its weight from measured outcomes: closed paper
trades record the factor scores at entry and the realized R multiple.
Precision = win rate in the factor's high buckets vs the base rate, shrunk
toward the prior with pseudo-counts so small samples cannot swing weights.
Below MIN_SAMPLES outcomes a factor keeps its base weight (flagged).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

FACTORS = ("technical", "volume_delivery", "sector_regime", "fundamental", "news_sentiment")
MIN_SAMPLES = 30
PRIOR_PSEUDO_COUNT = 20.0
MIN_WEIGHT_MULT = 0.5
MAX_WEIGHT_MULT = 1.5


def bucket_for_score(score: float) -> str:
    if score >= 80.0:
        return "VERY_HIGH"
    if score >= 65.0:
        return "HIGH"
    if score >= 45.0:
        return "MID"
    return "LOW"


@dataclass(frozen=True)
class FactorOutcome:
    factor: str
    score: float
    r_multiple: float
    won: bool


@dataclass(frozen=True)
class FactorPrecision:
    factor: str
    samples: int
    high_bucket_samples: int
    high_bucket_precision: float | None  # shrunk win rate in HIGH+ buckets
    base_rate: float | None
    weight_multiplier: float
    evidence_status: str  # PROVEN | INSUFFICIENT

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor": self.factor,
            "samples": self.samples,
            "high_bucket_samples": self.high_bucket_samples,
            "high_bucket_precision": self.high_bucket_precision,
            "base_rate": self.base_rate,
            "weight_multiplier": self.weight_multiplier,
            "evidence_status": self.evidence_status,
        }


def compute_factor_precision(outcomes: list[FactorOutcome]) -> dict[str, FactorPrecision]:
    """Precision per factor from closed-trade outcomes."""
    result: dict[str, FactorPrecision] = {}
    for factor in FACTORS:
        rows = [o for o in outcomes if o.factor == factor]
        n = len(rows)
        if n == 0:
            result[factor] = FactorPrecision(factor, 0, 0, None, None, 1.0, "INSUFFICIENT")
            continue
        base_rate = sum(1 for o in rows if o.won) / n
        high = [o for o in rows if bucket_for_score(o.score) in {"HIGH", "VERY_HIGH"}]
        high_n = len(high)
        if n < MIN_SAMPLES or high_n < 10:
            result[factor] = FactorPrecision(
                factor, n, high_n, None, round(base_rate, 4), 1.0, "INSUFFICIENT"
            )
            continue
        high_wins = sum(1 for o in high if o.won)
        shrunk = (high_wins + PRIOR_PSEUDO_COUNT * base_rate) / (high_n + PRIOR_PSEUDO_COUNT)
        ratio = shrunk / base_rate if base_rate > 0 else 1.0
        # mult = 1.0 when ratio == 1.0 (factor adds nothing); >1 when the
        # factor's high bucket beats the base rate, <1 when it underperforms.
        mult = max(MIN_WEIGHT_MULT, min(MAX_WEIGHT_MULT, 0.4 + 0.6 * ratio))
        result[factor] = FactorPrecision(
            factor=factor,
            samples=n,
            high_bucket_samples=high_n,
            high_bucket_precision=round(shrunk, 4),
            base_rate=round(base_rate, 4),
            weight_multiplier=round(mult, 3),
            evidence_status="PROVEN",
        )
    return result


def precision_weighted_weights(
    base_weights: dict[str, float],
    precisions: dict[str, FactorPrecision],
) -> dict[str, float]:
    """Apply precision multipliers to base weights and renormalize to 1.0."""
    adjusted: dict[str, float] = {}
    for factor, weight in base_weights.items():
        mult = precisions[factor].weight_multiplier if factor in precisions else 1.0
        adjusted[factor] = weight * mult
    total = sum(adjusted.values()) or 1.0
    return {k: round(v / total, 6) for k, v in adjusted.items()}
