"""Verified, checksum-guarded LightGBM meta-models with strict promotion gate & shadow logging."""

from __future__ import annotations

import hashlib
import hmac
import importlib.metadata
import json
import os
import platform
import uuid
import warnings
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.ml.features import DELIVERY_FEATURE_NAMES, OPTIONS_FEATURE_NAMES
from app.models.ml import MLShadowPrediction

logger = get_logger(__name__)

_PROMOTION_VALID_LABEL_SOURCES = frozenset({"option_chain_snapshots"})


@dataclass(frozen=True, slots=True)
class MLPrediction:
    win_prob_pct: float
    raw_prob: float
    model_active: bool
    model_version: str
    oos_roc_auc: float | None = None
    quality_delta: float = 0.0
    top_drivers: list[dict[str, Any]] = field(default_factory=list)
    shadow_mode: bool = False
    shadow_win_prob_pct: float | None = None
    promotion_blockers: tuple[str, ...] = ()
    checksum_verified: bool = False
    # Artifact decision threshold (probability) selected in training; the
    # deployed veto/blend should key off this, not a static config floor.
    decision_threshold: float | None = None
    # H2: True when the candidate's category was never seen in training
    # (SCALPING) and the prediction was excluded from the POP blend.
    excluded_unseen_category: bool = False


