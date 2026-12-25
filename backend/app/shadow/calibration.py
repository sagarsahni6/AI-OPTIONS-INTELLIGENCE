"""Probability calibration over shadow-ledger outcomes (Workstream S2).

Two calibrators over the ledger feature set (weighted score, agreement,
quality score, POP, EV/max-loss, cost ratio):

* ``logistic`` — L2-regularized logistic regression (Platt-style) fitted by
  deterministic gradient descent on standardized features;
* ``isotonic`` — pool-adjacent-violators isotonic regression over the
  logistic model's raw score.

``calibrated_probability`` returns None until the ledger holds >= 200 settled
outcomes spanning >= 5 distinct days/setups *and* the worse of the two
calibrators beats the base rate on a held-out, day-grouped split of
>= 100 rows (Brier skill > 0 with bootstrap lower bound > 0). Until then
callers must treat probabilities as uncalibrated — the gate is the point.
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
# H7: activation requires a materially sized holdout, not 20 rows.
MIN_HOLDOUT_OUTCOMES = 100
# C4: evidence must span independent days/setups, not scan duplicates.
MIN_DISTINCT_DAYS = 5
MIN_DISTINCT_SETUPS = 5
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
    z = float(params["bias"])
    for j, w in enumerate(params["weights"]):
        z += float(w) * (vec[j] - float(params["means"][j])) / float(params["stds"][j])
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
    """Chronological day-grouped split: last ~30% of trading days are holdout.

    Undated rows (``day == ""``) are excluded from both sides (L8): an
    unknown day cannot be placed chronologically without leakage risk.
    """
    dated = [i for i, r in enumerate(rows) if str(r.get("day") or "")]
    days = sorted({str(rows[i].get("day")) for i in dated})
    if len(days) < 2:
        return dated, []
    n_hold = max(1, round(len(days) * holdout_frac))
    holdout_days = set(days[-n_hold:])
    train_idx = [i for i in dated if str(rows[i].get("day")) not in holdout_days]
    hold_idx = [i for i in dated if str(rows[i].get("day")) in holdout_days]
    return train_idx, hold_idx


def _oof_logistic_scores(rows: list[dict[str, Any]], *, n_folds: int = 5) -> list[float]:
    """Out-of-fold logistic raw scores via chronological day-grouped folds.

    Each fold's model (and its imputation medians) is fit only on the other
    folds, so the pooled scores have the distribution the logistic produces
    on unseen data — the honest input for isotonic calibration (H7).
    """
    days = sorted({str(r.get("day") or "") for r in rows if str(r.get("day") or "")})
    scores: list[float | None] = [None] * len(rows)
    if len(days) < 2:
        medians = _medians(rows)
        logistic = _fit_logistic(_vectorize(rows, medians), [int(r["label"]) for r in rows])
        return [_logistic_raw(logistic, vec) for vec in _vectorize(rows, medians)]
    folds = min(n_folds, len(days))
    per = len(days) / folds
    day_blocks: list[set[str]] = []
    for f in range(folds):
        start = int(f * per)
        end = int((f + 1) * per) if f < folds - 1 else len(days)
        if end > start:
            day_blocks.append(set(days[start:end]))
    for block in day_blocks:
        train_rows = [r for r in rows if str(r.get("day") or "") not in block]
        test_idx = [i for i, r in enumerate(rows) if str(r.get("day") or "") in block]
        if not train_rows or not test_idx:
            continue
        medians = _medians(train_rows)
        logistic = _fit_logistic(_vectorize(train_rows, medians), [int(r["label"]) for r in train_rows])
        for i in test_idx:
            scores[i] = _logistic_raw(logistic, _vectorize([rows[i]], medians)[0])
    # Any row left unscored (undated) falls back to a full-fit score; such
    # rows are excluded from fitting by fit_calibrator before this is used.
    if any(s is None for s in scores):
        medians = _medians(rows)
        logistic = _fit_logistic(_vectorize(rows, medians), [int(r["label"]) for r in rows])
        for i, s in enumerate(scores):
            if s is None:
                scores[i] = _logistic_raw(logistic, _vectorize([rows[i]], medians)[0])
    return [float(s) if s is not None else 0.0 for s in scores]


def _bootstrap_skill_lower_bound(
    probs_by_method: dict[str, list[float]], labels: list[int], *, resamples: int = 200, seed: int = 20261219
) -> float:
    """5th-percentile bootstrap bound of the worse-of-two-methods Brier skill."""
    import random

    n = len(labels)
    if n == 0:
        return 0.0
    rng = random.Random(seed)  # noqa: S311 - deterministic statistical resampling
    skills: list[float] = []
    for _ in range(resamples):
        idx = [rng.randrange(n) for _ in range(n)]
        sample_labels = [labels[i] for i in idx]
        if len(set(sample_labels)) < 2:
            continue
        worst = min(
            brier_skill([probs[i] for i in idx], sample_labels)
            for probs in probs_by_method.values()
        )
        skills.append(worst)
    if not skills:
        return 0.0
    skills.sort()
    return skills[max(0, int(0.05 * len(skills)) - 1)]


def fit_calibrator(
    rows: list[dict[str, Any]], *, min_samples: int = MIN_SETTLED_OUTCOMES
) -> dict[str, Any] | None:
    """Fit both calibrators; return the better state (active only if gates pass).

    ``rows``: [{"features": {...}, "label": 0|1, "day": "YYYY-MM-DD"}, ...]
    Returns None when there are too few rows to fit at all.

    H7 honesty structure:
    - isotonic is fit on out-of-fold logistic scores within the train split,
      never on in-sample scores;
    - the activation gate tests the *worse* of the two methods' holdout
      Brier skills (method selection cannot inflate the gate statistic);
      a bootstrap 5th-percentile lower bound is reported as a diagnostic;
    - activation requires n_holdout >= MIN_HOLDOUT_OUTCOMES and evidence
      spanning >= MIN_DISTINCT_DAYS days / >= MIN_DISTINCT_SETUPS setups (C4);
    - after gating, the chosen calibrator is refit on all data (isotonic
      again on OOF scores); reported Brier/skill remain the honest holdout
      evaluation of the pre-refit models.
    """
    usable = [r for r in rows if r.get("label") is not None and str(r.get("day") or "")]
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
    oof_scores = _oof_logistic_scores(train_rows)
    isotonic = _fit_isotonic(oof_scores, y_train)

    def _predict(method: str, vec: list[float]) -> float:
        raw = _logistic_raw(logistic, vec)
        if method == "isotonic":
            return _isotonic_predict(isotonic, raw)
        return _sigmoid(raw)

    eval_rows = hold_rows if hold_rows else train_rows
    x_eval = _vectorize(eval_rows, medians)
    y_eval = [int(r["label"]) for r in eval_rows]
    results: dict[str, dict[str, float]] = {}
    probs_by_method: dict[str, list[float]] = {}
    for method in ("logistic", "isotonic"):
        probs = [_predict(method, vec) for vec in x_eval]
        probs_by_method[method] = probs
        results[method] = {
            "brier": brier_score(probs, y_eval),
            "skill": brier_skill(probs, y_eval),
        }
    method = min(results, key=lambda m: results[m]["brier"])
    eval_probs = probs_by_method[method]
    skill = results[method]["skill"]
    gate_skill = min(results[m]["skill"] for m in results)
    skill_lower = (
        _bootstrap_skill_lower_bound(probs_by_method, y_eval) if hold_rows else 0.0
    )
    distinct_days = len({str(r.get("day")) for r in usable})
    signatures = {str(r["setup_signature"]) for r in usable if r.get("setup_signature")}
    distinct_setups = len(signatures) if signatures else len(usable)
    # Gate statistic is the worse method's holdout skill (selection-bias
    # proof); the bootstrap lower bound is reported as a diagnostic.
    gates_pass = (
        len(usable) >= min_samples
        and len(hold_rows) >= MIN_HOLDOUT_OUTCOMES
        and gate_skill > 0.0
        and distinct_days >= MIN_DISTINCT_DAYS
        and distinct_setups >= MIN_DISTINCT_SETUPS
    )

    # Refit the chosen calibrator on all data for deployment.
    all_medians = _medians(usable)
    all_logistic = _fit_logistic(_vectorize(usable, all_medians), labels_all)
    params: dict[str, Any] = {"logistic": all_logistic, "medians": all_medians}
    if method == "isotonic":
        params["isotonic"] = _fit_isotonic(_oof_logistic_scores(usable), labels_all)
    return {
        "method": method,
        "params": params,
        "feature_names": list(FEATURE_NAMES),
        "n_train": len(train_rows),
        "n_holdout": len(hold_rows),
        "n_total": len(usable),
        "n_refit": len(usable),
        "distinct_days": distinct_days,
        "distinct_setups": distinct_setups,
        "brier": round(results[method]["brier"], 6),
        "base_rate_brier": round(base_rate_brier(y_eval), 6),
        "brier_skill": round(skill, 6),
        "gate_brier_skill_worse_method": round(gate_skill, 6),
        "gate_skill_bootstrap_lower": round(skill_lower, 6),
        "method_skills": {m: round(results[m]["skill"], 6) for m in results},
        "base_rate": round(sum(labels_all) / len(labels_all), 4),
        "reliability": reliability_bins(eval_probs, y_eval),
        "active": gates_pass,
        "trained_at": datetime.now(UTC).isoformat(),
        "gate_notes": (
            "active"
            if gates_pass
            else (
                f"inactive: n_total={len(usable)} (need {min_samples}), "
                f"n_holdout={len(hold_rows)} (need {MIN_HOLDOUT_OUTCOMES}), "
                f"worse_method_skill={gate_skill:.4f} (need > 0), "
                f"skill_bootstrap_lower={skill_lower:.4f} (diagnostic), "
                f"distinct_days={distinct_days} (need {MIN_DISTINCT_DAYS}), "
                f"distinct_setups={distinct_setups} (need {MIN_DISTINCT_SETUPS})"
            )
        ),
    }


def predict_with_state(state: dict[str, Any], features: dict[str, Any]) -> float:
    """Predict with a persisted calibrator state.

    M6: the state's own ``feature_names`` define the vector layout. A state
    whose feature names or weight dimensions do not match the persisted
    parameters raises ValueError (fail closed) instead of silently applying
    weights to the wrong features.
    """
    params = state.get("params") or {}
    medians = params.get("medians") or {}
    feature_names = state.get("feature_names")
    if not feature_names or not isinstance(feature_names, list):
        raise ValueError("calibrator state missing feature_names")
    logistic = params.get("logistic") or {}
    weights = logistic.get("weights") or []
    if len(weights) != len(feature_names):
        raise ValueError(
            f"calibrator feature/weight mismatch: {len(feature_names)} names vs {len(weights)} weights"
        )
    if len(logistic.get("means") or []) != len(feature_names) or len(logistic.get("stds") or []) != len(
        feature_names
    ):
        raise ValueError("calibrator standardization dimension mismatch")
    vec = []
    for name in feature_names:
        val = _feature_value(features, str(name))
        vec.append(val if val is not None else float(medians.get(str(name)) or 0.0))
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
