"""Meta-labeling dataset + evaluation harness over the shadow ledger (S2).

Meta-labeling (de Prado): a secondary model learns *when to trust* the
primary strategy decision. S2 delivers the dataset builder and evaluation
harness only — model training is workstream A1's ML scope.

Labels are outcome-based (R > 0 after full costs), splits are purged and
grouped by trading day so no day's trades leak across train/test.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from app.shadow.calibration import FEATURE_NAMES, _feature_value, _medians, _vectorize


def _holding_days(entry_day: str, exit_day: str) -> int:
    try:
        return max(0, (date.fromisoformat(exit_day) - date.fromisoformat(entry_day)).days)
    except (TypeError, ValueError):
        return 0


def build_meta_label_dataset(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the meta-label dataset from settled ledger rows.

    ``rows`` come from ``service.calibration_dataset``:
    ``{"features", "label", "r_multiple", "day", "exit_day", ...}``.

    H6: ``exit_days`` and ``max_holding_days`` are carried so CV can purge
    by label interval [entry_day, exit_day]. ``medians`` here are full-data
    medians kept only for scorer convenience; CV must use
    :func:`fold_medians` (computed inside each train fold).
    """
    usable = [r for r in rows if r.get("label") is not None and r.get("r_multiple") is not None]
    medians = _medians(usable)
    days = [str(r.get("day") or "") for r in usable]
    exit_days = [str(r.get("exit_day") or r.get("day") or "") for r in usable]
    max_holding = max((_holding_days(d, e) for d, e in zip(days, exit_days, strict=True)), default=0)
    return {
        "feature_names": list(FEATURE_NAMES),
        "X": _vectorize(usable, medians),
        "features": [dict(r.get("features") or {}) for r in usable],
        "y": [int(r["label"]) for r in usable],
        "r": [float(r["r_multiple"]) for r in usable],
        "days": days,
        "exit_days": exit_days,
        "max_holding_days": max_holding,
        "decisions": [str(r.get("decision") or "") for r in usable],
        "strategy_codes": [str(r.get("strategy_code") or "") for r in usable],
        "medians": medians,
        "n": len(usable),
    }


def fold_medians(dataset: dict[str, Any], train_idx: list[int]) -> dict[str, float]:
    """Imputation medians computed on a train fold only (H6: no test leakage)."""
    rows = [{"features": dataset["features"][i]} for i in train_idx]
    return _medians(rows)


def vectorize_fold(dataset: dict[str, Any], train_idx: list[int], idx: list[int]) -> list[list[float]]:
    """Vectorize ``idx`` rows with medians fit on ``train_idx`` only."""
    medians = fold_medians(dataset, train_idx)
    return _vectorize([{"features": dataset["features"][i]} for i in idx], medians)


def purged_day_grouped_splits(
    days: list[str],
    *,
    n_splits: int = 5,
    embargo_days: int = 1,
    exit_days: list[str] | None = None,
) -> list[tuple[list[int], list[int]]]:
    """Purged, day-grouped CV splits with label-interval purging (H6).

    Unique entry days are partitioned into ``n_splits`` contiguous test
    blocks. A train row is excluded when its label interval
    [entry_day, exit_day] intersects the test block expanded by the
    embargo on both sides — a multi-day trade entered before the block but
    exiting inside it is purged, since its label was determined by
    test-period prices. When ``exit_days`` are supplied the embargo is at
    least the maximum holding period in the data. Without ``exit_days``
    the interval degenerates to the entry day (legacy behaviour).

    Note: train sets include days after the test block (standard purged
    K-fold); for a non-stationary market, prefer walk-forward evaluation
    for deployment decisions.
    """
    unique_days = sorted({d for d in days if d})
    if len(unique_days) < 2 or n_splits < 1:
        return []
    exits = exit_days if exit_days is not None else list(days)
    max_holding = 0
    if exit_days is not None:
        max_holding = max((_holding_days(d, e) for d, e in zip(days, exits, strict=False)), default=0)
    embargo = max(int(embargo_days), max_holding)
    n_splits = min(n_splits, len(unique_days))
    blocks: list[list[str]] = []
    per = len(unique_days) / n_splits
    for s in range(n_splits):
        start = int(s * per)
        end = int((s + 1) * per) if s < n_splits - 1 else len(unique_days)
        if end > start:
            blocks.append(unique_days[start:end])
    splits: list[tuple[list[int], list[int]]] = []
    for block in blocks:
        d0 = date.fromisoformat(block[0])
        d1 = date.fromisoformat(block[-1])
        lo = d0 - timedelta(days=embargo)
        hi = d1 + timedelta(days=embargo)
        test_days = set(block)
        train_idx: list[int] = []
        test_idx: list[int] = []
        for i, d in enumerate(days):
            if d in test_days:
                test_idx.append(i)
            elif d:
                entry_d = date.fromisoformat(d)
                exit_raw = exits[i] if i < len(exits) else d
                try:
                    exit_d = date.fromisoformat(exit_raw) if exit_raw else entry_d
                except ValueError:
                    exit_d = entry_d
                if exit_d < entry_d:
                    exit_d = entry_d
                # Interval [entry_d, exit_d] must not intersect [lo, hi].
                if exit_d < lo or entry_d > hi:
                    train_idx.append(i)
        if train_idx and test_idx:
            splits.append((train_idx, test_idx))
    return splits


