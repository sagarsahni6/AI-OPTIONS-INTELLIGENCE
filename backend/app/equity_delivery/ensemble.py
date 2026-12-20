"""Multi-Factor AI Ensemble scorer for Equity Delivery (Swing & Positional)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.equity_delivery.universe import FundamentalProfile


class DeliveryHorizon(StrEnum):
    SWING = "SWING"  # 3-15 days
    POSITIONAL = "POSITIONAL"  # 2-12 weeks
    BREAKOUT_RADAR = "BREAKOUT_RADAR"  # 1-10 days small/mid-cap pre-breakout momentum


@dataclass(frozen=True)
class FactorInputs:
    """Normalized [0, 100] factor sub-scores + context metadata for a candidate stock."""

    technical_score: float
    volume_delivery_score: float
    sector_regime_score: float
    fundamental_score: float
    news_sentiment_score: float | None  # None = no sentiment input (excluded, weights renormalized)
    regime_label: str = "NEUTRAL"
    supporting_evidence: tuple[str, ...] = ()
    risk_flags: tuple[str, ...] = ()
    nim_adjustment: float = 0.0
    nim_verdict: str | None = None
    nim_model_used: str | None = None
    catalyst_summary: str | None = None
    circuit_penalty: float = 0.0
    daily_change_pct: float = 0.0
    bb_width_pct: float | None = None
    volume_surge_ratio: float | None = None
    agent_committee: tuple[dict[str, Any], ...] = ()
    invalidation_rule: str = ""
    agreement_pct: float = 0.0
    contradictions: tuple[str, ...] = ()
    live_news: tuple[dict[str, Any], ...] = ()
    social_metrics: dict[str, Any] | None = None
    mtf: dict[str, Any] | None = None
    delivery_pct: float | None = None
    delivery_source: str = "CANDLE_PROXY"
    ml_win_prob_pct: float | None = None
    ml_quality_delta: float = 0.0
    ml_model_active: bool = False
    ml_top_drivers: tuple[dict[str, Any], ...] = ()
    # Advanced upgrade context (display + ledger; gates live in trade plans).
    rs_rank_pct: float | None = None
    rs_vs_nifty: float | None = None
    accumulation_score: float | None = None
    accumulation_flag: bool = False
    universe_tier: str = "WATCH_ONLY"
    regime_state: str = "UNAVAILABLE"


@dataclass(frozen=True)
class FactorBreakdown:
    technical: float
    volume_delivery: float
    sector_regime: float
    fundamental: float
    news_sentiment: float | None  # None = factor excluded (no sentiment input)
    nim_adjustment: float = 0.0
    regime_label: str = "NEUTRAL"

    def to_dict(self) -> dict[str, Any]:
        return {
            "technical": round(self.technical, 2),
            "volume_delivery": round(self.volume_delivery, 2),
            "sector_regime": round(self.sector_regime, 2),
            "fundamental": round(self.fundamental, 2),
            "news_sentiment": round(self.news_sentiment, 2) if self.news_sentiment is not None else None,
            "nim_adjustment": round(self.nim_adjustment, 2),
            "regime_label": self.regime_label,
        }


@dataclass(frozen=True)
class DeliverySignalScore:
    symbol: str
    sector: str
    horizon: DeliveryHorizon
    ai_score: float
    conviction: str  # HIGH | MEDIUM | LOW
    factors: FactorBreakdown
    rationale: str
    ai_thesis: dict[str, Any] = field(default_factory=dict)


# Horizon-specific ensemble weights (must sum to 1.0)
HORIZON_WEIGHTS: dict[DeliveryHorizon, dict[str, float]] = {
    DeliveryHorizon.SWING: {
        "technical": 0.35,
        "volume_delivery": 0.25,
        "sector_regime": 0.15,
        "fundamental": 0.10,
        "news_sentiment": 0.15,
    },
    DeliveryHorizon.POSITIONAL: {
        "technical": 0.20,
        "volume_delivery": 0.15,
        "sector_regime": 0.20,
        "fundamental": 0.30,
        "news_sentiment": 0.15,
    },
    DeliveryHorizon.BREAKOUT_RADAR: {
        "technical": 0.30,
        "volume_delivery": 0.30,
        "sector_regime": 0.15,
        "fundamental": 0.05,
        "news_sentiment": 0.20,
    },
}


def _clamp(value: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, float(value)))


class MultiFactorDeliveryEnsemble:
    """Combines Technical, Volume/Delivery%, Sector/Regime, Fundamental, and News/Sentiment + AI Meta-Scoring."""

    def score_candidate(
        self,
        symbol: str,
        sector: str,
        horizon: DeliveryHorizon,
        inputs: FactorInputs,
        *,
        weights_override: dict[str, float] | None = None,
    ) -> DeliverySignalScore:
        weights = weights_override or HORIZON_WEIGHTS[horizon]
        t = _clamp(inputs.technical_score)
        v = _clamp(inputs.volume_delivery_score)
        s = _clamp(inputs.sector_regime_score)
        f = _clamp(inputs.fundamental_score)
        # No sentiment input -> exclude the factor and renormalize weights
        # instead of scoring a fabricated neutral.
        n = _clamp(inputs.news_sentiment_score) if inputs.news_sentiment_score is not None else None

        factor_values: dict[str, float | None] = {
            "technical": t,
            "volume_delivery": v,
            "sector_regime": s,
            "fundamental": f,
            "news_sentiment": n,
        }
        active = {k: val for k, val in factor_values.items() if val is not None}
        weight_total = sum(weights[k] for k in active) or 1.0
        raw_score = sum(float(active[k]) * weights[k] for k in active) / weight_total

        # Confluence bonus when >= 4 factors align strongly (>= 70), penalty when overextended or event-blocked
        strong_count = sum(1 for val in active.values() if val >= 70.0)
        weak_count = sum(1 for val in active.values() if val < 45.0)
        confluence_delta = (4.0 if strong_count >= 4 else (2.0 if strong_count == 3 else 0.0)) - (
            5.0 if weak_count >= 2 else 0.0
        )

        nim_adj = max(-12.0, min(12.0, float(inputs.nim_adjustment)))
        ml_delta = max(-8.0, min(8.0, float(inputs.ml_quality_delta))) if inputs.ml_model_active else 0.0
        circuit_pen = max(0.0, min(25.0, float(inputs.circuit_penalty)))
        ai_score = round(_clamp(raw_score + confluence_delta + nim_adj + ml_delta - circuit_pen), 2)

        if ai_score >= 75.0:
            conviction = "HIGH"
        elif ai_score >= 58.0:
            conviction = "MEDIUM"
        else:
            conviction = "LOW"

        driver_rows = [
            ("Technical", t),
            ("Delivery/Vol", v),
            ("Sector/Regime", s),
            ("Fundamentals", f),
        ]
        if n is not None:
            driver_rows.append(("Sentiment", n))
        top_drivers = sorted(driver_rows, key=lambda x: x[1], reverse=True)[:2]

        catalyst_note = f" {inputs.catalyst_summary}" if inputs.catalyst_summary else ""
        rationale = (
            f"{horizon.value} AI Score {ai_score}/100 ({conviction}). "
            f"Regime: {inputs.regime_label}. Top drivers: {top_drivers[0][0]} ({top_drivers[0][1]:.0f}), "
            f"{top_drivers[1][0]} ({top_drivers[1][1]:.0f}).{catalyst_note}"
        ).strip()

        default_verdict = (
            "STRONG_BUY" if ai_score >= 78 else ("ACCUMULATE" if ai_score >= 65 else "WATCH")
        )
        ai_thesis = {
            "supporting_evidence": list(inputs.supporting_evidence),
            "risk_flags": list(inputs.risk_flags),
            "catalyst_summary": inputs.catalyst_summary or "",
            "ai_verdict": inputs.nim_verdict or default_verdict,
            "nim_model_used": inputs.nim_model_used,
            "confluence_factors": strong_count,
            "daily_change_pct": round(inputs.daily_change_pct, 2),
            "bb_width_pct": inputs.bb_width_pct,
            "volume_surge_ratio": inputs.volume_surge_ratio,
            "circuit_guarded": circuit_pen > 0.0,
            "invalidation_rule": inputs.invalidation_rule,
            "agreement_pct": round(inputs.agreement_pct, 1),
            "contradictions": list(inputs.contradictions),
            "live_news": list(inputs.live_news),
            "social_metrics": inputs.social_metrics or {},
            "mtf": inputs.mtf or {},
            "delivery_pct": round(inputs.delivery_pct, 2) if inputs.delivery_pct is not None else None,
            "delivery_source": inputs.delivery_source,
            "ml_win_prob_pct": round(inputs.ml_win_prob_pct, 2) if inputs.ml_win_prob_pct is not None else None,
            "ml_quality_delta": round(inputs.ml_quality_delta, 2),
            "ml_model_active": bool(inputs.ml_model_active),
            "ml_top_drivers": list(inputs.ml_top_drivers),
            "agent_committee": list(inputs.agent_committee),
            "rs_rank_pct": inputs.rs_rank_pct,
            "rs_vs_nifty": inputs.rs_vs_nifty,
            "accumulation_score": inputs.accumulation_score,
            "accumulation_flag": inputs.accumulation_flag,
            "universe_tier": inputs.universe_tier,
            "regime_state": inputs.regime_state,
            "factor_weights_source": "precision_ledger" if weights_override else "base",
        }

        return DeliverySignalScore(
            symbol=symbol,
            sector=sector,
            horizon=horizon,
            ai_score=ai_score,
            conviction=conviction,
            factors=FactorBreakdown(
                technical=t,
                volume_delivery=v,
                sector_regime=s,
                fundamental=f,
                news_sentiment=n,
                nim_adjustment=nim_adj,
                regime_label=inputs.regime_label,
            ),
            rationale=rationale,
            ai_thesis=ai_thesis,
        )

    @staticmethod
    def compute_technical_score(
        price: float,
        ema20: float,
        ema50: float,
        ema200: float,
        rsi14: float,
        *,
        adx14: float | None = None,
        macd_hist: float | None = None,
        supertrend_dir: str | None = None,
        breakout_signal: str | None = None,
    ) -> float:
        """Compute normalized [0, 100] technical score from multi-EMA trend, RSI, ADX, MACD & breakout."""
        score = 45.0
        if price > ema20 > ema50:
            score += 18.0
        elif price > ema50:
            score += 9.0
        else:
            score -= 14.0

        if price > ema200:
            score += 12.0
        else:
            score -= 8.0

        # Sweet-spot RSI for delivery entries (50-68)
        if 50.0 <= rsi14 <= 68.0:
            score += 12.0
        elif 42.0 <= rsi14 < 50.0:
            score += 5.0
        elif rsi14 > 78.0:
            score -= 12.0
        elif rsi14 < 32.0:
            score -= 6.0

        if adx14 is not None:
            if adx14 >= 25.0 and price > ema20:
                score += 7.0
            elif adx14 < 15.0:
                score -= 4.0

        if macd_hist is not None and macd_hist > 0:
            score += 5.0

        if supertrend_dir == "BULLISH":
            score += 5.0
        elif supertrend_dir == "BEARISH":
            score -= 7.0

        if breakout_signal in {"BULLISH_BREAKOUT", "SUPPORT_RETEST"}:
            score += 7.0
        elif breakout_signal == "BEARISH_BREAKDOWN":
            score -= 12.0

        return _clamp(score)

    @staticmethod
    def compute_volume_delivery_score(
        delivery_pct: float,
        avg_delivery_pct_20d: float,
        volume_ratio: float,
        *,
        up_down_volume_ratio: float = 1.0,
    ) -> float:
        """Compute normalized [0, 100] score from Delivery%, volume expansion, and accumulation."""
        score = 42.0
        if avg_delivery_pct_20d > 0:
            del_ratio = delivery_pct / avg_delivery_pct_20d
            if del_ratio >= 1.35:
                score += 26.0
            elif del_ratio >= 1.10:
                score += 15.0
            elif del_ratio < 0.85:
                score -= 10.0

        if volume_ratio >= 1.6:
            score += 20.0
        elif volume_ratio >= 1.15:
            score += 11.0
        elif volume_ratio < 0.7:
            score -= 6.0

        if up_down_volume_ratio >= 1.35:
            score += 12.0
        elif up_down_volume_ratio >= 1.10:
            score += 6.0
        elif up_down_volume_ratio < 0.8:
            score -= 8.0

        return _clamp(score)

    @staticmethod
    def compute_fundamental_score(profile: FundamentalProfile) -> float:
        """Compute normalized [0, 100] fundamental quality + growth + valuation score."""
        score = 45.0
        if profile.roe_pct >= 22.0:
            score += 18.0
        elif profile.roe_pct >= 15.0:
            score += 12.0
        elif profile.roe_pct < 10.0:
            score -= 8.0

        if profile.debt_to_equity <= 0.25:
            score += 12.0
        elif profile.debt_to_equity <= 0.8:
            score += 6.0
        elif profile.debt_to_equity > 1.8:
            score -= 6.0

        if profile.eps_growth_yoy_pct >= 22.0:
            score += 18.0
        elif profile.eps_growth_yoy_pct >= 14.0:
            score += 11.0
        elif profile.eps_growth_yoy_pct < 8.0:
            score -= 8.0

        if profile.pe_vs_sector_ratio <= 0.88:
            score += 10.0
        elif profile.pe_vs_sector_ratio <= 1.02:
            score += 4.0
        elif profile.pe_vs_sector_ratio >= 1.20:
            score -= 6.0

        return _clamp(score)

    @staticmethod
    def compute_breakout_radar_score(
        price: float,
        ema20: float,
        ema50: float,
        rsi14: float,
        *,
        bb_width_pct: float | None = None,
        volume_ratio: float = 1.0,
        range_position_20d: float = 0.5,
        breakout_signal: str | None = None,
        daily_change_pct: float = 0.0,
    ) -> float:
        """Score pre-circuit Volatility Contraction (VCP) + early breakout readiness."""
        score = 40.0
        # Tight consolidation base (BB squeeze) before expansion
        if bb_width_pct is not None:
            if bb_width_pct <= 6.5:
                score += 18.0
            elif bb_width_pct <= 11.0:
                score += 11.0
            elif bb_width_pct > 24.0:
                score -= 8.0

        # Price hugging upper range / breaking resistance while above EMA20 & EMA50
        if price > ema20 >= ema50 * 0.98:
            score += 14.0
        elif price > ema50:
            score += 7.0
        else:
            score -= 10.0

        if range_position_20d >= 0.82:
            score += 12.0
        elif range_position_20d >= 0.65:
            score += 7.0

        if breakout_signal in {"BULLISH_BREAKOUT", "SUPPORT_RETEST"}:
            score += 10.0

        if volume_ratio >= 2.2:
            score += 12.0
        elif volume_ratio >= 1.4:
            score += 7.0

        # Optimal pre-circuit momentum window (54-74 RSI, not already halted/exhausted)
        if 54.0 <= rsi14 <= 74.0:
            score += 8.0
        elif rsi14 > 84.0:
            score -= 10.0

        # Early-day move (+1.5% to +6.5%): sweet spot before hitting 10% upper circuit
        if 1.2 <= daily_change_pct <= 6.5:
            score += 6.0
        elif daily_change_pct >= 7.5:
            score -= 12.0

        return _clamp(score)
