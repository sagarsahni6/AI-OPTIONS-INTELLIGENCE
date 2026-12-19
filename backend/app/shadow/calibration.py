"""Probability calibration over shadow-ledger outcomes (Workstream S2).

Two calibrators over the ledger feature set (weighted score, agreement,
quality score, POP, EV/max-loss, cost ratio):

* ``logistic`` — L2-regularized logistic regression (Platt-style) fitted by
  deterministic gradient descent on standardized features;
* ``isotonic`` — pool-adjacent-violators isotonic regression over the
  logistic model's raw score.

``calibrated_probability`` returns None until the ledger holds >= 200 settled
outcomes *and* the fitted calibrator beats the base rate on a held-out,
day-grouped split (Brier skill > 0). Until then callers must treat
probabilities as uncalibrated — the gate is the point.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.models.shadow import ShadowCalibratorState

logger = get_logger(__name__)

FEATURE_NAMES: list[str] = [
    "weighted_score",
    "agreement",
    "quality_score",
    "pop_pct",
    "ev_ratio",
    "cost_ratio",
]

MIN_SETTLED_OUTCOMES = 200
_ACTIVE_STATE: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Metrics helpers
# ---------------------------------------------------------------------------

def brier_score(probs: list[float], labels: list[int]) -> float:
    if not probs:
        return 0.0
    return sum((p - y) ** 2 for p, y in zip(probs, labels, strict=True)) / len(probs)


def base_rate_brier(labels: list[int]) -> float:
    if not labels:
        return 0.0
    base = sum(labels) / len(labels)
    return brier_score([base] * len(labels), labels)


def brier_skill(probs: list[float], labels: list[int]) -> float:
    """1 − Brier/Brier(base rate); > 0 means the model beats the base rate."""
    base = base_rate_brier(labels)
    if base <= 0:
        return 0.0
    return 1.0 - brier_score(probs, labels) / base


def reliability_bins(
    probs: list[float], labels: list[int], *, n_bins: int = 10
) -> list[dict[str, Any]]:
    bins: list[dict[str, Any]] = []
    for b in range(n_bins):
        lo, hi = b / n_bins, (b + 1) / n_bins
        idxs = [i for i, p in enumerate(probs) if lo <= p < hi or (b == n_bins - 1 and p == 1.0)]
        if not idxs:
            bins.append(
                {"bin_lo": lo, "bin_hi": hi, "count": 0, "mean_predicted": None, "observed_rate": None}
            )
            continue
        bins.append(
            {
                "bin_lo": lo,
                "bin_hi": hi,
                "count": len(idxs),
                "mean_predicted": round(sum(probs[i] for i in idxs) / len(idxs), 4),
                "observed_rate": round(sum(labels[i] for i in idxs) / len(idxs), 4),
            }
        )
    return bins


# ---------------------------------------------------------------------------
# Feature handling
# ---------------------------------------------------------------------------

def _feature_value(features: dict[str, Any], name: str) -> float | None:
    raw = features.get(name)
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _medians(rows: list[dict[str, Any]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for name in FEATURE_NAMES:
        vals = sorted(v for r in rows if (v := _feature_value(r.get("features") or {}, name)) is not None)
        if not vals:
            out[name] = 0.0
        elif len(vals) % 2:
            out[name] = vals[len(vals) // 2]
        else:
            out[name] = (vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2.0
    return out


def _vectorize(rows: list[dict[str, Any]], medians: dict[str, float]) -> list[list[float]]:
    matrix: list[list[float]] = []
    for row in rows:
        feats = row.get("features") or {}
        vec = []
        for name in FEATURE_NAMES:
            val = _feature_value(feats, name)
            vec.append(val if val is not None else medians[name])
        matrix.append(vec)
    return matrix


# ---------------------------------------------------------------------------
# Logistic regression (deterministic gradient descent)
# ---------------------------------------------------------------------------

def _sigmoid(z: float) -> float:
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    ez = math.exp(z)
    return ez / (1.0 + ez)


def _fit_logistic(
    x: list[list[float]], y: list[int], *, l2: float = 0.05, iterations: int = 600, lr: float = 0.2
) -> dict[str, Any]:
    n = len(x)
    d = len(x[0]) if x else 0
    means = [sum(row[j] for row in x) / n for j in range(d)]
    stds = []
    for j in range(d):
        var = sum((row[j] - means[j]) ** 2 for row in x) / n
        stds.append(math.sqrt(var) if var > 1e-12 else 1.0)
    z = [[(row[j] - means[j]) / stds[j] for j in range(d)] for row in x]
    base_rate = min(0.99, max(0.01, sum(y) / n))
    weights = [0.0] * d
    bias = math.log(base_rate / (1.0 - base_rate))
    for _ in range(iterations):
        grad_w = [0.0] * d
        grad_b = 0.0
        for i in range(n):
            p = _sigmoid(bias + sum(weights[j] * z[i][j] for j in range(d)))
            err = p - y[i]
            grad_b += err
            for j in range(d):
                grad_w[j] += err * z[i][j]
        bias -= lr * grad_b / n
        for j in range(d):
            weights[j] -= lr * (grad_w[j] / n + l2 * weights[j])
    return {"weights": weights, "bias": bias, "means": means, "stds": stds}


def _logistic_raw(params: dict[str, Any], vec: list[float]) -> float:
    z = params["bias"]
    for j, w in enumerate(params["weights"]):
        z += w * (vec[j] - params["means"][j]) / params["stds"][j]
    return z


# ---------------------------------------------------------------------------
# Isotonic regression (pool adjacent violators)
# ---------------------------------------------------------------------------

def _fit_isotonic(scores: list[float], y: list[int]) -> dict[str, Any]:
    pairs = sorted(zip(scores, y, strict=True), key=lambda p: p[0])
    # PAV over blocks of (sum_y, count, max_score)
    blocks: list[list[float]] = []
    for score, label in pairs:
        blocks.append([float(label), 1.0, score])
        while len(blocks) >= 2:
            prev, cur = blocks[-2], blocks[-1]
            if prev[0] / prev[1] <= cur[0] / cur[1]:
                break
            blocks[-2] = [prev[0] + cur[0], prev[1] + cur[1], cur[2]]
            blocks.pop()
    thresholds = [b[2] for b in blocks]
    values = [min(1.0, max(0.0, b[0] / b[1])) for b in blocks]
    return {"thresholds": thresholds, "values": values}


def _isotonic_predict(params: dict[str, Any], score: float) -> float:
    thresholds: list[float] = params["thresholds"]
    values: list[float] = params["values"]
    if not thresholds:
        return 0.5
    for idx, thr in enumerate(thresholds):
        if score <= thr:
            return values[idx]
    return values[-1]


# ---------------------------------------------------------------------------
# Fit / predict with activation gates
# ---------------------------------------------------------------------------

def _day_grouped_split(rows: list[dict[str, Any]], *, holdout_frac: float = 0.30) -> tuple[list[int], list[int]]:
    """Chronological day-grouped split: last ~30% of trading days are holdout."""
    days = sorted({str(r.get("day") or "") for r in rows})
    if len(days) < 2:
        return list(range(len(rows))), []
    n_hold = max(1, round(len(days) * holdout_frac))
    holdout_days = set(days[-n_hold:])
    train_idx = [i for i, r in enumerate(rows) if str(r.get("day") or "") not in holdout_days]
    hold_idx = [i for i, r in enumerate(rows) if str(r.get("day") or "") in holdout_days]
    return train_idx, hold_idx


def fit_calibrator(
    rows: list[dict[str, Any]], *, min_samples: int = MIN_SETTLED_OUTCOMES
) -> dict[str, Any] | None:
    """Fit both calibrators; return the better state (active only if gates pass).

    ``rows``: [{"features": {...}, "label": 0|1, "day": "YYYY-MM-DD"}, ...]
    Returns None when there are too few rows to fit at all.
    """
    usable = [r for r in rows if r.get("label") is not None]
    if len(usable) < 20:
        return None
    labels_all = [int(r["label"]) for r in usable]
    train_idx, hold_idx = _day_grouped_split(usable)
    if not train_idx:
        return None
    train_rows = [usable[i] for i in train_idx]
    hold_rows = [usable[i] for i in hold_idx]
    medians = _medians(train_rows)
    x_train = _vectorize(train_rows, medians)
    y_train = [int(r["label"]) for r in train_rows]
    logistic = _fit_logistic(x_train, y_train)
    train_scores = [_logistic_raw(logistic, vec) for vec in x_train]
    isotonic = _fit_isotonic(train_scores, y_train)

    def _predict(method: str, vec: list[float]) -> float:
        raw = _logistic_raw(logistic, vec)
        if method == "isotonic":
            return _isotonic_predict(isotonic, raw)
        return _sigmoid(raw)

    eval_rows = hold_rows if hold_rows else train_rows
    x_eval = _vectorize(eval_rows, medians)
    y_eval = [int(r["label"]) for r in eval_rows]
    results: dict[str, dict[str, float]] = {}
    for method in ("logistic", "isotonic"):
        probs = [_predict(method, vec) for vec in x_eval]
        results[method] = {
            "brier": brier_score(probs, y_eval),
            "skill": brier_skill(probs, y_eval),
        }
    method = min(results, key=lambda m: results[m]["brier"])
    eval_probs = [_predict(method, vec) for vec in x_eval]
    skill = results[method]["skill"]
    gates_pass = (
        len(usable) >= min_samples
        and len(hold_rows) >= 20
        and skill > 0.0
    )
    params: dict[str, Any] = {"logistic": logistic, "medians": medians}
    if method == "isotonic":
        params["isotonic"] = isotonic
    return {
        "method": method,
        "params": params,
        "feature_names": list(FEATURE_NAMES),
        "n_train": len(train_rows),
        "n_holdout": len(hold_rows),
        "n_total": len(usable),
        "brier": round(results[method]["brier"], 6),
        "base_rate_brier": round(base_rate_brier(y_eval), 6),
        "brier_skill": round(skill, 6),
        "base_rate": round(sum(labels_all) / len(labels_all), 4),
        "reliability": reliability_bins(eval_probs, y_eval),
        "active": gates_pass,
        "trained_at": datetime.now(UTC).isoformat(),
        "gate_notes": (
            "active"
            if gates_pass
            else (
                f"inactive: n_total={len(usable)} (need {min_samples}), "
                f"n_holdout={len(hold_rows)} (need 20), brier_skill={skill:.4f} (need > 0)"
            )
        ),
    }


def predict_with_state(state: dict[str, Any], features: dict[str, Any]) -> float:
    params = state.get("params") or {}
    medians = params.get("medians") or {}
    vec = []
    for name in FEATURE_NAMES:
        val = _feature_value(features, name)
        vec.append(val if val is not None else float(medians.get(name) or 0.0))
    logistic = params.get("logistic") or {}
    raw = _logistic_raw(logistic, vec) if logistic else 0.0
    if state.get("method") == "isotonic" and params.get("isotonic"):
        prob = _isotonic_predict(params["isotonic"], raw)
    else:
        prob = _sigmoid(raw)
    return min(1.0, max(0.0, prob))


def set_active_calibrator(state: dict[str, Any] | None) -> None:
    global _ACTIVE_STATE
    _ACTIVE_STATE = state if (state and state.get("active")) else None


def active_calibrator_state() -> dict[str, Any] | None:
    return _ACTIVE_STATE


def calibrated_probability(features: dict[str, Any]) -> float | None:
    """Calibrated P(win) for a candidate's features, or None while uncalibrated.

    Returns None until >= 200 settled ledger outcomes exist and the fitted
    calibrator shows positive Brier skill on a held-out day-grouped split.
    """
    if _ACTIVE_STATE is None:
        return None
    try:
        return predict_with_state(_ACTIVE_STATE, features or {})
    except Exception:
        logger.warning("calibrated_probability_failed", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

async def train_and_persist_calibrator(db: AsyncSession) -> dict[str, Any] | None:
    """Train on the shadow ledger, persist state, activate if gates pass."""
    from app.shadow.service import calibration_dataset

    rows = await calibration_dataset(db)
    state = fit_calibrator(rows)
    if state is None:
        return None
    await db.execute(update(ShadowCalibratorState).values(active=False))
    row = ShadowCalibratorState(
        method=str(state["method"]),
        params=state["params"],
        feature_names=state["feature_names"],
        n_train=int(state["n_train"]),
        n_holdout=int(state["n_holdout"]),
        brier=Decimal(str(state["brier"])),
        base_rate_brier=Decimal(str(state["base_rate_brier"])),
        brier_skill=Decimal(str(state["brier_skill"])),
        active=bool(state["active"]),
        trained_at=utc_now(),
        notes=str(state.get("gate_notes") or ""),
    )
    db.add(row)
    await db.flush()
    set_active_calibrator(state if state["active"] else None)
    return state


async def load_active_calibrator(db: AsyncSession) -> dict[str, Any] | None:
    """Load the latest active calibrator into the in-process registry."""
    row = await db.scalar(
        select(ShadowCalibratorState)
        .where(ShadowCalibratorState.active.is_(True))
        .order_by(desc(ShadowCalibratorState.trained_at))
        .limit(1)
    )
    if row is None:
        set_active_calibrator(None)
        return None
    state = {
        "method": row.method,
        "params": row.params or {},
        "feature_names": row.feature_names or list(FEATURE_NAMES),
        "n_train": row.n_train,
        "n_holdout": row.n_holdout,
        "brier": float(row.brier) if row.brier is not None else None,
        "base_rate_brier": float(row.base_rate_brier) if row.base_rate_brier is not None else None,
        "brier_skill": float(row.brier_skill) if row.brier_skill is not None else None,
        "active": True,
        "trained_at": row.trained_at.isoformat() if row.trained_at else None,
    }
    set_active_calibrator(state)
    return state