def _profit_factor(rs: list[float]) -> float | None:
    wins = sum(r for r in rs if r > 0)
    losses = abs(sum(r for r in rs if r < 0))
    if losses <= 0:
        return None
    return round(wins / losses, 4)


def evaluate_meta_filter(
    dataset: dict[str, Any],
    scorer: Callable[[dict[str, Any]], float | None],
    *,
    threshold: float = 0.5,
) -> dict[str, Any]:
    """Evaluate a meta-filter over primary TAKEN decisions.

    ``scorer`` maps a features dict to P(win) (e.g. ``calibrated_probability``
    or a trained A1 model). Reports precision lift and profit-factor change
    versus taking every primary decision, plus coverage.
    """
    primary_idx = [i for i, d in enumerate(dataset["decisions"]) if d == "TAKEN"]
    filtered_idx: list[int] = []
    scored_idx: list[int] = []
    unscored = 0
    for i in primary_idx:
        score = scorer(dataset["features"][i])
        if score is None:
            unscored += 1
            continue
        scored_idx.append(i)
        if float(score) >= threshold:
            filtered_idx.append(i)

    def _precision(idxs: list[int]) -> float | None:
        if not idxs:
            return None
        return round(sum(float(dataset["y"][i]) for i in idxs) / len(idxs), 4)

    primary_prec = _precision(primary_idx)
    # L7: lift is measured against the scored subset for both arms —
    # unscored rows must not inflate the apparent filter value.
    primary_scored_prec = _precision(scored_idx)
    filtered_prec = _precision(filtered_idx)
    lift = (
        round(filtered_prec - primary_scored_prec, 4)
        if (primary_scored_prec is not None and filtered_prec is not None)
        else None
    )
    return {
        "n_primary": len(primary_idx),
        "n_scored": len(scored_idx),
        "n_filtered": len(filtered_idx),
        "n_unscored": unscored,
        "coverage": round(len(filtered_idx) / len(primary_idx), 4) if primary_idx else 0.0,
        "primary_precision": primary_prec,
        "primary_precision_scored": primary_scored_prec,
        "filtered_precision": filtered_prec,
        "precision_lift": lift,
        "pf_primary": _profit_factor([dataset["r"][i] for i in scored_idx]),
        "pf_filtered": _profit_factor([dataset["r"][i] for i in filtered_idx]),
        "expectancy_r_primary": (
            round(sum(dataset["r"][i] for i in scored_idx) / len(scored_idx), 4) if scored_idx else None
        ),
        "expectancy_r_filtered": (
            round(sum(dataset["r"][i] for i in filtered_idx) / len(filtered_idx), 4) if filtered_idx else None
        ),
        "threshold": threshold,
    }


def feature_matrix_for_scorer(dataset: dict[str, Any]) -> list[dict[str, float]]:
    """Feature dicts with median imputation applied (for A1 model input)."""
    medians = dataset.get("medians") or {}
    out: list[dict[str, float]] = []
    for feats in dataset["features"]:
        row: dict[str, float] = {}
        for name in FEATURE_NAMES:
            val = _feature_value(feats, name)
            row[name] = val if val is not None else float(medians.get(name) or 0.0)
        out.append(row)
    return out
