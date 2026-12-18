"""AI Equity Delivery universe scanner powered by MarketDataService, Indicators, Regimes, Intel & NVIDIA NIM."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from dataclasses import dataclass, replace
from typing import Any

import numpy as np
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.nim.client import NvidiaNIMClient
from app.brokers.base import BrokerAdapter, BrokerCandle
from app.core.cache import shared_cache
from app.core.config import DataProvenance, get_settings
from app.core.exceptions import BrokerError
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.equity_delivery.agents import CommitteeEvaluation, DeliveryAgentOrchestrator
from app.equity_delivery.ensemble import (
    DeliveryHorizon,
    DeliverySignalScore,
    FactorInputs,
    MultiFactorDeliveryEnsemble,
    _clamp,
)
from app.equity_delivery.market_enrichment import LiveFundamentalFetcher, NSEDeliveryFetcher
from app.equity_delivery.mtf import analyze_weekly_daily_mtf
from app.equity_delivery.risk_manager import DeliveryRiskManager, DeliveryRiskPlan
from app.equity_delivery.sentiment_feeds import NewsAndSocialBundle, NewsAndSocialCollector
from app.equity_delivery.universe import EquityCandidate, get_delivery_universe
from app.indicators.engine import (
    calculate_indicators,
    compute_ema_series,
    split_closed_and_forming_bars,
)
from app.intel.service import get_intel_context
from app.market_data.ingestion.service import MarketDataService
from app.ml.features import extract_delivery_features_from_inputs
from app.ml.models import get_delivery_meta_model
from app.regimes.classifier import classify_market_regime

logger = get_logger(__name__)


@dataclass(frozen=True)
class DeliveryScanResult:
    score: DeliverySignalScore
    risk_plan: DeliveryRiskPlan
    trading_symbol: str = ""
    exchange: str = "NSE"
    symbol_token: str = ""
    data_provenance: str = "PAPER"


class EquityDeliveryScanner:
    """Scans Nifty 200 + custom watchlist and ranks Equity Delivery opportunities."""

    def __init__(
        self,
        ensemble: MultiFactorDeliveryEnsemble | None = None,
        risk_manager: DeliveryRiskManager | None = None,
        nim_client: NvidiaNIMClient | None = None,
        orchestrator: DeliveryAgentOrchestrator | None = None,
        sentiment_collector: NewsAndSocialCollector | None = None,
        delivery_fetcher: NSEDeliveryFetcher | None = None,
        fundamental_fetcher: LiveFundamentalFetcher | None = None,
    ) -> None:
        self.ensemble = ensemble or MultiFactorDeliveryEnsemble()
        self.risk_manager = risk_manager or DeliveryRiskManager()
        self.nim_client = nim_client or NvidiaNIMClient()
        self.orchestrator = orchestrator or DeliveryAgentOrchestrator(self.nim_client)
        self.sentiment_collector = sentiment_collector or NewsAndSocialCollector()
        self.delivery_fetcher = delivery_fetcher or NSEDeliveryFetcher()
        self.fundamental_fetcher = fundamental_fetcher or LiveFundamentalFetcher()

    def scan(
        self,
        horizon: DeliveryHorizon = DeliveryHorizon.SWING,
        custom_watchlist: list[str] | None = None,
        sector_filter: str | None = None,
        min_score: float = 65.0,
        limit: int = 15,
    ) -> list[DeliveryScanResult]:
        """Synchronous deterministic fallback scan (useful for unit tests or offline previews)."""
        universe = get_delivery_universe(
            custom_watchlist=custom_watchlist,
            sector_filter=sector_filter,
            breakout_radar=(horizon == DeliveryHorizon.BREAKOUT_RADAR),
        )
        results: list[DeliveryScanResult] = []
        for candidate in universe:
            inputs, price, atr14 = self._extract_offline_features(candidate)
            signal_score = self.ensemble.score_candidate(
                symbol=candidate.symbol,
                sector=candidate.sector,
                horizon=horizon,
                inputs=inputs,
            )
            if signal_score.ai_score < min_score:
                continue
            risk_plan = self.risk_manager.build_risk_plan(
                entry_price=price,
                atr14=atr14,
                horizon=horizon,
                nifty_regime_label=inputs.regime_label,
            )
            results.append(
                DeliveryScanResult(
                    score=signal_score,
                    risk_plan=risk_plan,
                    trading_symbol=f"{candidate.symbol}-EQ",
                    exchange=candidate.exchange,
                    symbol_token="",
                    data_provenance=DataProvenance.PAPER.value,
                )
            )
        results.sort(key=lambda r: r.score.ai_score, reverse=True)
        return results[:limit]

    async def scan_live(
        self,
        db: AsyncSession,
        broker: BrokerAdapter,
        *,
        horizon: DeliveryHorizon = DeliveryHorizon.SWING,
        custom_watchlist: list[str] | None = None,
        sector_filter: str | None = None,
        min_score: float = 62.0,
        limit: int = 15,
        max_candidates: int = 40,
        use_nim_ai: bool = True,
    ) -> list[DeliveryScanResult]:
        """Run full data-driven AI Equity Delivery scan using live/mock broker, indicators, regimes, intel & NIM."""
        market_svc = MarketDataService(broker)
        await market_svc.ensure_instruments_synced(db)

        universe = get_delivery_universe(
            custom_watchlist=custom_watchlist,
            sector_filter=sector_filter,
            breakout_radar=(horizon == DeliveryHorizon.BREAKOUT_RADAR),
        )[:max_candidates]

        # 1. Macro Market Regime (NIFTY 1D) & Institutional FII/DII + Event Risk Context
        nifty_regime_label = "NEUTRAL"
        nifty_regime_score = 62.0
        nifty_ret_20d = 0.0
        with contextlib.suppress(Exception):
            _, nifty_bars = await market_svc.get_candles(db, "NIFTY", timeframe="1D", limit=90)
            if len(nifty_bars) >= 20:
                closed_only = get_settings().enforce_closed_bars_for_signals
                nifty_closed, _ = split_closed_and_forming_bars(nifty_bars, timeframe="1D")
                eff_nifty = nifty_closed if (closed_only and len(nifty_closed) >= 20) else nifty_bars
                nifty_ind = calculate_indicators(eff_nifty, timeframe="1D", closed_bars_only=closed_only)
                nifty_reg = classify_market_regime(nifty_ind)
                nifty_regime_label = nifty_reg.regime
                if nifty_reg.bias == "BULLISH":
                    nifty_regime_score = 78.0
                elif nifty_reg.bias == "BEARISH":
                    nifty_regime_score = 38.0
                else:
                    nifty_regime_score = 58.0
                c0 = float(eff_nifty[-20].close_price)
                c1 = float(eff_nifty[-1].close_price)
                if c0 > 0:
                    nifty_ret_20d = (c1 - c0) / c0

        intel_ctx: dict[str, Any] = {}
        delivery_map: dict[str, dict[str, Any]] = {}
        with contextlib.suppress(Exception):
            intel_ctx, delivery_map = await asyncio.gather(
                get_intel_context(db),
                self.delivery_fetcher.get_delivery_map(),
            )
        fii_bias = str((intel_ctx.get("fii_dii") or {}).get("net_bias") or "NEUTRAL").upper()
        event_risk_active = bool(intel_ctx.get("event_risk_active", False))

        avg_del = (
            round(sum(v["delivery_pct"] for v in delivery_map.values()) / max(1, len(delivery_map)), 1)
            if delivery_map
            else None
        )
        with contextlib.suppress(Exception):
            await shared_cache.set_json(
                "delivery:regime_ctx",
                {
                    "nifty_regime": nifty_regime_label,
                    "fii_bias": fii_bias,
                    "event_risk_active": event_risk_active,
                    "nse_bhav_symbols": len(delivery_map),
                    "avg_delivery_pct": avg_del,
                    "updated_at": utc_now().isoformat(),
                },
                ttl_seconds=3600,
            )

        # 2. Fetch candidate daily candles & compute quantitative multi-factor scores sequentially
        # (AsyncSession is not concurrency-safe across gathered tasks and Angel One historical is <=1 req/s).
        is_angel = getattr(broker, "adapter_name", "mock") == "angel_one"
        preliminary: list[tuple[EquityCandidate, FactorInputs, float, float, str, str, str]] = []
        consecutive_rl_failures = 0

        for cand in universe:
            try:
                inst, candles = await market_svc.get_candles(db, cand.symbol, timeframe="1D", limit=220)
                consecutive_rl_failures = 0
            except BrokerError as exc:
                if is_angel and exc.code in {"HTTP_403", "HTTP_429", "RATE_LIMITED"}:
                    consecutive_rl_failures += 1
                    if consecutive_rl_failures >= 5:
                        logger.warning(
                            "delivery_scan_aborted_rate_limit",
                            symbol=cand.symbol,
                            consecutive_failures=consecutive_rl_failures,
                        )
                        break
                continue
            except Exception as exc:
                logger.debug("delivery_candidate_candles_skipped", symbol=cand.symbol, error=str(exc))
                continue
            if len(candles) < 25:
                continue
            inputs, price, atr14, prov = self._compute_candidate_inputs(
                cand,
                candles,
                horizon=horizon,
                is_live_broker=is_angel,
                nifty_regime_label=nifty_regime_label,
                nifty_regime_score=nifty_regime_score,
                nifty_ret_20d=nifty_ret_20d,
                fii_bias=fii_bias,
                event_risk_active=event_risk_active,
                delivery_info=delivery_map.get(cand.symbol),
            )
            if inputs is None:
                continue
            preliminary.append(
                (cand, inputs, price, atr14, inst.trading_symbol, inst.token, prov)
            )

        # Score quantitatively first so NIM only reviews top candidates
        scored_pre: list[tuple[DeliverySignalScore, EquityCandidate, FactorInputs, float, float, str, str, str]] = []
        for cand, inputs, price, atr14, t_sym, tok, prov in preliminary:
            sig = self.ensemble.score_candidate(
                symbol=cand.symbol,
                sector=cand.sector,
                horizon=horizon,
                inputs=inputs,
            )
            scored_pre.append((sig, cand, inputs, price, atr14, t_sym, tok, prov))

        scored_pre.sort(key=lambda x: x[0].ai_score, reverse=True)
        top_slice = scored_pre[: min(len(scored_pre), 8)]

        # 3. Enrich live Fundamentals + collect live News/Social Sentiment + run 7-Agent Committee on top candidates
        live_funds = await asyncio.gather(
            *(
                self.fundamental_fetcher.get_fundamentals(cand.symbol, fallback=cand.fundamentals)
                for _, cand, _, _, _, _, _, _ in top_slice
            )
        )
        enriched_top: list[tuple[DeliverySignalScore, EquityCandidate, FactorInputs, float, float, str, str, str]] = []
        for idx, (sig, cand, inputs, price, atr14, t_sym, tok, prov) in enumerate(top_slice):
            fp = live_funds[idx]
            if fp is not None and fp != cand.fundamentals:
                cand = replace(cand, fundamentals=fp)
                inputs = replace(inputs, fundamental_score=self.ensemble.compute_fundamental_score(fp))
            enriched_top.append((sig, cand, inputs, price, atr14, t_sym, tok, prov))
        top_slice = enriched_top

        sentiment_bundles = await asyncio.gather(
            *(
                self.sentiment_collector.collect(
                    cand.symbol,
                    delivery_accumulation_score=inputs.volume_delivery_score,
                )
                for _, cand, inputs, _, _, _, _, _ in top_slice
            )
        )
        sentiment_map: dict[str, NewsAndSocialBundle] = {
            cand.symbol: sb for (_, cand, _, _, _, _, _, _), sb in zip(top_slice, sentiment_bundles, strict=False)
        }
        top_inputs_map: dict[str, FactorInputs] = {
            cand.symbol: inputs for _, cand, inputs, _, _, _, _, _ in top_slice
        }

        resolved_runtime = await self.orchestrator.resolve_runtime_profiles(db, use_nim_ai=use_nim_ai)
        comm_sem = asyncio.Semaphore(4)

        async def _eval_comm_item(
            cand: EquityCandidate, inputs: FactorInputs, price: float, atr14: float
        ) -> tuple[str, CommitteeEvaluation]:
            async with comm_sem:
                sb = sentiment_map.get(cand.symbol)
                blended_inputs = self._blend_sentiment_inputs(inputs, sb)
                blended_sig = self.ensemble.score_candidate(
                    symbol=cand.symbol,
                    sector=cand.sector,
                    horizon=horizon,
                    inputs=blended_inputs,
                )
                plan = self.risk_manager.build_risk_plan(
                    entry_price=price,
                    atr14=atr14,
                    horizon=horizon,
                    nifty_regime_label=nifty_regime_label,
                )
                comm_res = await self.orchestrator.evaluate_candidate(
                    db,
                    candidate=cand,
                    score=blended_sig,
                    inputs=blended_inputs,
                    risk_plan=plan,
                    horizon=horizon,
                    nifty_regime=nifty_regime_label,
                    fii_bias=fii_bias,
                    event_risk_active=event_risk_active,
                    sentiment_bundle=sb,
                    use_nim_ai=use_nim_ai,
                    resolved_runtime=resolved_runtime,
                )
                return cand.symbol, comm_res

        comm_pairs = await asyncio.gather(
            *(_eval_comm_item(cand, inputs, price, atr14) for _sig, cand, inputs, price, atr14, _, _, _ in top_slice)
        )
        committee_map: dict[str, CommitteeEvaluation] = dict(comm_pairs)

        final_results: list[DeliveryScanResult] = []
        for sig, cand, inputs, price, atr14, t_sym, tok, prov in scored_pre:
            comm = committee_map.get(cand.symbol)
            sb = sentiment_map.get(cand.symbol)
            active_inputs = top_inputs_map.get(cand.symbol, inputs)
            if comm is not None:
                refined_inputs = self._apply_committee_and_sentiment(active_inputs, comm, sb)
                sig = self.ensemble.score_candidate(
                    symbol=cand.symbol,
                    sector=cand.sector,
                    horizon=horizon,
                    inputs=refined_inputs,
                )

            if sig.ai_score < min_score:
                continue

            risk_plan = self.risk_manager.build_risk_plan(
                entry_price=price,
                atr14=atr14,
                horizon=horizon,
                nifty_regime_label=inputs.regime_label,
            )
            final_results.append(
                DeliveryScanResult(
                    score=sig,
                    risk_plan=risk_plan,
                    trading_symbol=t_sym,
                    exchange=cand.exchange,
                    symbol_token=tok,
                    data_provenance=prov,
                )
            )

        final_results.sort(key=lambda r: r.score.ai_score, reverse=True)
        return final_results[:limit]

    async def analyze_single_symbol(
        self,
        db: AsyncSession,
        broker: BrokerAdapter,
        *,
        symbol: str,
        horizon: DeliveryHorizon = DeliveryHorizon.SWING,
        use_nim_ai: bool = True,
        refresh_sentiment: bool = False,
    ) -> DeliveryScanResult:
        """Analyze any NSE equity symbol using live News/Social feeds and all 7 Delivery AI Agents."""
        clean_sym = symbol.strip().upper().removesuffix("-EQ")
        if not refresh_sentiment:
            results = await self.scan_live(
                db,
                broker,
                horizon=horizon,
                custom_watchlist=[clean_sym],
                min_score=0.0,
                limit=40,
                max_candidates=50,
                use_nim_ai=use_nim_ai,
            )
            for res in results:
                if res.score.symbol == clean_sym and res.score.ai_thesis.get("agent_committee"):
                    return res

        # Direct evaluation with live Delivery%, Fundamentals, News & Social fetch
        market_svc = MarketDataService(broker)
        await market_svc.ensure_instruments_synced(db)
        pool = get_delivery_universe(custom_watchlist=[clean_sym], breakout_radar=True)
        cand = next(
            (c for c in pool if c.symbol == clean_sym),
            EquityCandidate(symbol=clean_sym, sector="Watchlist", min_avg_turnover_cr=5.0),
        )
        (inst, candles), delivery_map, live_fp = await asyncio.gather(
            market_svc.get_candles(db, clean_sym, timeframe="1D", limit=220),
            self.delivery_fetcher.get_delivery_map(),
            self.fundamental_fetcher.get_fundamentals(clean_sym, fallback=cand.fundamentals),
        )
        if live_fp is not None:
            cand = replace(cand, fundamentals=live_fp)
        inputs, price, atr14, prov = self._compute_candidate_inputs(
            cand,
            candles,
            horizon=horizon,
            is_live_broker=False,
            nifty_regime_label="NEUTRAL",
            nifty_regime_score=60.0,
            nifty_ret_20d=0.0,
            fii_bias="NEUTRAL",
            event_risk_active=False,
            delivery_info=delivery_map.get(cand.symbol),
        )
        assert inputs is not None
        sb = await self.sentiment_collector.collect(
            cand.symbol,
            force_refresh=refresh_sentiment,
            delivery_accumulation_score=inputs.volume_delivery_score,
        )
        blended_inputs = self._blend_sentiment_inputs(inputs, sb)
        sig = self.ensemble.score_candidate(
            symbol=cand.symbol,
            sector=cand.sector,
            horizon=horizon,
            inputs=blended_inputs,
        )
        plan = self.risk_manager.build_risk_plan(entry_price=price, atr14=atr14, horizon=horizon)
        comm = await self.orchestrator.evaluate_candidate(
            db,
            candidate=cand,
            score=sig,
            inputs=blended_inputs,
            risk_plan=plan,
            horizon=horizon,
            nifty_regime="NEUTRAL",
            fii_bias="NEUTRAL",
            event_risk_active=False,
            sentiment_bundle=sb,
            use_nim_ai=use_nim_ai,
        )
        refined = self._apply_committee_and_sentiment(blended_inputs, comm, sb)
        final_sig = self.ensemble.score_candidate(
            symbol=cand.symbol,
            sector=cand.sector,
            horizon=horizon,
            inputs=refined,
        )
        return DeliveryScanResult(
            score=final_sig,
            risk_plan=plan,
            trading_symbol=inst.trading_symbol,
            exchange=inst.exchange,
            symbol_token=inst.token,
            data_provenance=prov,
        )

    @staticmethod
    def _blend_sentiment_inputs(
        inputs: FactorInputs,
        sb: NewsAndSocialBundle | None,
    ) -> FactorInputs:
        if sb is None or sb.source_status == "UNAVAILABLE":
            return inputs
        blended_sent = _clamp((inputs.news_sentiment_score * 0.35) + (sb.combined_sentiment_score * 0.65))
        return FactorInputs(
            technical_score=inputs.technical_score,
            volume_delivery_score=inputs.volume_delivery_score,
            sector_regime_score=inputs.sector_regime_score,
            fundamental_score=inputs.fundamental_score,
            news_sentiment_score=round(blended_sent, 2),
            regime_label=inputs.regime_label,
            supporting_evidence=inputs.supporting_evidence,
            risk_flags=inputs.risk_flags,
            catalyst_summary=inputs.catalyst_summary,
            circuit_penalty=inputs.circuit_penalty,
            daily_change_pct=inputs.daily_change_pct,
            bb_width_pct=inputs.bb_width_pct,
            volume_surge_ratio=inputs.volume_surge_ratio,
            mtf=inputs.mtf,
            delivery_pct=inputs.delivery_pct,
            delivery_source=inputs.delivery_source,
            ml_win_prob_pct=inputs.ml_win_prob_pct,
            ml_quality_delta=inputs.ml_quality_delta,
            ml_model_active=inputs.ml_model_active,
            ml_top_drivers=inputs.ml_top_drivers,
        )

    @classmethod
    def _apply_committee_and_sentiment(
        cls,
        inputs: FactorInputs,
        comm: CommitteeEvaluation,
        sb: NewsAndSocialBundle | None,
    ) -> FactorInputs:
        base = cls._blend_sentiment_inputs(inputs, sb)
        social_metrics = (
            {
                "news_score": sb.news_score,
                "social_score": sb.social_score,
                "buzz_score": sb.buzz_score,
                "news_count": sb.news_count,
                "social_mentions": sb.social_mentions,
                "reddit_mentions": sb.reddit_mentions,
                "stocktwits_mentions": sb.stocktwits_mentions,
                "hard_positive_catalyst": sb.hard_positive_catalyst,
                "hard_negative_catalyst": sb.hard_negative_catalyst,
                "pump_trap_risk": sb.pump_trap_risk,
                "hype_score": sb.hype_score,
                "source_status": sb.source_status,
                "social_posts": sb.social_posts[:4],
            }
            if sb is not None
            else {}
        )
        return FactorInputs(
            technical_score=base.technical_score,
            volume_delivery_score=base.volume_delivery_score,
            sector_regime_score=base.sector_regime_score,
            fundamental_score=base.fundamental_score,
            news_sentiment_score=base.news_sentiment_score,
            regime_label=base.regime_label,
            supporting_evidence=tuple(comm.supporting_evidence),
            risk_flags=tuple(comm.risk_flags),
            nim_adjustment=comm.adjustment,
            nim_verdict=comm.verdict,
            nim_model_used=comm.nim_model_used,
            catalyst_summary=comm.catalyst_summary or base.catalyst_summary,
            circuit_penalty=base.circuit_penalty,
            daily_change_pct=base.daily_change_pct,
            bb_width_pct=base.bb_width_pct,
            volume_surge_ratio=base.volume_surge_ratio,
            agent_committee=tuple(r.to_dict() for r in comm.reports),
            invalidation_rule=comm.invalidation_rule,
            agreement_pct=comm.agreement_pct,
            contradictions=tuple(comm.contradictions),
            live_news=tuple(sb.headlines[:5]) if sb is not None else (),
            social_metrics=social_metrics,
            mtf=base.mtf,
            delivery_pct=base.delivery_pct,
            delivery_source=base.delivery_source,
            ml_win_prob_pct=base.ml_win_prob_pct,
            ml_quality_delta=base.ml_quality_delta,
            ml_model_active=base.ml_model_active,
            ml_top_drivers=base.ml_top_drivers,
        )

    def _compute_candidate_inputs(
        self,
        candidate: EquityCandidate,
        candles: list[BrokerCandle],
        *,
        horizon: DeliveryHorizon = DeliveryHorizon.SWING,
        is_live_broker: bool = False,
        nifty_regime_label: str,
        nifty_regime_score: float,
        nifty_ret_20d: float,
        fii_bias: str,
        event_risk_active: bool,
        delivery_info: dict[str, Any] | None = None,
    ) -> tuple[FactorInputs | None, float, float, str]:
        raw_bars = sorted(candles, key=lambda c: c.candle_ts_utc)
        closed_only = get_settings().enforce_closed_bars_for_signals
        closed_bars, forming_bar = split_closed_and_forming_bars(raw_bars, timeframe="1D")
        bars = closed_bars if (closed_only and forming_bar is not None and len(closed_bars) >= 20) else raw_bars
        ind = calculate_indicators(bars, timeframe="1D", closed_bars_only=closed_only)
        closes = np.array([float(b.close_price) for b in bars], dtype=float)
        highs = np.array([float(b.high_price) for b in bars], dtype=float)
        lows = np.array([float(b.low_price) for b in bars], dtype=float)
        opens = np.array([float(b.open_price) for b in bars], dtype=float)
        vols = np.array([float(b.volume) for b in bars], dtype=float)

        price = float(ind.latest_close or closes[-1])
        prev_close = float(closes[-2]) if len(closes) >= 2 and closes[-2] > 0 else price
        daily_change_pct = ((price - prev_close) / prev_close) * 100.0 if prev_close > 0 else 0.0

        # Liquidity floor check on live broker feed (exclude illiquid operator traps)
        avg_turnover_cr = float(np.mean(closes[-20:] * vols[-20:])) / 1e7 if len(closes) >= 20 else 0.0
        if is_live_broker and avg_turnover_cr < candidate.min_avg_turnover_cr:
            return None, 0.0, 0.0, bars[-1].provenance.value

        ema20 = float(ind.ema_20 or price)
        ema50 = float(ind.ema_50 or ema20)
        ema200_series = compute_ema_series(closes, min(200, len(closes)))
        ema200 = float(ema200_series[-1]) if len(ema200_series) else ema50
        rsi14 = float(ind.rsi_14 or 50.0)
        atr14 = float(ind.atr_14 or (price * 0.015))
        adx14 = float(ind.adx_14) if ind.adx_14 is not None else None
        macd_hist = float(ind.macd_histogram) if ind.macd_histogram is not None else None
        vol_ratio = float(ind.volume_ratio or 1.0)
        bb_width = float(ind.bb_width_pct) if ind.bb_width_pct is not None else None

        # 20-day range position (0.0 at 20D low, 1.0 at 20D high)
        hi_20 = float(np.max(highs[-20:])) if len(highs) >= 20 else float(np.max(highs))
        lo_20 = float(np.min(lows[-20:])) if len(lows) >= 20 else float(np.min(lows))
        range_pos_20d = ((price - lo_20) / (hi_20 - lo_20)) if hi_20 > lo_20 else 0.5

        # Up-day vs down-day volume accumulation over last 15 sessions
        recent_n = min(15, len(bars))
        up_vol = float(np.sum(vols[-recent_n:][closes[-recent_n:] >= opens[-recent_n:]]))
        dn_vol = float(np.sum(vols[-recent_n:][closes[-recent_n:] < opens[-recent_n:]]))
        up_dn_ratio = (up_vol / max(1.0, dn_vol)) if dn_vol > 0 else 1.5
        # Use live NSE Bhavcopy Delivery% when available, else fallback to candle volume ratio proxy
        est_del_pct = min(78.0, 38.0 + (up_dn_ratio * 12.0))
        if delivery_info and delivery_info.get("delivery_pct") is not None:
            actual_del_pct = float(delivery_info["delivery_pct"])
            delivery_source = "NSE_BHAVCOPY"
        else:
            actual_del_pct = est_del_pct
            delivery_source = "CANDLE_PROXY"
        avg_del_pct = 44.0

        mtf = analyze_weekly_daily_mtf(bars, daily_price=price, daily_ema20=ema20)
        if horizon == DeliveryHorizon.BREAKOUT_RADAR:
            raw_tech = self.ensemble.compute_breakout_radar_score(
                price=price,
                ema20=ema20,
                ema50=ema50,
                rsi14=rsi14,
                bb_width_pct=bb_width,
                volume_ratio=vol_ratio,
                range_position_20d=range_pos_20d,
                breakout_signal=ind.breakout_signal,
                daily_change_pct=daily_change_pct,
            )
        else:
            raw_tech = self.ensemble.compute_technical_score(
                price=price,
                ema20=ema20,
                ema50=ema50,
                ema200=ema200,
                rsi14=rsi14,
                adx14=adx14,
                macd_hist=macd_hist,
                supertrend_dir=ind.supertrend_direction,
                breakout_signal=ind.breakout_signal,
            )
        tech_score = _clamp(raw_tech * 0.78 + mtf.mtf_score * 0.22)
        vol_del_score = self.ensemble.compute_volume_delivery_score(
            delivery_pct=actual_del_pct,
            avg_delivery_pct_20d=avg_del_pct,
            volume_ratio=vol_ratio,
            up_down_volume_ratio=up_dn_ratio,
        )

        # Stock 20-day relative strength vs NIFTY
        stock_ret_20d = (closes[-1] - closes[-20]) / closes[-20] if len(closes) >= 20 and closes[-20] > 0 else 0.0
        rel_strength = stock_ret_20d - nifty_ret_20d
        sector_score = _clamp(
            nifty_regime_score
            + (12.0 if rel_strength >= 0.03 else (6.0 if rel_strength > 0 else -8.0))
            + (6.0 if fii_bias == "BULLISH" else (-6.0 if fii_bias == "BEARISH" else 0.0))
        )

        fundamental_score = self.ensemble.compute_fundamental_score(candidate.fundamentals)

        # Institutional flow + momentum persistence + event risk sentiment baseline
        sentiment_score = _clamp(
            58.0
            + (10.0 if fii_bias == "BULLISH" else (-10.0 if fii_bias == "BEARISH" else 0.0))
            + (8.0 if ind.breakout_signal in {"BULLISH_BREAKOUT", "SUPPORT_RETEST"} else 0.0)
            + (6.0 if up_dn_ratio >= 1.25 else 0.0)
            - (12.0 if event_risk_active else 0.0)
        )

        evidence: list[str] = []
        flags: list[str] = []
        circuit_penalty = 0.0

        if horizon == DeliveryHorizon.BREAKOUT_RADAR:
            if bb_width is not None and bb_width <= 11.0:
                evidence.append(f"Tight VCP / BB Squeeze (width {bb_width:.1f}%)")
            if vol_ratio >= 1.4:
                evidence.append(f"Volume Surge {vol_ratio:.2f}x above 20D avg")
            if range_pos_20d >= 0.75:
                evidence.append(f"Testing 20D Range High ({range_pos_20d * 100:.0f}% percentile)")
            if daily_change_pct >= 14.0:
                circuit_penalty = 25.0
                flags.append(
                    f"CIRCUIT_PROXIMITY_GUARD: Up {daily_change_pct:+.1f}% today — near 20% upper circuit"
                )
            elif daily_change_pct >= 7.0:
                circuit_penalty = 15.0
                flags.append(
                    f"CIRCUIT_PROXIMITY_GUARD: Up {daily_change_pct:+.1f}% today — near 10% upper circuit"
                )
        else:
            if price > ema20 > ema50:
                evidence.append(f"Bullish EMA alignment (LTP ₹{price:.2f} > EMA20 > EMA50)")
            if price > ema200:
                evidence.append(f"Above 200-EMA long-term trend (₹{ema200:.2f})")

        if mtf.observations:
            evidence.append(mtf.observations[0])
        if delivery_source == "NSE_BHAVCOPY":
            evidence.append(f"NSE Delivery {actual_del_pct:.1f}% (Bhavcopy verified)")
        if up_dn_ratio >= 1.2:
            evidence.append(f"Accumulation volume ratio {up_dn_ratio:.2f}x on up-days")
        if rel_strength > 0.01:
            evidence.append(f"Outperforming NIFTY by +{rel_strength * 100:.1f}% over 20 sessions")
        if candidate.fundamentals.roe_pct >= 18.0:
            evidence.append(
                f"Strong ROE ({candidate.fundamentals.roe_pct:.1f}%) & "
                f"{candidate.fundamentals.eps_growth_yoy_pct:.1f}% EPS growth"
            )

        if rsi14 > 75.0:
            flags.append(f"Overbought RSI ({rsi14:.1f}) — watch for pullback entry")
        if event_risk_active:
            flags.append("High-impact macro event risk active today")
        if nifty_regime_label == "BEARISH_TREND":
            flags.append("Broad market NIFTY in bearish trend — keep tight ATR SL")

        ml_win_prob: float | None = None
        ml_delta = 0.0
        ml_active = False
        ml_drivers: tuple[dict[str, Any], ...] = ()
        if get_settings().ml_meta_filter_enabled:
            try:
                feat_vec, _ = extract_delivery_features_from_inputs(
                    price=price,
                    ema20=ema20,
                    ema50=ema50,
                    ema200=ema200,
                    weekly_daily_mtf=mtf.mtf_score,
                    rsi_14=rsi14,
                    adx_14=adx14,
                    bb_width_pct=bb_width,
                    atr_14=atr14,
                    volume_ratio=vol_ratio,
                    up_down_vol_ratio=up_dn_ratio,
                    delivery_pct=actual_del_pct,
                    range_pos_20d=range_pos_20d,
                    rs_vs_nifty_20d=rel_strength,
                    roe_pct=candidate.fundamentals.roe_pct,
                    debt_to_equity=candidate.fundamentals.debt_to_equity,
                    eps_growth_pct=candidate.fundamentals.eps_growth_yoy_pct,
                    pe_vs_sector=candidate.fundamentals.pe_vs_sector_ratio,
                    horizon=horizon.value,
                )
                ml_pred = get_delivery_meta_model().predict_one(feat_vec, fallback_prob_pct=55.0)
                ml_win_prob = ml_pred.win_prob_pct
                ml_delta = ml_pred.quality_delta
                ml_active = ml_pred.model_active
                ml_drivers = tuple(ml_pred.top_drivers)
                if ml_active and ml_win_prob is not None:
                    evidence.append(f"LightGBM calibrated probability {ml_win_prob:.1f}%")
            except Exception:
                pass

        provenance = bars[-1].provenance.value
        return (
            FactorInputs(
                technical_score=tech_score,
                volume_delivery_score=vol_del_score,
                sector_regime_score=sector_score,
                fundamental_score=fundamental_score,
                news_sentiment_score=sentiment_score,
                regime_label=nifty_regime_label,
                supporting_evidence=tuple(evidence),
                risk_flags=tuple(flags),
                catalyst_summary=f"20D RS {rel_strength * 100:+.1f}% vs NIFTY; FII/DII bias {fii_bias}.",
                circuit_penalty=circuit_penalty,
                daily_change_pct=daily_change_pct,
                bb_width_pct=round(bb_width, 2) if bb_width is not None else None,
                volume_surge_ratio=round(vol_ratio, 2),
                mtf=mtf.to_dict(),
                delivery_pct=round(actual_del_pct, 2),
                delivery_source=delivery_source,
                ml_win_prob_pct=ml_win_prob,
                ml_quality_delta=ml_delta,
                ml_model_active=ml_active,
                ml_top_drivers=ml_drivers,
            ),
            round(price, 2),
            round(atr14, 2),
            provenance,
        )

    def _extract_offline_features(
        self, candidate: EquityCandidate
    ) -> tuple[FactorInputs, float, float]:
        digest = int(hashlib.sha256(candidate.symbol.encode("utf-8")).hexdigest()[:8], 16)
        base_price = 450.0 + (digest % 3200)
        atr14 = round(base_price * (0.014 + ((digest % 12) * 0.001)), 2)

        tech = self.ensemble.compute_technical_score(
            price=base_price,
            ema20=base_price * (0.985 if digest % 3 != 0 else 1.01),
            ema50=base_price * (0.965 if digest % 4 != 0 else 1.02),
            ema200=base_price * 0.92,
            rsi14=52.0 + (digest % 18),
        )
        vol_del = self.ensemble.compute_volume_delivery_score(
            delivery_pct=48.0 + (digest % 25),
            avg_delivery_pct_20d=40.0 + (digest % 10),
            volume_ratio=1.15 + ((digest % 8) * 0.1),
        )
        sector_regime = 60.0 + (digest % 32)
        fundamental = self.ensemble.compute_fundamental_score(candidate.fundamentals)
        sentiment = 55.0 + ((digest >> 5) % 38)

        return (
            FactorInputs(
                technical_score=tech,
                volume_delivery_score=vol_del,
                sector_regime_score=sector_regime,
                fundamental_score=fundamental,
                news_sentiment_score=sentiment,
                regime_label="BULLISH_TREND",
            ),
            round(base_price, 2),
            atr14,
        )
