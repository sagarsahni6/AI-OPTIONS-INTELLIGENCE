"""Fast calibrated LightGBM inference wrappers with SHAP-style feature driver explanations."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import joblib
import numpy as np

from app.core.config import get_settings
from app.core.logging import get_logger
from app.ml.features import DELIVERY_FEATURE_NAMES, OPTIONS_FEATURE_NAMES

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class MLPrediction:
    win_prob_pct: float
    raw_prob: float
    model_active: bool
    model_version: str
    oos_roc_auc: float | None = None
    quality_delta: float = 0.0
    top_drivers: list[dict[str, Any]] = field(default_factory=list)


class _BaseCalibratedMetaModel:
    """Thread-safe lazy loader & sub-5ms LightGBM+Platt-calibrated predictor."""

    def __init__(self, artifact_name: str, feature_names: tuple[str, ...]) -> None:
        self.artifact_name = artifact_name
        self.feature_names = feature_names
        self._loaded_mtime: float = -1.0
        self._bundle: dict[str, Any] | None = None

    def _artifact_path(self) -> Path:
        base_dir = Path(get_settings().ml_model_dir)
        return base_dir / f"{self.artifact_name}.joblib"

    def _metadata_path(self) -> Path:
        base_dir = Path(get_settings().ml_model_dir)
        return base_dir / f"{self.artifact_name}.meta.json"

    def invalidate(self) -> None:
        self._loaded_mtime = -1.0
        self._bundle = None

    def _ensure_loaded(self) -> dict[str, Any] | None:
        if not get_settings().ml_meta_filter_enabled:
            return None
        path = self._artifact_path()
        if not path.exists():
            self._bundle = None
            self._loaded_mtime = -1.0
            return None
        try:
            mtime = os.path.getmtime(path)
            if self._bundle is None or mtime != self._loaded_mtime:
                bundle = joblib.load(path)
                if not isinstance(bundle, dict) or "booster" not in bundle:
                    return None
                meta = bundle.get("metadata") or {}
                if not meta.get("promoted", False):
                    return None
                self._bundle = bundle
                self._loaded_mtime = mtime
        except Exception as exc:
            logger.debug("ml_artifact_load_skipped", artifact=self.artifact_name, error=str(exc))
            return None
        return self._bundle

    def get_metadata(self) -> dict[str, Any]:
        meta_path = self._metadata_path()
        if meta_path.exists():
            try:
                return dict(json.loads(meta_path.read_text(encoding="utf-8")))
            except Exception:
                pass
        bundle = self._ensure_loaded()
        if bundle and isinstance(bundle.get("metadata"), dict):
            return dict(bundle["metadata"])
        return {"artifact": self.artifact_name, "promoted": False, "status": "NOT_TRAINED"}

    def predict_one(self, feature_vec: np.ndarray, *, fallback_prob_pct: float = 52.0) -> MLPrediction:
        bundle = self._ensure_loaded()
        if bundle is None:
            return MLPrediction(
                win_prob_pct=round(fallback_prob_pct, 2),
                raw_prob=fallback_prob_pct / 100.0,
                model_active=False,
                model_version="untrained_prior",
            )

        x = np.asarray(feature_vec, dtype=np.float64).reshape(1, -1)
        booster = bundle["booster"]
        calibrator = bundle.get("calibrator")
        meta = bundle.get("metadata") or {}

        raw_scores = booster.predict(x, raw_score=True)
        raw_margin = float(raw_scores[0])
        if calibrator is not None:
            cal_prob = float(calibrator.predict_proba(np.asarray([[raw_margin]], dtype=np.float64))[0, 1])
        else:
            cal_prob = float(1.0 / (1.0 + np.exp(-raw_margin)))
        cal_prob = max(0.05, min(0.95, cal_prob))
        win_pct = round(cal_prob * 100.0, 2)

        # LightGBM TreeSHAP additive contributions for instant transparency
        drivers: list[dict[str, Any]] = []
        try:
            contribs = booster.predict(x, pred_contrib=True)[0][:-1]
            pairs = sorted(
                zip(self.feature_names, contribs, strict=False),
                key=lambda pair: abs(float(pair[1])),
                reverse=True,
            )[:3]
            drivers = [
                {
                    "feature": fname,
                    "impact_logit": round(float(val), 4),
                    "direction": "POSITIVE" if float(val) >= 0 else "NEGATIVE",
                }
                for fname, val in pairs
            ]
        except Exception:
            drivers = []

        # Bounded quality adjustment in [-8, +8] centered on empirical training base rate
        base_wr = float(meta.get("baseline_win_rate_pct") or 52.0)
        q_delta = round(max(-8.0, min(8.0, (win_pct - base_wr) * 0.35)), 2)
        return MLPrediction(
            win_prob_pct=win_pct,
            raw_prob=round(float(1.0 / (1.0 + np.exp(-raw_margin))), 4),
            model_active=True,
            model_version=str(meta.get("version") or "lgbm-v1"),
            oos_roc_auc=float(meta["oos_roc_auc"]) if meta.get("oos_roc_auc") is not None else None,
            quality_delta=q_delta,
            top_drivers=drivers,
        )


class OptionsMetaModel(_BaseCalibratedMetaModel):
    def __init__(self) -> None:
        super().__init__("options_meta_lgbm", OPTIONS_FEATURE_NAMES)


class DeliveryMetaModel(_BaseCalibratedMetaModel):
    def __init__(self) -> None:
        super().__init__("delivery_meta_lgbm", DELIVERY_FEATURE_NAMES)


_OPTIONS_META_MODEL: OptionsMetaModel | None = None
_DELIVERY_META_MODEL: DeliveryMetaModel | None = None


def get_options_meta_model() -> OptionsMetaModel:
    global _OPTIONS_META_MODEL
    if _OPTIONS_META_MODEL is None:
        _OPTIONS_META_MODEL = OptionsMetaModel()
    return _OPTIONS_META_MODEL


def get_delivery_meta_model() -> DeliveryMetaModel:
    global _DELIVERY_META_MODEL
    if _DELIVERY_META_MODEL is None:
        _DELIVERY_META_MODEL = DeliveryMetaModel()
    return _DELIVERY_META_MODEL
