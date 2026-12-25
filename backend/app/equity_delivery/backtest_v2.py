"""Walk-forward Equity Delivery backtester (Layer 5).

Sequential out-of-sample simulation with point-in-time inputs only:
- Universe tier + liquidity computed from trailing data at each session.
- Regime and RS ranks computed from data available at each session.
- Trade plans built by the same builder the live scanner uses; entries
  fill on the next session only when the trigger actually fires inside
  the no-chase cap.
- Exits run through ``exit_ladder.advance_ladder`` — the identical state
  machine the live/paper monitor uses (sim/live parity), including
  gap-through-stop fills at the open.
- Full CNC costs (STT both sides, DP charge, stamp, exchange/SEBI/GST via
  ``calculate_cnc_charges``) plus slippage by liquidity tier.
- Factor weights refit quarterly from simulated outcomes to date
  (walk-forward calibration; no future information).
- Portfolio guardrails (heat/sector/count/cash/drawdown) applied to the
  simulated book.

Honest limitations (also returned in ``caveats``):
- The candidate universe is today's curated list: delisted/merged names
  are absent, so survivorship bias is mitigated by point-in-time tiering
  but not eliminated.
- Historical delivery-% series are not available to the simulator; the
  accumulation factor uses the volume-based score only.
- Corporate-action adjustment depends on fetched CA data; unadjusted
  series can distort returns around splits/bonuses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

import numpy as np

from app.brokers.base import BrokerCandle
from app.equity_delivery.ensemble import (
    HORIZON_WEIGHTS,
    DeliveryHorizon,
    MultiFactorDeliveryEnsemble,
)
from app.equity_delivery.exit_ladder import LadderBar, LadderState, advance_ladder, net_r_multiple
from app.equity_delivery.factor_ledger import (
    FactorOutcome,
    compute_factor_precision,
    precision_weighted_weights,
)
from app.equity_delivery.portfolio_risk import OpenRiskPosition, evaluate_portfolio_risk
from app.equity_delivery.regime import compute_regime
from app.equity_delivery.relative_strength import compute_rs_metrics, rank_percentiles
from app.equity_delivery.risk_manager import calculate_cnc_charges
from app.equity_delivery.trade_plan import (
    PLAN_TRIGGERED,
    PLAN_WAITING,
    build_trade_plan,
    evaluate_plan_trigger,
)
from app.equity_delivery.universe import EquityCandidate
from app.equity_delivery.universe_tiers import TIER_WATCH_ONLY, evaluate_universe_candidate
from app.indicators.engine import calculate_indicators, compute_ema_series

SLIPPAGE_BPS_BY_TIER = {"CORE": 5.0, "MOMENTUM": 10.0, "WATCH_ONLY": 20.0}
PROVEN_MIN_TRADES = 200
REFIT_EVERY_SESSIONS = 63


@dataclass
class SimTrade:
    symbol: str
    sector: str
    setup_type: str
    entry_date: str
    exit_date: str
    entry_price: float
    exit_price: float
    qty: int
    r_multiple: float
    return_pct: float
    pnl_inr: float
    exit_reason: str
    regime_state: str
    factor_scores: dict[str, float]
    hold_sessions: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "sector": self.sector,
            "setup_type": self.setup_type,
            "entry_date": self.entry_date,
            "exit_date": self.exit_date,
            "entry_price": round(self.entry_price, 2),
            "exit_price": round(self.exit_price, 2),
            "qty": self.qty,
            "r_multiple": round(self.r_multiple, 3),
            "return_pct": round(self.return_pct, 2),
            "pnl_inr": round(self.pnl_inr, 2),
            "exit_reason": self.exit_reason,
            "regime_state": self.regime_state,
            "hold_sessions": self.hold_sessions,
        }


@dataclass
class _OpenSim:
    candidate: EquityCandidate
    state: LadderState
    entry_date: str
    entry_idx: int
    setup_type: str
    regime_state: str
    factor_scores: dict[str, float]
    tier: str
    charges_inr: float = 0.0
    last_close: float = 0.0


@dataclass
class _PendingPlan:
    candidate: EquityCandidate
    plan: Any  # TradePlanDraft
    status: str = PLAN_WAITING
    sessions_waiting: int = 0
    factor_scores: dict[str, float] = field(default_factory=dict)
    regime_state: str = ""
    created_idx: int = 0


def _bar_date(bar: BrokerCandle) -> date:
    return bar.candle_ts_utc.date()


def _closes(bars: list[BrokerCandle]) -> list[float]:
    return [float(b.close_price) for b in bars]


def _slippage_price(price: float, tier: str, *, side: str) -> float:
    bps = SLIPPAGE_BPS_BY_TIER.get(tier, 10.0) / 10_000.0
    return round(price * (1.0 + bps) if side == "BUY" else price * (1.0 - bps), 2)


class WalkForwardDeliveryBacktester:
    def __init__(self, ensemble: MultiFactorDeliveryEnsemble | None = None) -> None:
        self.ensemble = ensemble or MultiFactorDeliveryEnsemble()

    def run(
        self,
        *,
        candidates: list[EquityCandidate],
        candles_by_symbol: dict[str, list[BrokerCandle]],
        nifty_candles: list[BrokerCandle],
        sector_candles: dict[str, list[BrokerCandle]] | None = None,
        horizon: DeliveryHorizon = DeliveryHorizon.SWING,
        capital_inr: float = 100_000.0,
        risk_pct: float = 0.01,
        min_actionable_score: float = 65.0,
        warmup_sessions: int = 140,
    ) -> dict[str, Any]:
        sector_candles = sector_candles or {}
        nifty_sorted = sorted(nifty_candles, key=lambda c: c.candle_ts_utc)
        nifty_dates = [_bar_date(b) for b in nifty_sorted]
        if len(nifty_sorted) < warmup_sessions + 10:
            return self._empty_result("Insufficient Nifty history for walk-forward simulation.")

        series: dict[str, dict[date, BrokerCandle]] = {}
        ordered: dict[str, list[BrokerCandle]] = {}
        for cand in candidates:
            bars = sorted(candles_by_symbol.get(cand.symbol, []), key=lambda c: c.candle_ts_utc)
            if len(bars) < 60:
                continue
            ordered[cand.symbol] = bars
            series[cand.symbol] = {_bar_date(b): b for b in bars}
        if not ordered:
            return self._empty_result("No candidate has enough candle history.")

        sector_series: dict[str, dict[date, BrokerCandle]] = {}
        for key, bars in sector_candles.items():
            sb = sorted(bars, key=lambda c: c.candle_ts_utc)
            sector_series[key] = {_bar_date(b): b for b in sb}

        trades: list[SimTrade] = []
        open_sims: dict[str, _OpenSim] = {}
        pending: dict[str, _PendingPlan] = {}
        outcomes: list[FactorOutcome] = []
        weights = dict(HORIZON_WEIGHTS[horizon])
        equity_points: list[float] = [capital_inr]
        realized_pnl = 0.0
        sessions_since_refit = 0

        def closes_upto(symbol: str, upto: date) -> list[float]:
            return [float(b.close_price) for b in ordered[symbol] if _bar_date(b) <= upto]

        def bars_upto(symbol: str, upto: date) -> list[BrokerCandle]:
            return [b for b in ordered[symbol] if _bar_date(b) <= upto]

        for idx in range(warmup_sessions, len(nifty_sorted)):
            today = nifty_dates[idx]
            nifty_closes = _closes(nifty_sorted[: idx + 1])
            regime = compute_regime(nifty_closes)

            # Quarterly walk-forward factor-weight refit (past outcomes only).
            sessions_since_refit += 1
            if sessions_since_refit >= REFIT_EVERY_SESSIONS and outcomes:
                weights = precision_weighted_weights(
                    dict(HORIZON_WEIGHTS[horizon]), compute_factor_precision(outcomes)
                )
                sessions_since_refit = 0

            # 1) Advance open positions through today's bar.
            for symbol in list(open_sims.keys()):
                sim = open_sims[symbol]
                bar = series[symbol].get(today)
                if bar is None:
                    continue
                sim.last_close = float(bar.close_price)
                ladder_bar = LadderBar(
                    open=float(bar.open_price),
                    high=float(bar.high_price),
                    low=float(bar.low_price),
                    close=float(bar.close_price),
                )
                actions = advance_ladder(sim.state, ladder_bar)
                for act in actions:
                    if act.kind in {"PARTIAL_EXIT", "FULL_EXIT"}:
                        fill = _slippage_price(act.price, sim.tier, side="SELL")
                        # Replace the ladder's gross fill with the slipped fill.
                        sim.state.fills[-1] = (act.qty, fill, act.reason)
                        sim.charges_inr += calculate_cnc_charges(act.qty, fill, "SELL")["total_charges"]
                if sim.state.closed:
                    r_mult = net_r_multiple(
                        entry_price=sim.state.entry_price,
                        r_unit=sim.state.r_unit,
                        qty_initial=sim.state.qty_initial,
                        fills=sim.state.fills,
                        total_charges_inr=sim.charges_inr,
                    )
                    gross_inr = sum((px - sim.state.entry_price) * q for q, px, _ in sim.state.fills)
                    pnl = round(gross_inr - sim.charges_inr, 2)
                    realized_pnl += pnl
                    exit_px = sim.state.fills[-1][1] if sim.state.fills else sim.last_close
                    trades.append(
                        SimTrade(
                            symbol=symbol,
                            sector=sim.candidate.sector,
                            setup_type=sim.setup_type,
                            entry_date=sim.entry_date,
                            exit_date=today.isoformat(),
                            entry_price=sim.state.entry_price,
                            exit_price=exit_px,
                            qty=sim.state.qty_initial,
                            r_multiple=r_mult,
                            return_pct=round(
                                (pnl / max(1.0, sim.state.entry_price * sim.state.qty_initial)) * 100.0, 2
                            ),
                            pnl_inr=pnl,
                            exit_reason=sim.state.fills[-1][2] if sim.state.fills else "CLOSED",
                            regime_state=sim.regime_state,
                            factor_scores=sim.factor_scores,
                            hold_sessions=sim.state.sessions_held,
                        )
                    )
                    for fname, fscore in sim.factor_scores.items():
                        outcomes.append(
                            FactorOutcome(fname, float(fscore), r_mult, r_mult > 0)
                        )
                    del open_sims[symbol]

            # 2) Evaluate pending plans against today's bar; enter on trigger.
            for symbol in list(pending.keys()):
                pp = pending[symbol]
                bar = series[symbol].get(today)
                if bar is None:
                    continue
                pp.sessions_waiting += 1
                new_status, _reason = evaluate_plan_trigger(
                    status=pp.status,
                    sessions_waiting=pp.sessions_waiting,
                    trigger_price=pp.plan.trigger_price,
                    no_chase_price=pp.plan.no_chase_price,
                    stop_loss=pp.plan.stop_loss,
                    bar_high=float(bar.high_price),
                    bar_low=float(bar.low_price),
                    bar_close=float(bar.close_price),
                )
                if new_status == PLAN_TRIGGERED:
                    fill = max(float(bar.open_price), pp.plan.trigger_price)
                    fill = _slippage_price(fill, pp.plan.universe_tier, side="BUY")
                    qty = pp.plan.suggested_qty
                    open_risk = [
                        OpenRiskPosition(
                            symbol=s.candidate.symbol,
                            sector=s.candidate.sector,
                            qty=s.state.qty_open,
                            entry_price=s.state.entry_price,
                            current_price=s.last_close or s.state.entry_price,
                            stop_loss=s.state.stop,
                        )
                        for s in open_sims.values()
                    ]
                    decision = evaluate_portfolio_risk(
                        capital_inr=capital_inr,
                        open_positions=open_risk,
                        equity_points=equity_points,
                        proposed_sector=pp.candidate.sector,
                        proposed_risk_inr=qty * pp.plan.r_unit,
                        proposed_value_inr=qty * fill,
                    )
                    if decision.allowed and qty >= 1 and symbol not in open_sims:
                        state = LadderState(
                            entry_price=fill,
                            initial_stop=pp.plan.stop_loss,
                            qty_initial=qty,
                            atr=pp.plan.atr_14,
                            time_stop_sessions=10 if horizon != DeliveryHorizon.POSITIONAL else 20,
                            max_sessions=15 if horizon != DeliveryHorizon.POSITIONAL else 55,
                        )
                        sim = _OpenSim(
                            candidate=pp.candidate,
                            state=state,
                            entry_date=today.isoformat(),
                            entry_idx=idx,
                            setup_type=pp.plan.setup_type,
                            regime_state=pp.regime_state,
                            factor_scores=pp.factor_scores,
                            tier=pp.plan.universe_tier,
                            last_close=float(bar.close_price),
                        )
                        sim.charges_inr += calculate_cnc_charges(qty, fill, "BUY")["total_charges"]
                        open_sims[symbol] = sim
                    del pending[symbol]
                elif new_status != PLAN_WAITING:
                    del pending[symbol]

            # 3) Build new plans from today's close (point-in-time inputs).
            rs_inputs = []
            per_symbol: dict[str, dict[str, Any]] = {}
            for cand in candidates:
                if cand.symbol not in ordered or cand.symbol in open_sims or cand.symbol in pending:
                    continue
                bars = bars_upto(cand.symbol, today)
                if len(bars) < 130:
                    continue
                closes = _closes(bars)
                sector_closes = None
                if cand.sector_index in sector_series:
                    sector_closes = [
                        float(b.close_price)
                        for d, b in sorted(sector_series[cand.sector_index].items())
                        if d <= today
                    ]
                rs = compute_rs_metrics(cand.symbol, closes, nifty_closes, sector_closes)
                rs_inputs.append(rs)
                per_symbol[cand.symbol] = {"cand": cand, "bars": bars, "closes": closes, "rs": rs}
            ranks = rank_percentiles(rs_inputs)

            for symbol, ctx in per_symbol.items():
                eval_cand: EquityCandidate = ctx["cand"]
                eval_bars: list[BrokerCandle] = ctx["bars"]
                eval_closes: list[float] = ctx["closes"]
                verdict = evaluate_universe_candidate(
                    eval_cand,
                    closes=eval_closes,
                    volumes=[float(b.volume) for b in eval_bars],
                    surveillance_status="UNAVAILABLE",
                )
                ind = calculate_indicators(eval_bars[-120:], timeframe="1D")
                price = eval_closes[-1]
                ema20 = float(ind.ema_20 or price)
                ema50 = float(ind.ema_50 or ema20)
                ema200_arr = compute_ema_series(np.asarray(eval_closes, dtype=np.float64), min(200, len(eval_closes)))
                ema200 = float(ema200_arr[-1]) if len(ema200_arr) else ema50
                atr14 = float(ind.atr_14 or price * 0.015)
                tech = self.ensemble.compute_technical_score(
                    price=price,
                    ema20=ema20,
                    ema50=ema50,
                    ema200=ema200,
                    rsi14=float(ind.rsi_14 or 50.0),
                    adx14=float(ind.adx_14) if ind.adx_14 is not None else None,
                    macd_hist=float(ind.macd_histogram) if ind.macd_histogram is not None else None,
                    supertrend_dir=ind.supertrend_direction,
                    breakout_signal=ind.breakout_signal,
                )
                vol_ratio = float(ind.volume_ratio or 1.0)
                vol_del = self.ensemble.compute_volume_delivery_score(
                    delivery_pct=44.0,
                    avg_delivery_pct_20d=44.0,
                    volume_ratio=vol_ratio,
                )
                fund = self.ensemble.compute_fundamental_score(eval_cand.fundamentals)
                sector_score = 78.0 if regime.state == "RISK_ON" else (38.0 if regime.state == "RISK_OFF" else 58.0)
                factor_scores = {
                    "technical": tech,
                    "volume_delivery": vol_del,
                    "sector_regime": sector_score,
                    "fundamental": fund,
                }
                active_w = {k: weights[k] for k in factor_scores}
                w_total = sum(active_w.values()) or 1.0
                ai_score = round(sum(factor_scores[k] * active_w[k] for k in factor_scores) / w_total, 2)

                open_risk = [
                    OpenRiskPosition(
                        symbol=s.candidate.symbol,
                        sector=s.candidate.sector,
                        qty=s.state.qty_open,
                        entry_price=s.state.entry_price,
                        current_price=s.last_close or s.state.entry_price,
                        stop_loss=s.state.stop,
                    )
                    for s in open_sims.values()
                ]
                pf = evaluate_portfolio_risk(
                    capital_inr=capital_inr,
                    open_positions=open_risk,
                    equity_points=equity_points,
                )
                plan = build_trade_plan(
                    symbol=symbol,
                    sector=cand.sector,
                    horizon=horizon.value,
                    price=price,
                    closes=closes,
                    highs=[float(b.high_price) for b in bars],
                    lows=[float(b.low_price) for b in bars],
                    ema20=ema20,
                    ema50=ema50,
                    atr14=atr14,
                    universe_tier=verdict.tier,
                    universe_vetoes=verdict.veto_reasons if verdict.tier == TIER_WATCH_ONLY else (),
                    regime_state=regime.state,
                    regime_allows_longs=regime.allows_new_longs,
                    regime_size_multiplier=regime.size_multiplier,
                    rs_rank_pct=ranks.get(symbol),
                    accumulation_flag=False,
                    event_blackout_reason="",
                    ai_score=ai_score,
                    min_actionable_score=min_actionable_score,
                    capital_inr=capital_inr,
                    risk_pct=risk_pct,
                    portfolio_size_multiplier=pf.size_multiplier,
                    available_cash_inr=capital_inr * (pf.cash_reserve_pct / 100.0),
                    today=today,
                )
                if plan.actionable:
                    pending[symbol] = _PendingPlan(
                        candidate=cand,
                        plan=plan,
                        factor_scores=factor_scores,
                        regime_state=regime.state,
                        created_idx=idx,
                    )

            unrealized = sum(
                (s.last_close - s.state.entry_price) * s.state.qty_open for s in open_sims.values()
            )
            equity_points.append(capital_inr + realized_pnl + unrealized)

        return self._summarize(trades, equity_points, capital_inr)

    def _empty_result(self, note: str) -> dict[str, Any]:
        return {
            "total_trades": 0,
            "expectancy_r": 0.0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "max_drawdown_pct": 0.0,
            "proven": False,
            "caveats": [note],
            "by_factor_bucket": [],
            "by_regime": [],
            "trades": [],
        }

    def _summarize(
        self, trades: list[SimTrade], equity_points: list[float], capital_inr: float
    ) -> dict[str, Any]:
        caveats = [
            "Universe is today's curated list: delisted/merged names are absent "
            "(survivorship bias mitigated by point-in-time tiering, not eliminated).",
            "Historical delivery-% series unavailable in simulation; accumulation "
            "factor uses volume-based scoring only.",
            "Corporate-action adjustment depends on fetched CA data; unadjusted "
            "series can distort returns around splits/bonuses.",
            f"Parameters are called proven only at >= {PROVEN_MIN_TRADES} trades.",
        ]
        if not trades:
            out = self._empty_result("No actionable plans triggered in the simulation window.")
            out["caveats"] = caveats
            return out
        wins = [t for t in trades if t.r_multiple > 0]
        gross_win = sum(t.pnl_inr for t in wins)
        gross_loss = abs(sum(t.pnl_inr for t in trades if t.pnl_inr < 0))
        from app.equity_delivery.portfolio_risk import compute_drawdown_pct

        by_bucket: dict[str, list[float]] = {}
        for t in trades:
            for fname, fscore in t.factor_scores.items():
                from app.equity_delivery.factor_ledger import bucket_for_score

                key = f"{fname}:{bucket_for_score(float(fscore))}"
                by_bucket.setdefault(key, []).append(t.r_multiple)
        by_regime_map: dict[str, list[float]] = {}
        for t in trades:
            by_regime_map.setdefault(t.regime_state, []).append(t.r_multiple)

        return {
            "total_trades": len(trades),
            "expectancy_r": round(sum(t.r_multiple for t in trades) / len(trades), 3),
            "win_rate_pct": round((len(wins) / len(trades)) * 100.0, 1),
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else round(max(1.0, gross_win), 2),
            "max_drawdown_pct": compute_drawdown_pct(equity_points),
            "total_return_pct": (
                round(((equity_points[-1] - capital_inr) / capital_inr) * 100.0, 2) if equity_points else 0.0
            ),
            "proven": len(trades) >= PROVEN_MIN_TRADES,
            "caveats": caveats,
            "by_factor_bucket": [
                {
                    "bucket": key,
                    "trades": len(vals),
                    "expectancy_r": round(sum(vals) / len(vals), 3),
                }
                for key, vals in sorted(by_bucket.items())
            ],
            "by_regime": [
                {
                    "regime": key,
                    "trades": len(vals),
                    "expectancy_r": round(sum(vals) / len(vals), 3),
                }
                for key, vals in sorted(by_regime_map.items())
            ],
            "trades": [t.to_dict() for t in trades],
        }
