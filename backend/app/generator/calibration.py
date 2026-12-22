"""POP calibration maths for the POP Strategy Generator (Track A).

Pure functions over settled (predicted POP %, won 0/1) pairs: 10-point POP
buckets, PAVA isotonic regression (primary), Platt logistic scaling
(fallback), Brier scores and per-bucket summaries. Training policy (the
>=30-per-bucket evidence bar, persistence, badges) lives in the service
layer; this module only fits and applies.
"""

from __future__ import annotations

import math

import numpy as np

POP_BUCKETS: list[tuple[int, int]] = [(lo, lo + 10) for lo in range(0, 100, 10)]


def bucket_label(pop_pct: float) -> str:
    """Bucket label for a POP percentage, e.g. 73.2 -> "70-80" (clamped)."""
    clamped = max(0.0, min(100.0, float(pop_pct)))
    lo = min(90, int(clamped // 10) * 10)
    return f"{lo}-{lo + 10}"


def fit_isotonic(xs: list[float], ys: list[int]) -> list[list[float]]:
    """PAVA isotonic fit; returns blocks [[x, y_pct], ...] with y non-decreasing.

    ``xs`` are predicted POP percentages, ``ys`` win indicators (0/1).
    Equal-x points are pooled first. Each block's x is the weighted mean
    predicted POP of its members and y the fitted win rate in percent.
    """
    if len(xs) != len(ys):
        raise ValueError("xs and ys must have equal length")
    if not xs:
        return []
    pairs = sorted(zip((float(x) for x in xs), (int(y) for y in ys), strict=True))
    # Pool equal x.
    pooled: list[list[float]] = []  # [x, sum_y, n]
    for x_val, y_val in pairs:
        if pooled and pooled[-1][0] == x_val:
            pooled[-1][1] += y_val
            pooled[-1][2] += 1
        else:
            pooled.append([x_val, float(y_val), 1.0])
    # PAVA: blocks [x_weighted_sum, sum_y, n]
    blocks: list[list[float]] = []
    for x_val, sum_y, n in pooled:
        blocks.append([x_val * n, sum_y, n])
        while len(blocks) >= 2:
            prev, curr = blocks[-2], blocks[-1]
            if prev[1] / prev[2] <= curr[1] / curr[2]:
                break
            blocks[-2:] = [[prev[0] + curr[0], prev[1] + curr[1], prev[2] + curr[2]]]
    return [[round(b[0] / b[2], 4), round(b[1] / b[2] * 100.0, 4)] for b in blocks]


def fit_platt(xs: list[float], ys: list[int]) -> tuple[float, float]:
    """Platt scaling p = sigmoid(a * x/100 + b), fit by ridge-regularized IRLS."""
    if len(xs) != len(ys):
        raise ValueError("xs and ys must have equal length")
    if not xs:
        raise ValueError("Platt fit requires at least one sample")
    x = np.array([float(v) / 100.0 for v in xs], dtype=float)
    y = np.array([float(v) for v in ys], dtype=float)
    mean_y = float(np.mean(y))
    if mean_y <= 0.0 or mean_y >= 1.0:
        clipped = max(1e-6, min(1.0 - 1e-6, mean_y))
        return 0.0, math.log(clipped / (1.0 - clipped))
    a_coef, b_coef = 0.0, math.log(mean_y / (1.0 - mean_y))
    for _ in range(100):
        z = a_coef * x + b_coef
        p = 1.0 / (1.0 + np.exp(-np.clip(z, -35.0, 35.0)))
        w = np.maximum(p * (1.0 - p), 1e-9)
        grad = np.array([float(np.sum((p - y) * x)), float(np.sum(p - y))])
        hess = np.array(
            [
                [float(np.sum(w * x * x)) + 1e-6, float(np.sum(w * x))],
                [float(np.sum(w * x)), float(np.sum(w)) + 1e-6],
            ]
        )
        try:
            step = np.linalg.solve(hess, grad)
        except np.linalg.LinAlgError:
            break
        a_coef -= float(step[0])
        b_coef -= float(step[1])
        if max(abs(float(step[0])), abs(float(step[1]))) < 1e-9:
            break
    return round(a_coef, 6), round(b_coef, 6)


def apply_calibration(pop_pct: float, *, method: str, params: dict) -> float:
    """Map a raw POP % through a fitted calibration (ISOTONIC step / PLATT sigmoid)."""
    pop = max(0.0, min(100.0, float(pop_pct)))
    method_u = str(method).upper()
    if method_u == "ISOTONIC":
        blocks = params.get("blocks") or []
        if not blocks:
            return pop
        value = float(blocks[0][1])
        for block_x, block_y in blocks:
            if pop >= float(block_x):
                value = float(block_y)
            else:
                break
        return max(0.0, min(100.0, value))
    if method_u == "PLATT":
        a_coef = float(params.get("a", 0.0))
        b_coef = float(params.get("b", 0.0))
        z = a_coef * (pop / 100.0) + b_coef
        return max(0.0, min(100.0, 100.0 / (1.0 + math.exp(-max(-35.0, min(35.0, z))))))
    raise ValueError(f"Unknown calibration method: {method}")


def brier_score(pairs: list[tuple[float, int]]) -> float:
    """Mean squared error of predicted POP (as probability) vs outcome."""
    if not pairs:
        raise ValueError("Brier score requires at least one pair")
    total = sum((float(p) / 100.0 - float(y)) ** 2 for p, y in pairs)
    return round(total / len(pairs), 6)


def summarize_buckets(rows: list[tuple[float, int]]) -> list[dict]:
    """Per-bucket calibration summary over (predicted_pop_pct, won) rows."""
    out: list[dict] = []
    for lo, hi in POP_BUCKETS:
        members = [(float(p), int(y)) for p, y in rows if lo <= float(p) < hi or (hi == 100 and float(p) == 100.0)]
        n = len(members)
        wins = sum(y for _, y in members)
        out.append(
            {
                "bucket": f"{lo}-{hi}",
                "n": n,
                "wins": wins,
                "realized_rate_pct": round(wins / n * 100.0, 2) if n else None,
                "mean_predicted_pct": round(sum(p for p, _ in members) / n, 2) if n else None,
                "brier": brier_score(members) if n else None,
            }
        )
    return out
