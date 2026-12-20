"""Regime Lab v1 — rule-based regime probabilities + strategy suitability.

Read-only analytics. Nothing in the live trading path reads this module's
outputs, so it can never gate or alter a trade decision. Snapshots are
recorded for evidence joins only (see ``RegimeLabSnapshot``).

The lab classifier wraps the platform classifier
(``app.regimes.classifier.classify_market_regime``) and adds inputs the
platform classifier does not see: ATR percentile, IV percentile, VRP
(IV − HV20), NIFTY-50 breadth, India VIX, dealer GEX and the event
calendar. Scores are additive points per lab bucket, converted to
probabilities with a tempered softmax blended with a uniform prior.
These probabilities are *scores*, not measured frequencies — the payload
carries ``calibrated: False`` until settled shadow evidence can fit a
calibrator.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.service import AnalyticsService
from app.brokers.factory import get_broker_adapter
from app.core.logging import get_logger
from app.core.time_utils import IST, to_utc, utc_now
from app.intel.event_engine import evaluate_event_engine_decisions
from app.intel.market_pulse import get_market_pulse
from app.models.advanced_tools import RegimeLabSnapshot
from app.models.analytics import IndicatorSnapshot
from app.models.backtest import BacktestParameter, BacktestRun, BacktestTrade
from app.models.market_intel import MarketEventEntry
from app.models.shadow import ShadowCandidate
from app.models.strategy import StrategyTemplate, StrategyVersion
from app.strategies.registry import STRATEGY_BY_CODE

logger = get_logger(__name__)

MODEL_VERSION = "regime-lab-v1"

LAB_BUCKETS: tuple[str, ...] = ("TREND_UP", "TREND_DOWN", "RANGE", "HIGH_VOL", "EVENT")

PLATFORM_TO_LAB: dict[str, str] = {
    "BULLISH_TREND": "TREND_UP",
    "BEARISH_TREND": "TREND_DOWN",
    "SIDEWAYS_RANGE": "RANGE",
    "HIGH_VOLATILITY": "HIGH_VOL",
}

LAB_TO_PLATFORM: dict[str, str] = {
    "TREND_UP": "BULLISH_TREND",
    "TREND_DOWN": "BEARISH_TREND",
    "RANGE": "SIDEWAYS_RANGE",
    "HIGH_VOL": "HIGH_VOLATILITY",
}

# Softmax temperature for score -> probability conversion. Scores are
# additive points (a strong, multi-input trend read lands near 80); T=18
# keeps a single-input edge from saturating, and the uniform blend below
# floors every bucket at 3% so no bucket ever reads as impossible.
_SOFTMAX_TEMPERATURE = 18.0
_UNIFORM_BLEND = 0.15

# Inputs counted toward the "enough evidence to classify" bar when the
# platform classifier itself reports INSUFFICIENT_DATA.
_EVIDENCE_INPUTS = (
    "adx_14",
    "choppiness",
    "atr_pctile",
    "iv_percentile",
    "vrp_pct",
    "breadth_score",
    "vix_level",
    "gex_net_cr",
    "days_until_event",
)


@dataclass(slots=True)
class RegimeLabInputs:
    """One Regime Lab read: platform regime + the lab-only conditioners."""

    base_regime: str = "INSUFFICIENT_DATA"
    bias: str = "NEUTRAL"
    trend_strength: float | None = None
    volatility_regime: str | None = None
    adx_14: float | None = None
    plus_di: float | None = None
    minus_di: float | None = None
    choppiness: float | None = None
    atr_14: float | None = None
    atr_pctile: float | None = None
    atr_pctile_status: str = "UNAVAILABLE"
    iv_percentile: float | None = None
    iv_history_status: str | None = None
    vrp_pct: float | None = None
    breadth_score: float | None = None
    breadth_provenance: str | None = None
    breadth_status: str | None = None
    vix_level: float | None = None
    vix_change_pct: float | None = None
    vix_regime: str | None = None
    gex_net_cr: float | None = None
    gex_dealer_regime: str | None = None
    spot_vs_flip: str | None = None  # ABOVE | BELOW | None
    days_until_event: int | None = None
    event_risk_active: bool = False
    event_titles: list[str] = field(default_factory=list)

    def available_count(self) -> int:
        return sum(1 for name in _EVIDENCE_INPUTS if getattr(self, name) is not None)

    def to_payload(self) -> dict[str, Any]:
        return {
            "base_regime": self.base_regime,
            "bias": self.bias,
            "trend_strength": self.trend_strength,
            "volatility_regime": self.volatility_regime,
            "adx_14": self.adx_14,
            "plus_di": self.plus_di,
            "minus_di": self.minus_di,
            "choppiness": self.choppiness,
            "atr_14": self.atr_14,
            "atr_pctile": self.atr_pctile,
            "atr_pctile_status": self.atr_pctile_status,
            "iv_percentile": self.iv_percentile,
            "iv_history_status": self.iv_history_status,
            "vrp_pct": self.vrp_pct,
            "breadth_score": self.breadth_score,
            "breadth_provenance": self.breadth_provenance,
            "breadth_status": self.breadth_status,
            "vix_level": self.vix_level,
            "vix_change_pct": self.vix_change_pct,
            "vix_regime": self.vix_regime,
            "gex_net_cr": self.gex_net_cr,
            "gex_dealer_regime": self.gex_dealer_regime,
            "spot_vs_flip": self.spot_vs_flip,
            "days_until_event": self.days_until_event,
            "event_risk_active": self.event_risk_active,
            "event_titles": list(self.event_titles),
        }


def _f(value: Any) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


# --------------------------------------------------------------------------
# ATR percentile (mirrors the IV-percentile contract in volatility/metrics)
# --------------------------------------------------------------------------


def percentile_of(current: float, history: list[float]) -> float:
    """Percent of history values <= current, on a 0..100 scale."""
    if not history:
        return 0.0
    below = sum(1 for x in history if x <= current)
    return round((below / len(history)) * 100.0, 2)


async def compute_atr_percentile(
    db: AsyncSession,
    *,
    instrument_id: uuid.UUID,
    timeframe: str,
    current_atr: float | Decimal | None,
    lookback: int = 120,
) -> tuple[float | None, str]:
    """Rank the live ATR(14) against persisted IndicatorSnapshot history.

    Contract mirrors ``compute_iv_percentile_and_rank``: fewer than 20
    history samples returns ``(None, "INSUFFICIENT_HISTORY")`` — a
    percentile is never fabricated from a thin history. The history is
    the persisted snapshots (prior recordings); the current live ATR is
    ranked against them, not included in them.
    """
    current = _f(current_atr)
    if current is None:
        return None, "UNAVAILABLE"
    rows = (
        await db.scalars(
            select(IndicatorSnapshot.atr_14)
            .where(
                IndicatorSnapshot.instrument_id == instrument_id,
                IndicatorSnapshot.timeframe == timeframe,
                IndicatorSnapshot.atr_14.is_not(None),
            )
            .order_by(desc(IndicatorSnapshot.snapshot_ts))
            .limit(max(20, int(lookback)))
        )
    ).all()
    history = [float(v) for v in rows if v is not None]
    if len(history) < 20:
        return None, "INSUFFICIENT_HISTORY"
    return percentile_of(current, history), "VALID"


# --------------------------------------------------------------------------
# Pure classifier
# --------------------------------------------------------------------------


def _directional_bucket(inputs: RegimeLabInputs) -> str | None:
    """Trend direction from DI spread, then bias, then the base regime."""
    if inputs.plus_di is not None and inputs.minus_di is not None:
        if inputs.plus_di > inputs.minus_di:
            return "TREND_UP"
        if inputs.minus_di > inputs.plus_di:
            return "TREND_DOWN"
    bias = (inputs.bias or "").upper()
    if bias == "BULLISH":
        return "TREND_UP"
    if bias == "BEARISH":
        return "TREND_DOWN"
    base = PLATFORM_TO_LAB.get((inputs.base_regime or "").upper())
    return base if base in {"TREND_UP", "TREND_DOWN"} else None


def _platform_regime_for(lab_regime: str, inputs: RegimeLabInputs) -> str:
    """Map a lab bucket back to platform vocabulary for evidence joins.

    EVENT is an overlay, not a direction: it maps to the platform base
    regime when that base is directional, else to HIGH_VOLATILITY when
    any vol input reads hot, else SIDEWAYS_RANGE.
    """
    if lab_regime in LAB_TO_PLATFORM:
        return LAB_TO_PLATFORM[lab_regime]
    if lab_regime == "EVENT":
        base = (inputs.base_regime or "").upper()
        if base in {"BULLISH_TREND", "BEARISH_TREND"}:
            return base
        vol_hot = (
            base == "HIGH_VOLATILITY"
            or (inputs.atr_pctile is not None and inputs.atr_pctile >= 80)
            or (inputs.iv_percentile is not None and inputs.iv_percentile >= 80)
            or (inputs.vix_level is not None and inputs.vix_level >= 18)
        )
        return "HIGH_VOLATILITY" if vol_hot else "SIDEWAYS_RANGE"
    return "INSUFFICIENT_DATA"


def _bias_for(lab_regime: str, inputs: RegimeLabInputs, directional_lean: str | None) -> str:
    if lab_regime == "TREND_UP":
        return "BULLISH"
    if lab_regime == "TREND_DOWN":
        return "BEARISH"
    if lab_regime in {"EVENT", "HIGH_VOL"}:
        if directional_lean == "TREND_UP":
            return "BULLISH"
        if directional_lean == "TREND_DOWN":
            return "BEARISH"
    return "NEUTRAL"


def classify_regime_lab(inputs: RegimeLabInputs) -> dict[str, Any]:
    """Score the five lab buckets from one input read (pure, sync).

    Additive points per bucket, seeded from the platform regime, then
    adjusted by each available lab input. Every non-zero contribution is
    recorded in ``drivers``; inputs that could not be read are listed in
    ``unavailable_inputs`` and contribute nothing.
    """
    base = (inputs.base_regime or "INSUFFICIENT_DATA").upper()
    scores: dict[str, float] = dict.fromkeys(LAB_BUCKETS, 0.0)
    drivers: list[dict[str, Any]] = []
    unavailable: list[str] = []

    def add(bucket: str, points: float, input_name: str, value: Any, note: str) -> None:
        if points == 0:
            return
        scores[bucket] += points
        sign = "+" if points > 0 else ""
        drivers.append(
            {
                "input": input_name,
                "value": value,
                "effect": f"{sign}{bucket} {points:g}",
                "note": note,
            }
        )

    def missing(name: str) -> None:
        if name not in unavailable:
            unavailable.append(name)

    # --- base seed -------------------------------------------------------
    strength = inputs.trend_strength if inputs.trend_strength is not None else 50.0
    seed_bucket = PLATFORM_TO_LAB.get(base)
    if seed_bucket in {"TREND_UP", "TREND_DOWN"}:
        add(
            seed_bucket,
            round(15.0 + 0.35 * strength, 1),
            "base_regime",
            base,
            f"Platform classifier trend read (strength {strength:g}/100)",
        )
    elif seed_bucket == "RANGE":
        add("RANGE", 20.0, "base_regime", base, "Platform classifier range read")
    elif seed_bucket == "HIGH_VOL":
        add("HIGH_VOL", 25.0, "base_regime", base, "Platform classifier high-volatility read")
    else:
        missing("base_regime")

    bias = (inputs.bias or "").upper()
    if bias == "BULLISH":
        add("TREND_UP", 4.0, "bias", bias, "Platform directional bias")
    elif bias == "BEARISH":
        add("TREND_DOWN", 4.0, "bias", bias, "Platform directional bias")

    if (inputs.volatility_regime or "").upper() == "HIGH":
        add("HIGH_VOL", 8.0, "volatility_regime", "HIGH", "Platform volatility regime is HIGH")

    directional = _directional_bucket(inputs)

    # --- ADX / DI ---------------------------------------------------------
    if inputs.adx_14 is None:
        missing("adx_14")
    elif inputs.adx_14 >= 25:
        points = round(10.0 + min(15.0, (inputs.adx_14 - 25.0) * 0.6), 1)
        if directional is not None:
            add(
                directional,
                points,
                "adx_14",
                inputs.adx_14,
                "ADX ≥ 25 confirms directional momentum (direction by DI/bias)",
            )
        else:
            add("TREND_UP", points / 2, "adx_14", inputs.adx_14, "ADX ≥ 25 but direction unresolved")
            add("TREND_DOWN", points / 2, "adx_14", inputs.adx_14, "ADX ≥ 25 but direction unresolved")
    elif inputs.adx_14 >= 18:
        if directional is not None:
            add(directional, 5.0, "adx_14", inputs.adx_14, "ADX 18–25: mild trend support")
    else:
        add("RANGE", 12.0, "adx_14", inputs.adx_14, "ADX < 18: no directional momentum, range favoured")

    # --- choppiness --------------------------------------------------------
    if inputs.choppiness is None:
        missing("choppiness")
    elif inputs.choppiness >= 61.8:
        add("RANGE", 14.0, "choppiness", inputs.choppiness, "Choppiness ≥ 61.8: rangebound chop")
    elif inputs.choppiness >= 55:
        add("RANGE", 6.0, "choppiness", inputs.choppiness, "Choppiness elevated")
    elif inputs.choppiness <= 38.2 and directional is not None:
        add(directional, 6.0, "choppiness", inputs.choppiness, "Choppiness ≤ 38.2: trending tape")

    # --- ATR percentile ----------------------------------------------------
    if inputs.atr_pctile is None:
        missing("atr_pctile")
    elif inputs.atr_pctile >= 90:
        add("HIGH_VOL", 22.0, "atr_pctile", inputs.atr_pctile, "ATR percentile ≥ 90: realised range is extreme")
    elif inputs.atr_pctile >= 80:
        add("HIGH_VOL", 16.0, "atr_pctile", inputs.atr_pctile, "ATR percentile ≥ 80: realised range elevated")
    elif inputs.atr_pctile >= 65:
        add("HIGH_VOL", 7.0, "atr_pctile", inputs.atr_pctile, "ATR percentile ≥ 65")
    elif inputs.atr_pctile <= 20:
        add("RANGE", 5.0, "atr_pctile", inputs.atr_pctile, "ATR percentile ≤ 20: compressed realised range")

    # --- IV percentile ------------------------------------------------------
    if inputs.iv_percentile is None:
        missing("iv_percentile")
    elif inputs.iv_percentile >= 80:
        add("HIGH_VOL", 14.0, "iv_percentile", inputs.iv_percentile, "IV percentile ≥ 80: options pricing stress")
    elif inputs.iv_percentile >= 65:
        add("HIGH_VOL", 6.0, "iv_percentile", inputs.iv_percentile, "IV percentile ≥ 65")
    elif inputs.iv_percentile <= 20:
        add("RANGE", 4.0, "iv_percentile", inputs.iv_percentile, "IV percentile ≤ 20: calm option pricing")

    # --- VRP (IV − HV20) -----------------------------------------------------
    if inputs.vrp_pct is None:
        missing("vrp_pct")
    elif inputs.vrp_pct < -4:
        add("HIGH_VOL", 15.0, "vrp_pct", inputs.vrp_pct, "VRP < −4: IV cheap vs realised vol, vol underpriced")
    elif inputs.vrp_pct < -2:
        add("HIGH_VOL", 10.0, "vrp_pct", inputs.vrp_pct, "VRP < −2: IV cheap vs realised vol")
    elif inputs.vrp_pct > 3:
        add("RANGE", 4.0, "vrp_pct", inputs.vrp_pct, "VRP > +3: IV premium rich, realised vol contained vs IV")

    # --- breadth (only with provenance) --------------------------------------
    breadth_usable = (
        inputs.breadth_score is not None
        and inputs.breadth_provenance is not None
        and str(inputs.breadth_provenance).upper() not in {"", "UNAVAILABLE"}
    )
    if not breadth_usable:
        missing("breadth_score")
    elif inputs.breadth_score >= 40:  # type: ignore[operator]
        add("TREND_UP", 14.0, "breadth_score", inputs.breadth_score, "NIFTY-50 breadth ≥ +40: broad participation up")
    elif inputs.breadth_score >= 20:  # type: ignore[operator]
        add("TREND_UP", 7.0, "breadth_score", inputs.breadth_score, "Breadth ≥ +20")
    elif inputs.breadth_score <= -40:  # type: ignore[operator]
        add(
            "TREND_DOWN",
            14.0,
            "breadth_score",
            inputs.breadth_score,
            "NIFTY-50 breadth ≤ −40: broad participation down",
        )
    elif inputs.breadth_score <= -20:  # type: ignore[operator]
        add("TREND_DOWN", 7.0, "breadth_score", inputs.breadth_score, "Breadth ≤ −20")
    elif abs(inputs.breadth_score) <= 10:  # type: ignore[arg-type]
        add("RANGE", 4.0, "breadth_score", inputs.breadth_score, "Breadth near zero: no broad direction")

    # --- VIX ------------------------------------------------------------------
    if inputs.vix_level is None and inputs.vix_change_pct is None:
        missing("vix")
    else:
        if inputs.vix_change_pct is not None and inputs.vix_change_pct >= 5:
            add("HIGH_VOL", 16.0, "vix_change_pct", inputs.vix_change_pct, "VIX spike ≥ +5% on the day")
        elif inputs.vix_change_pct is not None and inputs.vix_change_pct >= 3:
            add("HIGH_VOL", 8.0, "vix_change_pct", inputs.vix_change_pct, "VIX up ≥ +3% on the day")
        if inputs.vix_level is not None and inputs.vix_level >= 20:
            add("HIGH_VOL", 10.0, "vix_level", inputs.vix_level, "India VIX ≥ 20")
        elif inputs.vix_level is not None and inputs.vix_level >= 18:
            add("HIGH_VOL", 6.0, "vix_level", inputs.vix_level, "India VIX ≥ 18 (elevated)")
        elif inputs.vix_level is not None and inputs.vix_level < 13:
            add("RANGE", 4.0, "vix_level", inputs.vix_level, "India VIX < 13 (calm)")

    # --- dealer GEX -------------------------------------------------------------
    dealer = (inputs.gex_dealer_regime or "").upper()
    if inputs.gex_net_cr is None and dealer in {"", "NO_POSITIONING"}:
        missing("gex")
    elif dealer == "NEGATIVE_GAMMA_ACCELERATION" or (
        dealer not in {"POSITIVE_GAMMA_PINNING", "TRANSITION_ZONE"}
        and inputs.gex_net_cr is not None
        and inputs.gex_net_cr < 0
    ):
        if directional is not None:
            add(directional, 10.0, "gex", inputs.gex_net_cr, "Negative dealer gamma accelerates moves with the trend")
            other = "TREND_DOWN" if directional == "TREND_UP" else "TREND_UP"
            add(other, 3.0, "gex", inputs.gex_net_cr, "Negative gamma also widens counter-trend tails")
        else:
            add("TREND_UP", 5.0, "gex", inputs.gex_net_cr, "Negative gamma: trend acceleration, direction unresolved")
            add("TREND_DOWN", 5.0, "gex", inputs.gex_net_cr, "Negative gamma: trend acceleration, direction unresolved")
    elif dealer == "POSITIVE_GAMMA_PINNING" or (inputs.gex_net_cr is not None and inputs.gex_net_cr > 0):
        add("RANGE", 10.0, "gex", inputs.gex_net_cr, "Positive dealer gamma pins spot (mean reversion)")

    if inputs.spot_vs_flip == "ABOVE" and dealer == "NEGATIVE_GAMMA_ACCELERATION":
        add("TREND_UP", 3.0, "spot_vs_flip", "ABOVE", "Spot above gamma flip in negative-gamma zone")
    elif inputs.spot_vs_flip == "BELOW" and dealer == "NEGATIVE_GAMMA_ACCELERATION":
        add("TREND_DOWN", 3.0, "spot_vs_flip", "BELOW", "Spot below gamma flip in negative-gamma zone")

    # --- events -------------------------------------------------------------------
    if inputs.days_until_event is None and not inputs.event_risk_active:
        missing("days_until_event")
    else:
        if inputs.days_until_event is not None and inputs.days_until_event <= 1:
            add(
                "EVENT",
                45.0,
                "days_until_event",
                inputs.days_until_event,
                "Catalyst today/tomorrow: event overlay dominates",
            )
        elif inputs.days_until_event is not None and inputs.days_until_event == 2:
            add("EVENT", 14.0, "days_until_event", inputs.days_until_event, "Catalyst in 2 days")
        elif inputs.days_until_event is not None and inputs.days_until_event <= 3:
            add("EVENT", 7.0, "days_until_event", inputs.days_until_event, "Catalyst within 3 days")
        if inputs.event_risk_active:
            add("EVENT", 25.0, "event_risk_active", True, "Event-risk window active (hard-block calendar)")

    # --- insufficient-data gate ---------------------------------------------------
    if base == "INSUFFICIENT_DATA" and inputs.available_count() < 3:
        return {
            "status": "INSUFFICIENT_DATA",
            "lab_regime": "INSUFFICIENT_DATA",
            "platform_regime": "INSUFFICIENT_DATA",
            "bias": "NEUTRAL",
            "base_regime": base,
            "probabilities": dict.fromkeys(LAB_BUCKETS),
            "scores": scores,
            "drivers": drivers,
            "unavailable_inputs": unavailable,
            "directional_lean": None,
            "model_version": MODEL_VERSION,
            "calibrated": False,
        }

    # --- tempered softmax ---------------------------------------------------------
    peak = max(scores.values())
    weights = {b: math.exp((s - peak) / _SOFTMAX_TEMPERATURE) for b, s in scores.items()}
    total_w = sum(weights.values())
    probabilities = {
        b: round((1.0 - _UNIFORM_BLEND) * (w / total_w) + _UNIFORM_BLEND / len(LAB_BUCKETS), 6)
        for b, w in weights.items()
    }
    # Absorb rounding drift into the top bucket so probabilities sum to 1.
    drift = round(1.0 - sum(probabilities.values()), 6)
    lab_regime = max(probabilities, key=lambda b: probabilities[b])
    probabilities[lab_regime] = round(probabilities[lab_regime] + drift, 6)

    directional_lean = max((b for b in LAB_BUCKETS if b != "EVENT"), key=lambda b: probabilities[b])
    if lab_regime == "EVENT":
        drivers.append(
            {
                "input": "directional_lean",
                "value": directional_lean,
                "effect": f"lean {directional_lean}",
                "note": "EVENT is an overlay; underlying directional lean underneath it",
            }
        )

    return {
        "status": "OK",
        "lab_regime": lab_regime,
        "platform_regime": _platform_regime_for(lab_regime, inputs),
        "bias": _bias_for(lab_regime, inputs, directional_lean),
        "base_regime": base,
        "probabilities": probabilities,
        "scores": {b: round(s, 2) for b, s in scores.items()},
        "drivers": drivers,
        "unavailable_inputs": unavailable,
        "directional_lean": directional_lean,
        "model_version": MODEL_VERSION,
        "calibrated": False,
    }


# --------------------------------------------------------------------------
# Input collection
# --------------------------------------------------------------------------


async def _next_event_days(db: AsyncSession, underlying: str) -> tuple[int | None, list[str]]:
    """Days to the next applicable calendar event (14-day horizon)."""
    today_ist = utc_now().astimezone(IST).date()
    rows = (
        await db.scalars(
            select(MarketEventEntry)
            .where(
                MarketEventEntry.is_active.is_(True),
                MarketEventEntry.event_date >= today_ist,
                MarketEventEntry.event_date <= today_ist + timedelta(days=14),
            )
            .order_by(MarketEventEntry.event_date.asc())
        )
    ).all()
    u_key = underlying.strip().upper()
    for ev in rows:
        affected = [str(s).strip().upper() for s in (ev.affected_symbols or []) if str(s).strip()]
        if affected and "ALL" not in affected and u_key not in affected:
            continue
        return (ev.event_date - today_ist).days, [ev.title]
    return None, []


async def collect_regime_lab_inputs(
    db: AsyncSession,
    *,
    underlying: str,
    timeframe: str = "5m",
    context: dict[str, Any] | None = None,
    pulse: dict[str, Any] | None = None,
    intel: dict[str, Any] | None = None,
) -> RegimeLabInputs:
    """Assemble one lab read, reusing scanner-preloaded context when given."""
    u_name = underlying.strip().upper()
    broker = get_broker_adapter()
    if context is None:
        context = await AnalyticsService(broker).build_symbol_context(db, u_name, timeframe=timeframe)

    regime = context.get("regime")
    indicators = context.get("indicators")
    vol: dict[str, Any] = context.get("volatility") or {}
    chain: dict[str, Any] = context.get("chain") or {}

    inputs = RegimeLabInputs(
        base_regime=str(getattr(regime, "regime", "INSUFFICIENT_DATA") or "INSUFFICIENT_DATA"),
        bias=str(getattr(regime, "bias", "NEUTRAL") or "NEUTRAL"),
        trend_strength=_f(getattr(regime, "trend_strength", None)),
        volatility_regime=getattr(regime, "volatility_regime", None),
        adx_14=_f(getattr(indicators, "adx_14", None)),
        plus_di=_f(getattr(indicators, "plus_di_14", None)),
        minus_di=_f(getattr(indicators, "minus_di_14", None)),
        choppiness=_f(getattr(indicators, "choppiness_index", None)),
        atr_14=_f(getattr(indicators, "atr_14", None)),
        iv_percentile=_f(vol.get("iv_percentile")),
        iv_history_status=vol.get("iv_history_status"),
        vrp_pct=_f(vol.get("iv_hv_spread")),
    )

    spot_inst = context.get("spot_inst")
    instrument_id = getattr(spot_inst, "id", None)
    if instrument_id is not None:
        inputs.atr_pctile, inputs.atr_pctile_status = await compute_atr_percentile(
            db,
            instrument_id=instrument_id,
            timeframe=timeframe,
            current_atr=inputs.atr_14,
        )

    # Dealer GEX from the context chain (no extra chain fetch).
    gex_v2: dict[str, Any] = chain.get("gex_v2") or {}
    gex_cr = _f(gex_v2.get("total_net_gex_cr"))
    if gex_cr is None:
        gex_inr = _f(chain.get("total_net_gex"))
        gex_cr = round(gex_inr / 1e7, 4) if gex_inr is not None else None
    inputs.gex_net_cr = gex_cr
    inputs.gex_dealer_regime = gex_v2.get("dealer_regime")
    flip = _f(chain.get("gamma_flip_strike")) or _f(gex_v2.get("gamma_flip_level"))
    spot = _f(chain.get("spot_price")) or _f(getattr(indicators, "latest_close", None))
    if flip is not None and spot is not None:
        inputs.spot_vs_flip = "ABOVE" if spot >= flip else "BELOW"

    if pulse is None:
        try:
            pulse = await get_market_pulse(db, broker)
        except Exception as exc:  # pulse is a conditioner, never a blocker
            logger.debug("regime_lab_pulse_unavailable", underlying=u_name, error=str(exc))
            pulse = {}
    inputs.breadth_score = _f(pulse.get("constituent_breadth_score"))
    inputs.breadth_provenance = pulse.get("breadth_provenance")
    inputs.breadth_status = pulse.get("breadth_status")
    inputs.vix_level = _f(pulse.get("vix_level"))
    inputs.vix_change_pct = _f(pulse.get("vix_change_pct"))
    inputs.vix_regime = pulse.get("vix_regime")

    # Events: read-only evaluation (log_decisions=False writes nothing).
    try:
        decisions = await evaluate_event_engine_decisions(db, underlying_name=u_name, log_decisions=False)
    except Exception as exc:
        logger.debug("regime_lab_event_eval_failed", underlying=u_name, error=str(exc))
        decisions = {}
    causing = decisions.get("causing_entries") or []
    days_candidates = [int(d["days_until_event"]) for d in causing if d.get("days_until_event") is not None]
    titles = [str(d.get("title")) for d in causing if d.get("title")]
    if days_candidates:
        inputs.days_until_event = min(days_candidates)
        inputs.event_titles = titles
    else:
        inputs.days_until_event, inputs.event_titles = await _next_event_days(db, u_name)
    if intel is not None and intel.get("event_risk_active") is not None:
        inputs.event_risk_active = bool(intel.get("event_risk_active"))
    else:
        inputs.event_risk_active = bool(decisions.get("hard_block"))

    return inputs


# --------------------------------------------------------------------------
# Snapshot recording
# --------------------------------------------------------------------------


async def _latest_snapshot(db: AsyncSession, underlying: str, timeframe: str) -> RegimeLabSnapshot | None:
    return await db.scalar(
        select(RegimeLabSnapshot)
        .where(
            RegimeLabSnapshot.underlying_name == underlying,
            RegimeLabSnapshot.timeframe == timeframe,
        )
        .order_by(desc(RegimeLabSnapshot.snapshot_ts))
        .limit(1)
    )


async def record_regime_lab_snapshot(
    db: AsyncSession,
    *,
    underlying: str,
    inputs: RegimeLabInputs | None = None,
    classification: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    pulse: dict[str, Any] | None = None,
    intel: dict[str, Any] | None = None,
    source: str = "API",
    timeframe: str = "5m",
    throttle_seconds: int = 60,
    commit: bool = False,
) -> RegimeLabSnapshot | None:
    """Classify and persist one snapshot (throttled per underlying).

    Commit semantics: flush only by default. The scanner session commits
    per symbol after candidate notification, so a flushed snapshot is
    persisted by that commit without the lab ever owning the scanner's
    transaction; the API path passes ``commit=True``. A throttled call
    returns the existing snapshot unchanged.
    """
    u_name = underlying.strip().upper()
    latest = await _latest_snapshot(db, u_name, timeframe)
    if latest is not None and (utc_now() - to_utc(latest.snapshot_ts)) < timedelta(
        seconds=max(0, int(throttle_seconds))
    ):
        return latest

    if inputs is None:
        inputs = await collect_regime_lab_inputs(
            db, underlying=u_name, timeframe=timeframe, context=context, pulse=pulse, intel=intel
        )
    result = classification or classify_regime_lab(inputs)
    snapshot = RegimeLabSnapshot(
        underlying_name=u_name,
        snapshot_ts=utc_now(),
        timeframe=timeframe,
        lab_regime=str(result["lab_regime"]),
        platform_regime=str(result["platform_regime"]),
        bias=str(result["bias"]),
        probabilities=dict(result["probabilities"]),
        inputs=inputs.to_payload(),
        drivers=list(result["drivers"]),
        model_version=MODEL_VERSION,
        source=source,
    )
    db.add(snapshot)
    await db.flush()
    if commit:
        await db.commit()
        await db.refresh(snapshot)
    return snapshot


async def record_regime_lab_snapshot_from_context(
    db: AsyncSession,
    *,
    context: dict[str, Any],
    pulse: dict[str, Any] | None = None,
    intel: dict[str, Any] | None = None,
    source: str = "SCAN",
) -> RegimeLabSnapshot | None:
    """Scanner hook entry point: record from a preloaded symbol context."""
    underlying = str(context.get("underlying_name") or "").strip().upper()
    if not underlying:
        return None
    return await record_regime_lab_snapshot(
        db,
        underlying=underlying,
        context=context,
        pulse=pulse,
        intel=intel,
        source=source,
        timeframe=str(context.get("timeframe") or "5m"),
    )


async def get_current_regime_lab(db: AsyncSession, *, underlying: str, timeframe: str = "5m") -> dict[str, Any]:
    """Current lab read for one underlying; records a throttled snapshot."""
    u_name = underlying.strip().upper()
    inputs = await collect_regime_lab_inputs(db, underlying=u_name, timeframe=timeframe)
    result = classify_regime_lab(inputs)
    snapshot = await record_regime_lab_snapshot(
        db,
        underlying=u_name,
        inputs=inputs,
        classification=result,
        source="API",
        timeframe=timeframe,
        commit=True,
    )
    return {
        "underlying": u_name,
        "timeframe": timeframe,
        "status": result["status"],
        "lab_regime": result["lab_regime"],
        "platform_regime": result["platform_regime"],
        "base_regime": result["base_regime"],
        "bias": result["bias"],
        "directional_lean": result["directional_lean"],
        "probabilities": result["probabilities"],
        "scores": result["scores"],
        "drivers": result["drivers"],
        "unavailable_inputs": result["unavailable_inputs"],
        "inputs": inputs.to_payload(),
        "model_version": MODEL_VERSION,
        "calibrated": False,
        "snapshot_ts": to_utc(snapshot.snapshot_ts).isoformat() if snapshot is not None else None,
        "snapshot_id": str(snapshot.id) if snapshot is not None else None,
    }


# --------------------------------------------------------------------------
# Suitability matrix (shadow + backtest evidence by lab bucket)
# --------------------------------------------------------------------------


def _cell_stats(
    pairs: list[tuple[float | None, float | None]],
    *,
    min_cell_n: int,
    n_synthetic: int = 0,
) -> dict[str, Any]:
    """Expectancy cell with explicit denominators (mirrors shadow _group_stats)."""
    rs = [r for _pnl, r in pairs if r is not None]
    nets = [pnl for pnl, _r in pairs if pnl is not None]
    wins_r = sum(x for x in rs if x > 0)
    losses_r = abs(sum(x for x in rs if x < 0))
    n = len(pairs)
    return {
        "n": n,
        "n_with_r": len(rs),
        "n_with_pnl": len(nets),
        "n_synthetic": n_synthetic,
        "expectancy_r": round(sum(rs) / len(rs), 4) if rs else None,
        "expectancy_inr": round(sum(nets) / len(nets), 2) if nets else None,
        "win_rate": round(sum(1 for x in nets if x > 0) / len(nets), 4) if nets else None,
        "profit_factor_r": round(wins_r / losses_r, 4) if losses_r > 0 else None,
        "data_status": "OK" if n >= min_cell_n else "INSUFFICIENT_DATA",
    }


def _shadow_bucket(row: ShadowCandidate) -> str | None:
    features = row.features or {}
    if features.get("intel_event_risk_active") is True:
        return "EVENT"
    return PLATFORM_TO_LAB.get(str(row.market_regime or "").upper())


async def _backtest_strategy_codes(db: AsyncSession) -> dict[uuid.UUID, str]:
    """run_id -> strategy_code via version->template, param fallback."""
    codes: dict[uuid.UUID, str] = {}
    rows = (
        await db.execute(
            select(BacktestRun.id, StrategyTemplate.strategy_code)
            .join(StrategyVersion, BacktestRun.strategy_version_id == StrategyVersion.id)
            .join(StrategyTemplate, StrategyVersion.template_id == StrategyTemplate.id)
        )
    ).all()
    for run_id, code in rows:
        if code:
            codes[run_id] = str(code).upper()
    params = (await db.scalars(select(BacktestParameter))).all()
    for param in params:
        if param.backtest_run_id in codes:
            continue
        code = str((param.strategy_params or {}).get("strategy_code") or "").strip().upper()
        if code:
            codes[param.backtest_run_id] = code
    return codes


async def build_suitability_matrix(db: AsyncSession, *, min_cell_n: int = 30) -> dict[str, Any]:
    """Strategy × lab-bucket expectancy from settled shadow + backtest rows.

    Shadow rows bucket by EVENT when the recorded feature
    ``intel_event_risk_active`` is true, else by mapping the platform
    regime recorded at generation time. Rows whose platform regime does
    not map (UNKNOWN etc.) are excluded and counted, never guessed into
    a bucket. Backtest trades carry no event feature, so their EVENT
    cells are honestly empty; synthetic-run trades are counted per cell.
    """
    settled = list(
        (
            await db.scalars(
                select(ShadowCandidate)
                .where(ShadowCandidate.status == "SETTLED")
                .order_by(ShadowCandidate.entry_ts.asc())
            )
        ).all()
    )
    shadow_groups: dict[tuple[str, str], list[tuple[float | None, float | None]]] = {}
    excluded_shadow = 0
    for row in settled:
        bucket = _shadow_bucket(row)
        if bucket is None:
            excluded_shadow += 1
            continue
        shadow_groups.setdefault((str(row.strategy_code).upper(), bucket), []).append(
            (_f(row.net_pnl_inr), _f(row.r_multiple))
        )

    run_codes = await _backtest_strategy_codes(db)
    trade_rows = (
        await db.execute(
            select(BacktestTrade, BacktestRun.is_synthetic)
            .join(BacktestRun, BacktestTrade.backtest_run_id == BacktestRun.id)
            .order_by(BacktestTrade.entry_ts.asc())
        )
    ).all()
    backtest_groups: dict[tuple[str, str], list[tuple[float | None, float | None]]] = {}
    backtest_synthetic: dict[tuple[str, str], int] = {}
    excluded_backtest = 0
    unknown_strategy_trades = 0
    synthetic_total = 0
    for trade, is_synthetic in trade_rows:
        bucket = PLATFORM_TO_LAB.get(str(trade.market_regime or "").upper())
        if bucket is None:
            excluded_backtest += 1
            continue
        code = run_codes.get(trade.backtest_run_id, "UNKNOWN_STRATEGY")
        if code == "UNKNOWN_STRATEGY":
            unknown_strategy_trades += 1
        key = (code, bucket)
        backtest_groups.setdefault(key, []).append((_f(trade.net_pnl_inr), None))
        if is_synthetic:
            backtest_synthetic[key] = backtest_synthetic.get(key, 0) + 1
            synthetic_total += 1

    observed = {code for code, _b in shadow_groups} | {code for code, _b in backtest_groups}
    codes = sorted(set(STRATEGY_BY_CODE) | observed)
    if "UNKNOWN_STRATEGY" in codes:
        codes.remove("UNKNOWN_STRATEGY")
        codes.append("UNKNOWN_STRATEGY")

    strategies: list[dict[str, Any]] = []
    for code in codes:
        cells = {
            bucket: _cell_stats(shadow_groups.get((code, bucket), []), min_cell_n=min_cell_n) for bucket in LAB_BUCKETS
        }
        backtest_cells = {
            bucket: _cell_stats(
                backtest_groups.get((code, bucket), []),
                min_cell_n=min_cell_n,
                n_synthetic=backtest_synthetic.get((code, bucket), 0),
            )
            for bucket in LAB_BUCKETS
        }
        strategies.append({"strategy_code": code, "cells": cells, "backtest_cells": backtest_cells})

    return {
        "buckets": list(LAB_BUCKETS),
        "strategies": strategies,
        "min_cell_n": min_cell_n,
        "mapping_note": (
            "Shadow rows bucket as EVENT when the generation-time feature "
            "intel_event_risk_active is true; otherwise the recorded platform regime maps "
            "BULLISH_TREND→TREND_UP, BEARISH_TREND→TREND_DOWN, SIDEWAYS_RANGE→RANGE, "
            "HIGH_VOLATILITY→HIGH_VOL. Rows with an unmapped regime (e.g. UNKNOWN) are "
            "excluded and counted below. Backtest trades carry no event feature, so "
            "backtest EVENT cells are empty by construction; backtest expectancy is "
            "INR-only (trades record no R multiple) and synthetic-run trades are counted "
            "per cell. Cells under the minimum n are flagged INSUFFICIENT_DATA — their "
            "metrics are shown but must not be read as proven."
        ),
        "excluded_unknown_regime": excluded_shadow,
        "excluded_unknown_regime_backtest": excluded_backtest,
        "backtest_unknown_strategy_trades": unknown_strategy_trades,
        "shadow_settled_total": len(settled),
        "backtest_trades_total": len(trade_rows),
        "backtest_synthetic_trades": synthetic_total,
        "model_version": MODEL_VERSION,
    }


# --------------------------------------------------------------------------
# History
# --------------------------------------------------------------------------


async def get_regime_history(db: AsyncSession, *, underlying: str, days: int = 7, limit: int = 500) -> dict[str, Any]:
    u_name = underlying.strip().upper()
    since = utc_now() - timedelta(days=max(1, min(90, int(days))))
    rows = (
        await db.scalars(
            select(RegimeLabSnapshot)
            .where(
                RegimeLabSnapshot.underlying_name == u_name,
                RegimeLabSnapshot.snapshot_ts >= since,
            )
            .order_by(desc(RegimeLabSnapshot.snapshot_ts))
            .limit(max(1, min(1000, int(limit))))
        )
    ).all()
    snapshots = [
        {
            "id": str(row.id),
            "snapshot_ts": to_utc(row.snapshot_ts).isoformat(),
            "timeframe": row.timeframe,
            "lab_regime": row.lab_regime,
            "platform_regime": row.platform_regime,
            "bias": row.bias,
            "probabilities": row.probabilities or {},
            "source": row.source,
            "model_version": row.model_version,
        }
        for row in rows
    ]
    return {
        "underlying": u_name,
        "days": days,
        "count": len(snapshots),
        "snapshots": snapshots,
        "note": (
            None if snapshots else "No recorded snapshots yet — snapshots accrue from scans and Regime Lab visits."
        ),
    }
