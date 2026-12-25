"""Rule-based v1 forecast model, scoring maths and training readiness.

Honesty contract
----------------
Recorded platform history is far too thin to train a model honestly
(the platform went live around 21 Dec 2026), so v1 is a transparent
rule model with the weights documented below. Its probabilities are
*scores*, labelled ``calibrated: false`` until at least
``CALIBRATION_THRESHOLD_SESSIONS`` (60) sessions have been scored.
No accuracy is claimed anywhere; the track record is whatever the
stored Brier/range/gap scores say it is.

Model shape: a directional score ``s`` (sum of documented, clamped
contributions) becomes an expected next-session move ``mu`` in percent;
a volatility estimate ``sigma`` (percent) comes from daily ATR / mean
range / ATM IV. Direction and gap probabilities are then read off a
normal distribution with the fixed +/-0.3% flat band, so the three
probabilities always sum to 1 and widen/narrow coherently with sigma.
The expected high-low band is centred on ``reference_close * (1+mu)``
with a half-width from the recent mean daily range.

This module is pure: no I/O, no orders, no gating. Forecasts are
informational only and are not wired into the scanner.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

MODEL_VERSION = "predictor-rules-v1"
FLAT_BAND_PCT = 0.3
CALIBRATION_THRESHOLD_SESSIONS = 60
# A trained/calibrated successor may only be fitted once this many
# scored sessions exist (walk-forward, see training section below).
TRAINING_MIN_SESSIONS = 120

REGIME_BUCKETS: tuple[str, ...] = ("TREND_UP", "TREND_DOWN", "RANGE", "HIGH_VOL", "EVENT")

# --- v1 weights (documented, deliberately modest: no input dominates) ---
# Directional score s is clamped to [-1.5, 1.5]; mu_pct = 0.35 * s, so
# even a unanimous read only centres the distribution at +/-0.525%.
_W_REGIME_TREND = 1.2  # x (P(TREND_UP) - P(TREND_DOWN)) from Regime Lab
_W_MOMENTUM_5D = 0.5  # x clamp(return_5d_pct / 2, -1, 1)
_W_MEAN_REVERSION_1D = -0.15  # x clamp(prev_day_return_pct / 1.5, -1, 1)
_W_BREADTH = 0.4  # x breadth_score / 100
_W_FII_CASH = 0.3  # x clamp(fii_net_cash_cr / 5000, -1, 1)
_W_FII_FUT_OI = 0.2  # x clamp(fii_index_fut_net_contracts / 200000, -1, 1)
_W_DII_CASH = 0.1  # x clamp(dii_net_cash_cr / 5000, -1, 1)
_W_SPOT_VS_FLIP = 0.15  # spot above/below gamma flip
_W_VIX_SPIKE = -0.2  # India VIX up >= 5% on the day
_W_PCR_EXTREME = 0.1  # contrarian: PCR >= 1.4 bullish, <= 0.6 bearish
_MU_PER_SCORE_PCT = 0.35
_SCORE_CLAMP = 1.5
# Sigma (close-to-close, %): candidates are daily ATR%, ATM IV annualised
# to a day, and mean range% / 1.25 (range overstates close-to-close vol).
# The median of available candidates, clamped; documented default when
# no volatility input exists at all.
_SIGMA_DEFAULT_PCT = 0.9
_SIGMA_MIN_PCT = 0.4
_SIGMA_MAX_PCT = 2.5
# Gap distribution: overnight share of the move. Morning runs are closer
# to the open, so their gap sigma is tighter; a future GIFT Nifty input
# would shift mu_gap directly (feature exists, currently UNAVAILABLE).
_GAP_MU_SHARE = 0.5
_GAP_SIGMA_SHARE_EVENING = 0.55
_GAP_SIGMA_SHARE_MORNING = 0.45


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _phi(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _band_probabilities(mu_pct: float, sigma_pct: float) -> dict[str, float]:
    """P(move > +0.3%) / P(|move| <= 0.3%) / P(move < -0.3%) under N(mu, sigma)."""
    sigma = max(sigma_pct, 1e-6)
    p_down = _phi((-FLAT_BAND_PCT - mu_pct) / sigma)
    p_up = 1.0 - _phi((FLAT_BAND_PCT - mu_pct) / sigma)
    p_flat = max(0.0, 1.0 - p_up - p_down)
    probs = {"up": round(p_up, 6), "flat": round(p_flat, 6), "down": round(p_down, 6)}
    drift = round(1.0 - sum(probs.values()), 6)
    top = max(probs, key=lambda k: probs[k])
    probs[top] = round(probs[top] + drift, 6)
    return probs


@dataclass(slots=True)
class ForecastComputation:
    direction: dict[str, float]
    gap: dict[str, float]
    range_low: float
    range_high: float
    range_confidence: float
    regime: str
    drivers: list[str]
    mu_pct: float
    sigma_pct: float
    contributions: list[tuple[float, str]] = field(default_factory=list)


def _num(features: dict[str, Any], name: str) -> float | None:
    value = features.get(name)
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def compute_forecast(
    *,
    kind: str,
    reference_close: float,
    features: dict[str, Any],
    regime_probabilities: dict[str, float] | None,
    feature_completeness: float,
) -> ForecastComputation:
    """Transparent rule-based v1 forecast from one as-of feature snapshot."""
    contributions: list[tuple[float, str]] = []
    score = 0.0

    def add(points: float, text: str) -> None:
        nonlocal score
        if points == 0:
            return
        score += points
        contributions.append((abs(points), text))

    regime_probs = regime_probabilities or {}
    if regime_probs:
        trend_edge = float(regime_probs.get("TREND_UP") or 0.0) - float(regime_probs.get("TREND_DOWN") or 0.0)
        add(
            _W_REGIME_TREND * trend_edge,
            f"Regime Lab leans {'up' if trend_edge >= 0 else 'down'} "
            f"(TREND_UP {float(regime_probs.get('TREND_UP') or 0) * 100:.0f}% vs "
            f"TREND_DOWN {float(regime_probs.get('TREND_DOWN') or 0) * 100:.0f}%)",
        )
    ret_5d = _num(features, "return_5d_pct")
    if ret_5d is not None:
        add(
            _W_MOMENTUM_5D * _clamp(ret_5d / 2.0, -1.0, 1.0),
            f"5-session momentum is {ret_5d:+.2f}%",
        )
    ret_1d = _num(features, "prev_day_return_pct")
    if ret_1d is not None:
        add(
            _W_MEAN_REVERSION_1D * _clamp(ret_1d / 1.5, -1.0, 1.0),
            f"Previous session moved {ret_1d:+.2f}%, so a small mean-reversion pull applies",
        )
    breadth = _num(features, "breadth_score")
    if breadth is not None:
        add(_W_BREADTH * _clamp(breadth / 100.0, -1.0, 1.0), f"NIFTY-50 breadth score is {breadth:+.0f}")
    fii_cash = _num(features, "fii_net_cash_cr")
    if fii_cash is not None:
        add(
            _W_FII_CASH * _clamp(fii_cash / 5000.0, -1.0, 1.0),
            f"FII net cash flow was ₹{fii_cash:+,.0f} crore",
        )
    fii_fut = _num(features, "fii_index_fut_net_contracts")
    if fii_fut is not None:
        add(
            _W_FII_FUT_OI * _clamp(fii_fut / 200000.0, -1.0, 1.0),
            f"FII index-futures net position is {fii_fut:+,.0f} contracts",
        )
    dii_cash = _num(features, "dii_net_cash_cr")
    if dii_cash is not None:
        add(
            _W_DII_CASH * _clamp(dii_cash / 5000.0, -1.0, 1.0),
            f"DII net cash flow was ₹{dii_cash:+,.0f} crore",
        )
    spot_vs_flip = str(features.get("spot_vs_flip") or "").upper()
    flip = _num(features, "gamma_flip")
    if spot_vs_flip in {"ABOVE", "BELOW"}:
        flip_text = f" at {flip:,.0f}" if flip is not None else ""
        add(
            _W_SPOT_VS_FLIP if spot_vs_flip == "ABOVE" else -_W_SPOT_VS_FLIP,
            f"Spot is {spot_vs_flip.lower()} the gamma flip{flip_text}",
        )
    vix_change = _num(features, "india_vix_change_pct")
    if vix_change is not None and vix_change >= 5.0:
        add(_W_VIX_SPIKE, f"India VIX spiked {vix_change:+.1f}% on the day")
    pcr = _num(features, "pcr_oi")
    if pcr is not None and (pcr >= 1.4 or pcr <= 0.6):
        add(
            _W_PCR_EXTREME if pcr >= 1.4 else -_W_PCR_EXTREME,
            f"Put-call OI ratio is {pcr:.2f}, an extreme reading treated contrarian",
        )
    gift = _num(features, "gift_nifty_change_pct")
    if gift is not None:
        # Designed for later addition: no GIFT source exists today, so
        # this branch is inert until a real feed is connected.
        add(0.6 * _clamp(gift / 0.5, -1.0, 1.0), f"GIFT Nifty indicates {gift:+.2f}% overnight")

    score = _clamp(score, -_SCORE_CLAMP, _SCORE_CLAMP)
    mu_pct = _MU_PER_SCORE_PCT * score

    # --- sigma ------------------------------------------------------------
    sigma_candidates: list[float] = []
    atr_pct = _num(features, "daily_atr_pct")
    if atr_pct is not None and atr_pct > 0:
        sigma_candidates.append(atr_pct)
    atm_iv = _num(features, "atm_iv_pct")
    if atm_iv is not None and atm_iv > 0:
        sigma_candidates.append(atm_iv / math.sqrt(252.0))
    mean_range = _num(features, "mean_range_pct_14d")
    if mean_range is not None and mean_range > 0:
        sigma_candidates.append(mean_range / 1.25)
    if sigma_candidates:
        ordered = sorted(sigma_candidates)
        sigma_pct = (
            ordered[len(ordered) // 2]
            if len(ordered) % 2
            else (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2.0
        )
    else:
        sigma_pct = _SIGMA_DEFAULT_PCT
    sigma_pct = _clamp(sigma_pct, _SIGMA_MIN_PCT, _SIGMA_MAX_PCT)

    # Regime / dealer-gamma width adjustments (documented multipliers).
    width = 1.0
    width += 0.30 * float(regime_probs.get("EVENT") or 0.0)
    width += 0.25 * float(regime_probs.get("HIGH_VOL") or 0.0)
    width -= 0.15 * float(regime_probs.get("RANGE") or 0.0)
    dealer = str(features.get("gex_dealer_regime") or "").upper()
    if dealer == "POSITIVE_GAMMA_PINNING":
        width *= 0.90
    elif dealer == "NEGATIVE_GAMMA_ACCELERATION":
        width *= 1.10
    if features.get("event_on_target_day"):
        width *= 1.20
    sigma_pct = _clamp(sigma_pct * width, _SIGMA_MIN_PCT, _SIGMA_MAX_PCT * 1.3)

    direction = _band_probabilities(mu_pct, sigma_pct)

    gap_mu = _GAP_MU_SHARE * mu_pct + (0.8 * gift if gift is not None else 0.0)
    gap_sigma = sigma_pct * (_GAP_SIGMA_SHARE_MORNING if kind == "morning" else _GAP_SIGMA_SHARE_EVENING)
    gap = _band_probabilities(gap_mu, gap_sigma)

    # --- expected high-low band -------------------------------------------
    range_pct = mean_range if (mean_range is not None and mean_range > 0) else 1.1 * sigma_pct
    range_pct = _clamp(range_pct * width, 0.3, 4.0)
    centre = reference_close * (1.0 + mu_pct / 100.0)
    half = reference_close * (range_pct / 100.0) * 0.55
    range_low = round(centre - half, 2)
    range_high = round(centre + half, 2)
    # Nominal, uncalibrated coverage estimate: more complete inputs ->
    # more confidence, capped well below certainty.
    confidence = round(_clamp(0.50 + 0.30 * _clamp(feature_completeness, 0.0, 1.0), 0.50, 0.80), 2)

    # --- regime call --------------------------------------------------------
    if regime_probs:
        regime = max(REGIME_BUCKETS, key=lambda b: float(regime_probs.get(b) or 0.0))
    elif features.get("event_on_target_day"):
        regime = "EVENT"
    else:
        vix = _num(features, "india_vix")
        atr_pctile = _num(features, "atr_percentile")
        if (vix is not None and vix >= 20.0) or (atr_pctile is not None and atr_pctile >= 80.0):
            regime = "HIGH_VOL"
        elif score >= 0.45:
            regime = "TREND_UP"
        elif score <= -0.45:
            regime = "TREND_DOWN"
        else:
            regime = "RANGE"

    contributions.sort(key=lambda item: item[0], reverse=True)
    drivers = [text for _pts, text in contributions[:3]]
    if features.get("event_on_target_day") and len(drivers) < 3:
        drivers.append(f"Event on the target session: {features['event_on_target_day']}")
    if gift is None and len(drivers) < 3:
        drivers.append("Global overnight inputs (GIFT Nifty/US/Brent/USDINR) are unavailable in the platform")
    if len(drivers) < 3:
        drivers.append("No strong directional input; probabilities stay close to the volatility-implied base rate")
    if len(drivers) < 3:
        drivers.append("Forecast is uncalibrated until 60 sessions have been scored")
    drivers = drivers[:3]

    return ForecastComputation(
        direction=direction,
        gap=gap,
        range_low=range_low,
        range_high=range_high,
        range_confidence=confidence,
        regime=regime,
        drivers=drivers,
        mu_pct=round(mu_pct, 4),
        sigma_pct=round(sigma_pct, 4),
        contributions=contributions,
    )


# --------------------------------------------------------------------------
# Scoring (pure maths; known-value tested)
# --------------------------------------------------------------------------


def classify_move(change_pct: float) -> str:
    if change_pct > FLAT_BAND_PCT:
        return "up"
    if change_pct < -FLAT_BAND_PCT:
        return "down"
    return "flat"


def brier_score(probabilities: dict[str, float], actual_class: str) -> float:
    """Multiclass Brier score: sum_i (p_i - y_i)^2, range 0..2."""
    return round(
        sum(
            (float(probabilities.get(cls) or 0.0) - (1.0 if cls == actual_class else 0.0)) ** 2
            for cls in ("up", "flat", "down")
        ),
        6,
    )


def score_forecast(
    *,
    direction: dict[str, float],
    gap: dict[str, float],
    range_low: float,
    range_high: float,
    reference_close: float,
    actual_open: float,
    actual_high: float,
    actual_low: float,
    actual_close: float,
) -> dict[str, Any]:
    """Score one forecast against the realised session OHLC."""
    change_pct = (actual_close / reference_close - 1.0) * 100.0
    gap_pct = (actual_open / reference_close - 1.0) * 100.0
    gap_class = classify_move(gap_pct)
    gap_argmax = max(("up", "flat", "down"), key=lambda cls: float(gap.get(cls) or 0.0))
    return {
        "brier_direction": brier_score(direction, classify_move(change_pct)),
        "range_hit": bool(actual_low >= range_low and actual_high <= range_high),
        "gap_correct": bool(gap_argmax == gap_class),
        "brier_gap": brier_score(gap, gap_class),
        "actual": {
            "open": round(actual_open, 2),
            "high": round(actual_high, 2),
            "low": round(actual_low, 2),
            "close": round(actual_close, 2),
            "change_pct": round(change_pct, 4),
            "gap_pct": round(gap_pct, 4),
        },
    }


# --------------------------------------------------------------------------
# Training pipeline (ready, gated): walk-forward, no lookahead.
#
# Rows are (feature_snapshot, direction probabilities, realised class)
# triples taken only from stored forecasts + scores, so every feature
# was as-of its forecast time by construction. Fitting activates only
# at TRAINING_MIN_SESSIONS scored sessions; until then the readiness
# report says INSUFFICIENT_HISTORY and v1 rules keep serving. Even when
# fitted, the calibrator is *reported*, not auto-activated: switching
# model_version is a deliberate, reviewed change.
# --------------------------------------------------------------------------


def training_readiness(scored_sessions: int) -> dict[str, Any]:
    return {
        "status": "READY" if scored_sessions >= TRAINING_MIN_SESSIONS else "INSUFFICIENT_HISTORY",
        "scored_sessions": scored_sessions,
        "required_sessions": TRAINING_MIN_SESSIONS,
        "calibration_threshold_sessions": CALIBRATION_THRESHOLD_SESSIONS,
        "calibrated": scored_sessions >= CALIBRATION_THRESHOLD_SESSIONS,
    }


def walk_forward_splits(n_rows: int, *, min_train: int = 80, step: int = 20) -> list[tuple[range, range]]:
    """Expanding-window (train, test) index splits; test always after train."""
    splits: list[tuple[range, range]] = []
    start = min_train
    while start < n_rows:
        splits.append((range(0, start), range(start, min(n_rows, start + step))))
        start += step
    return splits


def _temperature_scale(probabilities: dict[str, float], temperature: float) -> dict[str, float]:
    logits = {
        cls: math.log(max(float(probabilities.get(cls) or 0.0), 1e-9)) / temperature for cls in ("up", "flat", "down")
    }
    peak = max(logits.values())
    weights = {cls: math.exp(v - peak) for cls, v in logits.items()}
    total = sum(weights.values())
    return {cls: w / total for cls, w in weights.items()}


def fit_temperature_calibration(rows: list[tuple[dict[str, float], str]], *, scored_sessions: int) -> dict[str, Any]:
    """Walk-forward temperature calibration of direction probabilities.

    ``rows`` must be chronological. Each fold fits the temperature on
    past rows only and evaluates Brier on the next block — no lookahead.
    Returns INSUFFICIENT_HISTORY below the training threshold.
    """
    readiness = training_readiness(scored_sessions)
    if readiness["status"] != "READY" or len(rows) < TRAINING_MIN_SESSIONS:
        return {**readiness, "temperature": None, "brier_raw": None, "brier_calibrated": None}
    grid = [0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0]
    raw_scores: list[float] = []
    cal_scores: list[float] = []
    chosen: list[float] = []
    for train_idx, test_idx in walk_forward_splits(len(rows)):
        best_t = min(
            grid,
            key=lambda t: sum(brier_score(_temperature_scale(rows[i][0], t), rows[i][1]) for i in train_idx),
        )
        chosen.append(best_t)
        for i in test_idx:
            raw_scores.append(brier_score(rows[i][0], rows[i][1]))
            cal_scores.append(brier_score(_temperature_scale(rows[i][0], best_t), rows[i][1]))
    if not raw_scores:
        return {**readiness, "temperature": None, "brier_raw": None, "brier_calibrated": None}
    return {
        **readiness,
        "temperature": chosen[-1] if chosen else None,
        "brier_raw": round(sum(raw_scores) / len(raw_scores), 6),
        "brier_calibrated": round(sum(cal_scores) / len(cal_scores), 6),
        "folds": len(chosen),
    }
