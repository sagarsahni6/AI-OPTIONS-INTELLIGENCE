"""Walk-forward 90-day CNC Equity Delivery signal backtester (zero look-ahead)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from app.brokers.base import BrokerCandle
from app.equity_delivery.ensemble import (
    DeliveryHorizon,
    FactorInputs,
    MultiFactorDeliveryEnsemble,
    _clamp,
)
from app.equity_delivery.mtf import analyze_weekly_daily_mtf
from app.equity_delivery.risk_manager import DeliveryRiskManager, calculate_cnc_charges
from app.equity_delivery.universe import EquityCandidate
from app.indicators.engine import calculate_indicators, compute_ema_series


@dataclass(frozen=True)
class SimulatedDeliveryTrade:
    entry_date: str
    exit_date: str
    entry_price: float
    exit_price: float
    ai_score: float
    exit_reason: str  # TARGET_2_HIT | STOP_LOSS | TRAILING_SL | HORIZON_EXIT
    return_pct: float
    hold_days: int
    t1_booked: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_date": self.entry_date,
            "exit_date": self.exit_date,
            "entry_price": round(self.entry_price, 2),
            "exit_price": round(self.exit_price, 2),
            "ai_score": round(self.ai_score, 1),
            "exit_reason": self.exit_reason,
            "return_pct": round(self.return_pct, 2),
            "hold_days": self.hold_days,
            "t1_booked": self.t1_booked,
        }


class DeliveryBacktester:
    """Simulates Multi-Factor + MTF + Trailing-SL signals across trailing 1D bars."""

    def __init__(
        self,
        ensemble: MultiFactorDeliveryEnsemble | None = None,
        risk_manager: DeliveryRiskManager | None = None,
    ) -> None:
        self.ensemble = ensemble or MultiFactorDeliveryEnsemble()
        self.risk_manager = risk_manager or DeliveryRiskManager()

    def run(
        self,
        *,
        candidate: EquityCandidate,
        candles: list[BrokerCandle],
        horizon: DeliveryHorizon = DeliveryHorizon.SWING,
        lookback_days: int = 90,
        entry_threshold: float | None = None,
    ) -> dict[str, Any]:
        bars = sorted(candles, key=lambda c: c.candle_ts_utc)
        if len(bars) < 40:
            return {
                "symbol": candidate.symbol,
                "horizon": horizon.value,
                "lookback_days": lookback_days,
                "total_trades": 0,
                "win_rate_pct": 0.0,
                "profit_factor": 0.0,
                "expectancy_pct": 0.0,
                "total_return_pct": 0.0,
                "max_drawdown_pct": 0.0,
                "avg_hold_days": 0.0,
                "recent_trades": [],
                "note": "Insufficient historical candles (<40 daily bars) for walk-forward backtest.",
            }

        threshold = entry_threshold or (66.0 if horizon == DeliveryHorizon.BREAKOUT_RADAR else 64.0)
        max_hold_days = 15 if horizon == DeliveryHorizon.BREAKOUT_RADAR else (
            55 if horizon == DeliveryHorizon.POSITIONAL else 18
        )
        start_idx = max(32, len(bars) - lookback_days)
        fund_score = self.ensemble.compute_fundamental_score(candidate.fundamentals)

        trades: list[SimulatedDeliveryTrade] = []
        active: dict[str, Any] | None = None

        for i in range(start_idx, len(bars)):
            bar = bars[i]
            b_high = float(bar.high_price)
            b_low = float(bar.low_price)
            b_open = float(bar.open_price)
            b_close = float(bar.close_price)
            b_date = bar.candle_ts_utc.strftime("%Y-%m-%d")

            if active is not None:
                hold_days = i - active["entry_idx"]
                t_sl = active["trailing_sl"]
                t1 = active["target_1"]
                t2 = active["target_2"]
                entry_px = active["entry_price"]

                # 1. Check stop-loss / trailing stop first (conservative intra-bar assumption)
                if b_low <= t_sl:
                    fill_exit = min(b_open, t_sl) if b_open < t_sl else t_sl
                    pnl_pct = self._blended_return_pct(
                        entry_px=entry_px,
                        exit_px=fill_exit,
                        t1_px=t1,
                        t1_booked=active["t1_hit"],
                    )
                    reason = "TRAILING_SL" if t_sl > active["initial_sl"] else "STOP_LOSS"
                    trades.append(
                        SimulatedDeliveryTrade(
                            entry_date=active["entry_date"],
                            exit_date=b_date,
                            entry_price=entry_px,
                            exit_price=fill_exit,
                            ai_score=active["ai_score"],
                            exit_reason=reason,
                            return_pct=pnl_pct,
                            hold_days=hold_days,
                            t1_booked=active["t1_hit"],
                        )
                    )
                    active = None
                    continue

                # 2. Check Target 2 full profit hit
                if b_high >= t2:
                    pnl_pct = self._blended_return_pct(
                        entry_px=entry_px,
                        exit_px=t2,
                        t1_px=t1,
                        t1_booked=active["t1_hit"],
                    )
                    trades.append(
                        SimulatedDeliveryTrade(
                            entry_date=active["entry_date"],
                            exit_date=b_date,
                            entry_price=entry_px,
                            exit_price=t2,
                            ai_score=active["ai_score"],
                            exit_reason="TARGET_2_HIT",
                            return_pct=pnl_pct,
                            hold_days=hold_days,
                            t1_booked=active["t1_hit"],
                        )
                    )
                    active = None
                    continue

                # 3. Partial 50% booking at T1 + ratchet Trailing SL
                if not active["t1_hit"] and b_high >= t1:
                    active["t1_hit"] = True
                new_sl, _ = DeliveryRiskManager.update_trailing_stop(
                    entry_price=entry_px,
                    current_price=b_close,
                    current_trailing_sl=t_sl,
                    target_1=t1,
                    atr14=active["atr14"],
                    horizon=horizon,
                )
                active["trailing_sl"] = new_sl

                # 4. Horizon timeout or end of sample
                if hold_days >= max_hold_days or i == len(bars) - 1:
                    pnl_pct = self._blended_return_pct(
                        entry_px=entry_px,
                        exit_px=b_close,
                        t1_px=t1,
                        t1_booked=active["t1_hit"],
                    )
                    trades.append(
                        SimulatedDeliveryTrade(
                            entry_date=active["entry_date"],
                            exit_date=b_date,
                            entry_price=entry_px,
                            exit_price=b_close,
                            ai_score=active["ai_score"],
                            exit_reason="HORIZON_EXIT",
                            return_pct=pnl_pct,
                            hold_days=hold_days,
                            t1_booked=active["t1_hit"],
                        )
                    )
                    active = None
                continue

            if i >= len(bars) - 2:
                continue

            # Score bar i using only bars[: i + 1] (zero look-ahead)
            window = bars[: i + 1]
            inputs = self._score_window(window=window, horizon=horizon, fundamental_score=fund_score)
            sig = self.ensemble.score_candidate(
                symbol=candidate.symbol,
                sector=candidate.sector,
                horizon=horizon,
                inputs=inputs,
            )
            if sig.ai_score >= threshold and b_close > 0:
                atr14 = float(calculate_indicators(window[-60:], timeframe="1D").atr_14 or (b_close * 0.015))
                plan = self.risk_manager.build_risk_plan(entry_price=b_close, atr14=atr14, horizon=horizon)
                active = {
                    "entry_idx": i,
                    "entry_date": b_date,
                    "entry_price": plan.entry_price,
                    "initial_sl": plan.stop_loss,
                    "trailing_sl": plan.stop_loss,
                    "target_1": plan.target_1,
                    "target_2": plan.target_2,
                    "atr14": plan.atr_14,
                    "ai_score": sig.ai_score,
                    "t1_hit": False,
                }

        return self._summarize(
            symbol=candidate.symbol,
            horizon=horizon,
            lookback_days=lookback_days,
            trades=trades,
        )

    def _score_window(
        self,
        *,
        window: list[BrokerCandle],
        horizon: DeliveryHorizon,
        fundamental_score: float,
    ) -> FactorInputs:
        ind = calculate_indicators(window[-120:], timeframe="1D")
        closes = np.array([float(b.close_price) for b in window], dtype=float)
        highs = np.array([float(b.high_price) for b in window], dtype=float)
        lows = np.array([float(b.low_price) for b in window], dtype=float)
        opens = np.array([float(b.open_price) for b in window], dtype=float)
        vols = np.array([float(b.volume) for b in window], dtype=float)

        price = float(closes[-1])
        prev_c = float(closes[-2]) if len(closes) >= 2 and closes[-2] > 0 else price
        daily_chg = ((price - prev_c) / prev_c) * 100.0 if prev_c > 0 else 0.0
        ema20 = float(ind.ema_20 or price)
        ema50 = float(ind.ema_50 or ema20)
        ema200_arr = compute_ema_series(closes, min(200, len(closes)))
        ema200 = float(ema200_arr[-1]) if len(ema200_arr) else ema50
        rsi14 = float(ind.rsi_14 or 50.0)
        vol_ratio = float(ind.volume_ratio or 1.0)
        bb_width = float(ind.bb_width_pct) if ind.bb_width_pct is not None else None

        hi_20 = float(np.max(highs[-20:])) if len(highs) >= 20 else float(np.max(highs))
        lo_20 = float(np.min(lows[-20:])) if len(lows) >= 20 else float(np.min(lows))
        range_pos = ((price - lo_20) / (hi_20 - lo_20)) if hi_20 > lo_20 else 0.5

        mtf = analyze_weekly_daily_mtf(window, daily_price=price, daily_ema20=ema20)
        if horizon == DeliveryHorizon.BREAKOUT_RADAR:
            raw_tech = self.ensemble.compute_breakout_radar_score(
                price=price,
                ema20=ema20,
                ema50=ema50,
                rsi14=rsi14,
                bb_width_pct=bb_width,
                volume_ratio=vol_ratio,
                range_position_20d=range_pos,
                breakout_signal=ind.breakout_signal,
                daily_change_pct=daily_chg,
            )
        else:
            raw_tech = self.ensemble.compute_technical_score(
                price=price,
                ema20=ema20,
                ema50=ema50,
                ema200=ema200,
                rsi14=rsi14,
                adx14=float(ind.adx_14) if ind.adx_14 is not None else None,
                macd_hist=float(ind.macd_histogram) if ind.macd_histogram is not None else None,
                supertrend_dir=ind.supertrend_direction,
                breakout_signal=ind.breakout_signal,
            )
        tech_score = _clamp(raw_tech * 0.78 + mtf.mtf_score * 0.22)

        recent_n = min(15, len(window))
        up_vol = float(np.sum(vols[-recent_n:][closes[-recent_n:] >= opens[-recent_n:]]))
        dn_vol = float(np.sum(vols[-recent_n:][closes[-recent_n:] < opens[-recent_n:]]))
        up_dn = (up_vol / max(1.0, dn_vol)) if dn_vol > 0 else 1.5
        est_del = min(78.0, 38.0 + up_dn * 12.0)
        vol_del = self.ensemble.compute_volume_delivery_score(
            delivery_pct=est_del,
            avg_delivery_pct_20d=44.0,
            volume_ratio=vol_ratio,
            up_down_volume_ratio=up_dn,
        )

        return FactorInputs(
            technical_score=tech_score,
            volume_delivery_score=vol_del,
            sector_regime_score=64.0,
            fundamental_score=fundamental_score,
            news_sentiment_score=None,  # backtests have no point-in-time sentiment feed
            regime_label="BACKTEST",
        )

    @staticmethod
    def _blended_return_pct(*, entry_px: float, exit_px: float, t1_px: float, t1_booked: bool) -> float:
        if entry_px <= 0:
            return 0.0
        if t1_booked:
            first_half = ((t1_px - entry_px) / entry_px) * 100.0
            second_half = ((exit_px - entry_px) / entry_px) * 100.0
            gross_pct = (first_half + second_half) / 2.0
        else:
            gross_pct = ((exit_px - entry_px) / entry_px) * 100.0
        ref_qty = max(1, int(50_000.0 / entry_px))
        notional = ref_qty * entry_px
        eff_exit_px = ((t1_px + exit_px) / 2.0) if t1_booked else exit_px
        buy_chg = calculate_cnc_charges(ref_qty, entry_px, "BUY")["total_charges"]
        sell_chg = calculate_cnc_charges(ref_qty, eff_exit_px, "SELL")["total_charges"]
        fee_pct = ((buy_chg + sell_chg) / max(1.0, notional)) * 100.0
        return round(gross_pct - fee_pct, 3)

    @staticmethod
    def _summarize(
        *,
        symbol: str,
        horizon: DeliveryHorizon,
        lookback_days: int,
        trades: list[SimulatedDeliveryTrade],
    ) -> dict[str, Any]:
        if not trades:
            return {
                "symbol": symbol,
                "horizon": horizon.value,
                "lookback_days": lookback_days,
                "total_trades": 0,
                "win_rate_pct": 0.0,
                "profit_factor": 0.0,
                "expectancy_pct": 0.0,
                "total_return_pct": 0.0,
                "max_drawdown_pct": 0.0,
                "avg_hold_days": 0.0,
                "recent_trades": [],
                "note": "No setups crossed entry score threshold in this lookback window.",
            }
        wins = [t for t in trades if t.return_pct > 0]
        gross_win = sum(t.return_pct for t in wins)
        gross_loss = abs(sum(t.return_pct for t in trades if t.return_pct < 0))
        profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else round(max(1.0, gross_win), 2)

        equity = 100.0
        peak = 100.0
        max_dd = 0.0
        for t in trades:
            equity *= 1.0 + (t.return_pct / 100.0)
            peak = max(peak, equity)
            dd = ((peak - equity) / peak) * 100.0 if peak > 0 else 0.0
            max_dd = max(max_dd, dd)

        return {
            "symbol": symbol,
            "horizon": horizon.value,
            "lookback_days": lookback_days,
            "total_trades": len(trades),
            "win_rate_pct": round((len(wins) / len(trades)) * 100.0, 1),
            "profit_factor": profit_factor,
            "expectancy_pct": round(sum(t.return_pct for t in trades) / len(trades), 2),
            "total_return_pct": round(equity - 100.0, 2),
            "max_drawdown_pct": round(max_dd, 2),
            "avg_hold_days": round(sum(t.hold_days for t in trades) / len(trades), 1),
            "recent_trades": [t.to_dict() for t in trades[-8:]],
            "note": "",
        }