def compute_file_sha256(path: Path) -> str:
    """Compute hex SHA-256 checksum of an ML artifact file."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def current_ml_library_versions() -> dict[str, str]:
    pkgs = ("scikit-learn", "lightgbm", "joblib", "numpy")
    versions: dict[str, str] = {"python": platform.python_version()}
    for p in pkgs:
        try:
            versions[p] = importlib.metadata.version(p)
        except importlib.metadata.PackageNotFoundError:
            versions[p] = "unknown"
    return versions


_SIGNATURE_EXCLUDED_KEYS = frozenset(
    {"artifact_signature", "signature_status", "promoted", "shadow_only", "promotion_blockers"}
)


def _canonical_signature_payload(meta: dict[str, Any]) -> bytes:
    payload = {k: v for k, v in meta.items() if k not in _SIGNATURE_EXCLUDED_KEYS}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def sign_artifact_metadata(meta: dict[str, Any], *, key: str | None = None) -> dict[str, Any]:
    """Return a copy of metadata with an HMAC-SHA256 manifest signature."""
    signed = dict(meta)
    signing_key = key if key is not None else get_settings().ml_artifact_hmac_key
    if not signing_key:
        signed["artifact_signature"] = None
        signed["signature_status"] = "UNSIGNED_NO_KEY"
        return signed
    digest = hmac.new(
        signing_key.encode("utf-8"), _canonical_signature_payload(signed), hashlib.sha256
    ).hexdigest()
    signed["artifact_signature"] = digest
    signed["signature_status"] = "SIGNED"
    return signed


def verify_artifact_signature(meta: dict[str, Any], *, key: str | None = None) -> str:
    """Verify the HMAC manifest signature; returns VALID/MISSING/INVALID/UNSIGNED_NO_KEY."""
    signature = str(meta.get("artifact_signature") or "").strip().lower()
    signing_key = key if key is not None else get_settings().ml_artifact_hmac_key
    if not signature:
        return "UNSIGNED_NO_KEY" if not signing_key else "MISSING"
    if not signing_key:
        return "MISSING"
    expected = hmac.new(
        signing_key.encode("utf-8"), _canonical_signature_payload(meta), hashlib.sha256
    ).hexdigest()
    return "VALID" if hmac.compare_digest(signature, expected) else "INVALID"


def brier_skill_from_metadata(meta: dict[str, Any]) -> float | None:
    brier = meta.get("oos_brier_score")
    base_wr = meta.get("baseline_win_rate_pct")
    if brier is None or base_wr is None:
        return None
    try:
        p0 = float(base_wr) / 100.0
        base_brier = p0 * (1.0 - p0)
        if base_brier <= 0:
            return None
        return round(1.0 - float(brier) / base_brier, 4)
    except (TypeError, ValueError):
        return None


def check_library_version_compatibility(meta: dict[str, Any]) -> tuple[bool, list[str]]:
    """Verify recorded build library versions against current runtime pins."""
    expected = meta.get("library_versions") or (meta.get("provenance") or {}).get("library_versions") or {}
    if not isinstance(expected, dict) or not expected:
        return False, ["MISSING_LIBRARY_VERSION_PIN"]
    actual = current_ml_library_versions()
    mismatches: list[str] = []
    for lib in ("scikit-learn", "lightgbm", "joblib"):
        exp_v = expected.get(lib)
        act_v = actual.get(lib)
        if not exp_v:
            mismatches.append(f"MISSING_{lib.upper()}_VERSION")
        elif exp_v != act_v:
            mismatches.append(f"VERSION_MISMATCH:{lib}:{exp_v}!={act_v}")
    return len(mismatches) == 0, mismatches


def evaluate_promotion_gate(
    meta: dict[str, Any],
    *,
    min_roc_auc: float | None = None,
    min_shadow_days: int | None = None,
    min_profit_factor: float = 1.10,
    min_evaluated_predictions: int | None = None,
) -> tuple[bool, list[str]]:
    """Strictly enforce OOS AUC, Brier skill, chain labels, shadow lift, and HMAC signature."""
    s = get_settings()
    auc_floor = float(min_roc_auc if min_roc_auc is not None else s.ml_min_oos_auc)
    shadow_days_floor = int(min_shadow_days if min_shadow_days is not None else s.ml_min_shadow_days)
    evaluated_floor = int(
        min_evaluated_predictions
        if min_evaluated_predictions is not None
        else s.ml_min_evaluated_predictions
    )

    blockers: list[str] = []
    if bool(meta.get("superseded", False)):
        blockers.append("SUPERSEDED_ARTIFACT")
    if verify_artifact_signature(meta) != "VALID":
        blockers.append("ARTIFACT_SIGNATURE_MISSING_OR_INVALID")
    label_source = str(meta.get("label_source") or "").strip()
    if label_source not in _PROMOTION_VALID_LABEL_SOURCES:
        blockers.append("LABELS_NOT_FROM_OPTION_CHAIN")

    prov = meta.get("provenance")
    if not isinstance(prov, dict) or not prov.get("source") or not prov.get("date_range") or not prov.get(
        "label_definition"
    ):
        blockers.append("INCOMPLETE_TRAINING_PROVENANCE")

    auc_val = meta.get("oos_roc_auc")
    if auc_val is None or float(auc_val) < auc_floor:
        blockers.append(f"OOS_AUC_BELOW_{auc_floor:.2f}")

    pf_val = meta.get("oos_profit_factor")
    if pf_val is None or float(pf_val) < min_profit_factor:
        blockers.append(f"OOS_PF_BELOW_{min_profit_factor:.2f}")

    skill = brier_skill_from_metadata(meta)
    if skill is None or skill <= 0.0:
        blockers.append("BRIER_SKILL_NOT_POSITIVE")

    shadow_eval = meta.get("shadow_eval")
    if not isinstance(shadow_eval, dict):
        blockers.append("SHADOW_EVAL_MISSING")
    else:
        s_days = int(shadow_eval.get("shadow_days") or 0)
        evaluated = int(shadow_eval.get("evaluated_predictions") or 0)
        if s_days < shadow_days_floor:
            blockers.append(f"SHADOW_WINDOW_UNDER_{shadow_days_floor}_DAYS")
        if evaluated < evaluated_floor:
            blockers.append(f"SHADOW_EVALUATED_UNDER_{evaluated_floor}")
        # H3: shadow evidence must belong to THIS artifact version — a
        # predecessor's predictions cannot promote its successor.
        eval_version = str(shadow_eval.get("model_version") or "")
        if eval_version and meta.get("version") and eval_version != str(meta.get("version")):
            blockers.append("SHADOW_EVIDENCE_VERSION_MISMATCH")
        # H3: promotion evidence must come from candidate-structure
        # settlement, not the long-ATM proxy. Proxy-only (or unrecorded)
        # evidence cannot promote.
        basis = str(shadow_eval.get("evaluation_basis") or "")
        candidate_settled = int(shadow_eval.get("candidate_settled_predictions") or 0)
        if basis != "CANDIDATE_STRUCTURES" or candidate_settled <= 0:
            blockers.append("SHADOW_EVIDENCE_PROXY_ONLY")
        exp_delta_raw = shadow_eval.get("expectancy_delta_inr")
        if exp_delta_raw is None:
            blockers.append("SHADOW_DELTA_UNAVAILABLE")
        elif float(exp_delta_raw) <= 0.0:
            blockers.append("NO_SHADOW_EXPECTANCY_IMPROVEMENT")
        # M4 (partial): stale shadow evidence must be re-earned.
        last_pred_raw = shadow_eval.get("last_prediction_ts")
        if last_pred_raw:
            try:
                last_pred = datetime.fromisoformat(str(last_pred_raw))
                if last_pred.tzinfo is None:
                    from datetime import UTC as _UTC

                    last_pred = last_pred.replace(tzinfo=_UTC)
                if (utc_now() - last_pred).days > 90:
                    blockers.append("SHADOW_EVIDENCE_STALE_OVER_90_DAYS")
            except (TypeError, ValueError):
                blockers.append("SHADOW_EVIDENCE_TIMESTAMP_UNPARSEABLE")

    if bool(meta.get("shadow_only", False)):
        blockers.append("MARKED_SHADOW_ONLY")

    return len(blockers) == 0, blockers


class _BaseCalibratedMetaModel:
    """Checksum-verified lazy loader & calibrated LightGBM predictor enforcing shadow/promotion gates."""

    def __init__(self, artifact_name: str, feature_names: tuple[str, ...]) -> None:
        self.artifact_name = artifact_name
        self.feature_names = feature_names
        self._loaded_mtime: float = -1.0
        self._bundle: dict[str, Any] | None = None
        self._integrity_ok: bool = False
        self._promotion_passed: bool = False
        self._promotion_blockers: list[str] = ["NOT_LOADED"]
        self._file_meta: dict[str, Any] | None = None
        self._unpickle_warnings: list[str] = []

    def _artifact_path(self) -> Path:
        base_dir = Path(get_settings().ml_model_dir)
        return base_dir / f"{self.artifact_name}.joblib"

    def _metadata_path(self) -> Path:
        base_dir = Path(get_settings().ml_model_dir)
        return base_dir / f"{self.artifact_name}.meta.json"

    def invalidate(self) -> None:
        self._loaded_mtime = -1.0
        self._bundle = None
        self._integrity_ok = False
        self._promotion_passed = False
        self._promotion_blockers = ["NOT_LOADED"]
        self._file_meta = None
        self._unpickle_warnings = []

    def _ensure_loaded(self) -> dict[str, Any] | None:
        settings = get_settings()
        if not settings.ml_meta_filter_enabled:
            return None
        path = self._artifact_path()
        meta_path = self._metadata_path()
        if not path.exists():
            self.invalidate()
            return None

        try:
            mtime = os.path.getmtime(path)
            meta_mtime = os.path.getmtime(meta_path) if meta_path.exists() else -1.0
            combined_mtime = mtime + meta_mtime
            if self._bundle is not None and combined_mtime == self._loaded_mtime and self._integrity_ok:
                return self._bundle

            if not meta_path.exists():
                self.invalidate()
                self._promotion_blockers = ["META_JSON_MISSING"]
                logger.warning("ml_artifact_meta_missing", artifact=self.artifact_name)
                return None

            file_meta = dict(json.loads(meta_path.read_text(encoding="utf-8")))
            expected_sha = str(file_meta.get("sha256") or "").strip().lower()
            actual_sha = compute_file_sha256(path)
            if not expected_sha or not hmac.compare_digest(expected_sha, actual_sha):
                self.invalidate()
                self._file_meta = file_meta
                self._promotion_blockers = ["SHA256_CHECKSUM_MISMATCH"]
                logger.error(
                    "ml_artifact_checksum_mismatch",
                    artifact=self.artifact_name,
                    expected_prefix=expected_sha[:12],
                    actual_prefix=actual_sha[:12],
                )
                return None

            signature_status = verify_artifact_signature(file_meta)
            if signature_status == "INVALID":
                self.invalidate()
                self._file_meta = file_meta
                self._promotion_blockers = ["ARTIFACT_SIGNATURE_INVALID"]
                logger.error("ml_artifact_signature_invalid", artifact=self.artifact_name)
                return None
            if signature_status != "VALID":
                # Unsigned legacy artifacts may load in shadow only; the
                # promotion gate fails closed on the missing signature.
                logger.warning(
                    "ml_artifact_unsigned_shadow_only",
                    artifact=self.artifact_name,
                    signature_status=signature_status,
                )

            lib_ok, lib_issues = check_library_version_compatibility(file_meta)
            if not lib_ok:
                logger.warning(
                    "ml_artifact_version_warning",
                    artifact=self.artifact_name,
                    issues=lib_issues,
                )

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                bundle = joblib.load(path)
            unpickle_warns = [str(w.message) for w in caught]
            if unpickle_warns:
                logger.warning(
                    "ml_artifact_unpickle_warnings",
                    artifact=self.artifact_name,
                    warnings=unpickle_warns[:5],
                )

            if not isinstance(bundle, dict) or "booster" not in bundle:
                self.invalidate()
                self._promotion_blockers = ["INVALID_BUNDLE_FORMAT"]
                return None

            if settings.ml_enforce_promotion_gate:
                gate_ok, blockers = evaluate_promotion_gate(file_meta)
                promoted_ok = bool(file_meta.get("promoted", False)) and gate_ok
                if not promoted_ok and not blockers:
                    blockers = ["NOT_PROMOTED"]
            else:
                promoted_ok = bool(file_meta.get("promoted", False))
                blockers = [] if promoted_ok else ["NOT_PROMOTED"]

            self._bundle = bundle
            self._file_meta = file_meta
            self._integrity_ok = True
            self._promotion_passed = promoted_ok
            self._promotion_blockers = blockers
            self._unpickle_warnings = unpickle_warns
            self._loaded_mtime = combined_mtime
        except Exception as exc:
            self.invalidate()
            self._promotion_blockers = [f"LOAD_ERROR:{type(exc).__name__}"]
            logger.warning("ml_artifact_load_failed", artifact=self.artifact_name, error=str(exc))
            return None
        return self._bundle

    def get_metadata(self) -> dict[str, Any]:
        meta_path = self._metadata_path()
        meta: dict[str, Any] = {"artifact": self.artifact_name, "promoted": False, "status": "NOT_TRAINED"}
        if meta_path.exists():
            try:
                meta = dict(json.loads(meta_path.read_text(encoding="utf-8")))
            except Exception:
                meta = {"artifact": self.artifact_name, "promoted": False, "status": "CORRUPT_METADATA"}
        self._ensure_loaded()
        gate_ok, blockers = evaluate_promotion_gate(meta)
        return {
            **meta,
            "checksum_verified": self._integrity_ok,
            "signature_status": verify_artifact_signature(meta),
            "brier_skill": brier_skill_from_metadata(meta),
            "promotion_gate_passed": self._promotion_passed and gate_ok,
            "shadow_only": not self._promotion_passed,
            "promotion_blockers": self._promotion_blockers or blockers,
            "unpickle_warnings": self._unpickle_warnings,
        }

    def predict_one(self, feature_vec: np.ndarray, *, fallback_prob_pct: float = 52.0) -> MLPrediction:
        bundle = self._ensure_loaded()
        if bundle is None or not self._integrity_ok:
            return MLPrediction(
                win_prob_pct=round(fallback_prob_pct, 2),
                raw_prob=round(fallback_prob_pct / 100.0, 4),
                model_active=False,
                model_version="untrusted_or_unloaded_prior",
                shadow_mode=False,
                shadow_win_prob_pct=None,
                promotion_blockers=tuple(self._promotion_blockers),
                checksum_verified=False,
            )

        x = np.asarray(feature_vec, dtype=np.float64).reshape(1, -1)
        booster = bundle["booster"]
        calibrator = bundle.get("calibrator")
        meta = self._file_meta or bundle.get("metadata") or {}

        raw_scores = booster.predict(x, raw_score=True)
        raw_margin = float(raw_scores[0])
        if calibrator is not None:
            cal_prob = float(calibrator.predict_proba(np.asarray([[raw_margin]], dtype=np.float64))[0, 1])
        else:
            cal_prob = float(1.0 / (1.0 + np.exp(-raw_margin)))
        cal_prob = max(0.05, min(0.95, cal_prob))
        win_pct = round(cal_prob * 100.0, 2)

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

        decision_threshold = (
            float(meta["decision_threshold"]) if meta.get("decision_threshold") is not None else None
        )

        # H2: SCALPING structures (strategy_cat_code == 1.0) never appear in
        # training (only BUYING / DEFINED_RISK_SELLING structures are
        # labeled). Scoring them would extrapolate into an unseen feature
        # region, so scalp candidates are excluded from the ML POP blend:
        # the prediction is recorded in shadow mode with an honest flag and
        # never alters POP or score.
        excluded_unseen = False
        if self.artifact_name == "options_meta_lgbm" and "strategy_cat_code" in self.feature_names:
            cat_idx = self.feature_names.index("strategy_cat_code")
            if x.shape[1] > cat_idx and float(x[0, cat_idx]) == 1.0:
                excluded_unseen = True

        if excluded_unseen or not self._promotion_passed:
            # Shadow-only mode: record shadow probability & drivers, NEVER gate or alter POP/score
            blockers = tuple(self._promotion_blockers)
            if excluded_unseen:
                blockers = (*blockers, "SCALP_CATEGORY_UNSEEN_IN_TRAINING_EXCLUDED_FROM_BLEND")
            return MLPrediction(
                win_prob_pct=round(fallback_prob_pct, 2),
                raw_prob=round(cal_prob, 4),
                model_active=False,
                model_version=str(meta.get("version") or "lgbm-shadow"),
                oos_roc_auc=float(meta["oos_roc_auc"]) if meta.get("oos_roc_auc") is not None else None,
                quality_delta=0.0,
                top_drivers=drivers,
                shadow_mode=True,
                shadow_win_prob_pct=win_pct,
                promotion_blockers=blockers,
                checksum_verified=True,
                decision_threshold=decision_threshold,
                excluded_unseen_category=excluded_unseen,
            )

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
            shadow_mode=False,
            shadow_win_prob_pct=win_pct,
            promotion_blockers=(),
            checksum_verified=True,
            decision_threshold=decision_threshold,
        )


def build_shadow_prediction_record(
    *,
    artifact_name: str,
    prediction: MLPrediction,
    underlying_name: str,
    strategy_code: str | None = None,
    trading_symbol: str | None = None,
    direction: str = "NEUTRAL",
    feature_ts: datetime | None = None,
    features_payload: dict[str, Any] | None = None,
) -> MLShadowPrediction | None:
    """Create MLShadowPrediction ORM instance when checksum-verified shadow/active inference ran."""
    if not prediction.checksum_verified and not prediction.model_active and not prediction.shadow_mode:
        return None
    logged_pct = (
        prediction.shadow_win_prob_pct
        if prediction.shadow_win_prob_pct is not None
        else prediction.win_prob_pct
    )
    return MLShadowPrediction(
        id=uuid.uuid4(),
        artifact_name=artifact_name,
        model_version=prediction.model_version,
        underlying_name=underlying_name.strip().upper(),
        strategy_code=strategy_code,
        trading_symbol=trading_symbol,
        direction=direction.strip().upper(),
        feature_ts=feature_ts or utc_now(),
        predicted_prob_pct=Decimal(str(round(float(logged_pct), 2))),
        raw_prob=Decimal(str(round(float(prediction.raw_prob), 6))),
        shadow_only=not prediction.model_active,
        model_active=prediction.model_active,
        features_payload=features_payload or {},
    )


async def log_ml_shadow_prediction(
    db: AsyncSession,
    *,
    artifact_name: str,
    prediction: MLPrediction,
    underlying_name: str,
    strategy_code: str | None = None,
    trading_symbol: str | None = None,
    direction: str = "NEUTRAL",
    feature_ts: datetime | None = None,
    features_payload: dict[str, Any] | None = None,
) -> MLShadowPrediction | None:
    row = build_shadow_prediction_record(
        artifact_name=artifact_name,
        prediction=prediction,
        underlying_name=underlying_name,
        strategy_code=strategy_code,
        trading_symbol=trading_symbol,
        direction=direction,
        feature_ts=feature_ts,
        features_payload=features_payload,
    )
    if row is not None:
        db.add(row)
    return row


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
