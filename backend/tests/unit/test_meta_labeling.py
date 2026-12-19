from __future__ import annotations

from datetime import date, timedelta

from app.shadow.meta_labeling import (
    build_meta_label_dataset,
    evaluate_meta_filter,
    feature_matrix_for_scorer,
    purged_day_grouped_splits,
)


def _rows() -> list[dict]:
    rows = []
    base = date(2026, 11, 2)
    for d in range(10):
        day = (base + timedelta(days=d)).isoformat()
        for k in range(4):
            score = 50 + k * 12
            win = k >= 2
            rows.append(
                {
                    "features": {"weighted_score": float(score), "pop_pct": 60.0},
                    "label": 1 if win else 0,
                    "r_multiple": 0.9 if win else -1.0,
                    "day": day,
                    "decision": "TAKEN",
                    "strategy_code": "BULL_PUT_SPREAD",
                }
            )
    return rows


def test_build_dataset_shapes() -> None:
    ds = build_meta_label_dataset(_rows())
    assert ds["n"] == 40
    assert len(ds["X"]) == 40 and len(ds["X"][0]) == len(ds["feature_names"])
    assert sum(ds["y"]) == 20
    matrix = feature_matrix_for_scorer(ds)
    assert matrix[0]["weighted_score"] == 50.0
    assert "cost_ratio" in matrix[0]  # median-imputed


def test_purged_splits_are_disjoint_and_embargoed() -> None:
    ds = build_meta_label_dataset(_rows())
    splits = purged_day_grouped_splits(ds["days"], n_splits=5, embargo_days=1)
    assert splits
    all_test_days: list[str] = []
    for train_idx, test_idx in splits:
        assert not (set(train_idx) & set(test_idx))
        test_days = sorted({ds["days"][i] for i in test_idx})
        all_test_days.extend(test_days)
        d0, d1 = date.fromisoformat(test_days[0]), date.fromisoformat(test_days[-1])
        for i in train_idx:
            dd = date.fromisoformat(ds["days"][i])
            assert dd < d0 - timedelta(days=1) or dd > d1 + timedelta(days=1)
    assert sorted(all_test_days) == sorted({r["day"] for r in _rows()})


def test_evaluate_meta_filter_lift_maths() -> None:
    ds = build_meta_label_dataset(_rows())
    result = evaluate_meta_filter(
        ds, lambda feats: (feats.get("weighted_score") or 0) / 100.0, threshold=0.7
    )
    assert result["n_primary"] == 40
    assert result["n_filtered"] == 20
    assert result["primary_precision"] == 0.5
    assert result["filtered_precision"] == 1.0
    assert result["precision_lift"] == 0.5
    assert result["pf_primary"] == 0.9
    assert result["pf_filtered"] is None  # no losing R in filtered set
    assert result["expectancy_r_filtered"] == 0.9


def test_evaluate_meta_filter_handles_unscored() -> None:
    ds = build_meta_label_dataset(_rows())
    result = evaluate_meta_filter(ds, lambda feats: None, threshold=0.5)
    assert result["n_unscored"] == 40
    assert result["n_filtered"] == 0
    assert result["filtered_precision"] is None
