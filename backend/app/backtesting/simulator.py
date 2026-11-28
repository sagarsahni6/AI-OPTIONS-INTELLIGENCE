from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, time
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.backtesting.charges import IndianCostModelConfig, calculate_option_trade_charges
from app.backtesting.data_loader import (
    HistoricalDataset,
    HistoricalOptionBar,
    PointInTimeWindow,
    generate_synthetic_historical_dataset,
)
from app.backtesting.validation import (
    SimulatedBacktestTrade,
    compute_backtest_metrics,
    run_monte_carlo_resampling,
)
from app.core.config import get_settings
from app.core.time_utils import to_ist, utc_now
from app.indicators.engine import calculate_indicators
from app.models.backtest import (
    BacktestMetric,
    BacktestParameter,
    BacktestReport,
    BacktestRun,
    BacktestTrade,
)
from app.regimes.classifier import classify_market_regime


@dataclass(slots=True)
class BacktestConfig:
    strategy_code: str = "LONG_CALL_MOMENTUM"
    underlying_name: str = "NIFTY"
    start_date: date = date(2026, 11, 2)
    end_date: date = date(2026, 11, 13)
    initial_capital_inr: Decimal = Decimal("50000.00")
    stop_loss_pct: Decimal = Decimal("0.25")
    target_pct: Decimal = Decimal("0.50")
    slippage_bps: Decimal = Decimal("15.0")
    max_participation_pct: Decimal = Decimal("0.10")


class EventDrivenBacktester:
    """Point-in-time event-driven options backtesting engine preventing look-ahead bias."""

    def __init__(self, cost_config: IndianCostModelConfig | None = None) -> None:
        self.cost_config = cost_config or IndianCostModelConfig()

    def simulate(
        self,
        dataset: HistoricalDataset,
        cfg: BacktestConfig,
    ) -> tuple[list[SimulatedBacktestTrade], dict[str, Any], dict[str, Any]]:
        pit = PointInTimeWindow(dataset)
        all_bars = sorted(dataset.underlying_bars, key=lambda b: b.candle_ts_utc)
        if len(all_bars) < 25:
            metrics = compute_backtest_metrics(trades=[], initial_capital_inr=cfg.initial_capital_inr)
            return [], metrics, {"walk_forward": [], "monte_carlo": {}, "sensitivity": []}

        open_pos: dict[str, Any] | None = None
        trades: list[SimulatedBacktestTrade] = []

        for idx in range(20, len(all_bars)):
            current_bar = all_bars[idx]
            sim_ts = current_bar.candle_ts_utc
            sim_ist = to_ist(sim_ts)

            # Strictly point-in-time historical slice (no future bar access!)
            hist_slice = all_bars[max(0, idx - 60) : idx + 1]
            visible_opts = pit.visible_option_contracts(sim_ts)
            opt_by_symbol = {o.trading_symbol: o for o in visible_opts}

            # 1. Manage open position exit (SL / Target / Intraday 15:15 IST square-off / Expiry)
            if open_pos is not None:
                opt_bar: HistoricalOptionBar | None = opt_by_symbol.get(open_pos["trading_symbol"])
                exit_reason: str | None = None
                raw_exit_px: Decimal | None = None

                if opt_bar is None:
                    # Contract expired/unavailable -> settle at intrinsic value
                    intrinsic = (
                        max(Decimal("0.00"), current_bar.close_price - open_pos["strike_price"])
                        if open_pos["option_type"] == "CE"
                        else max(Decimal("0.00"), open_pos["strike_price"] - current_bar.close_price)
                    )
                    raw_exit_px = intrinsic
                    exit_reason = "EXPIRY_SETTLEMENT"
                elif opt_bar.low_price <= open_pos["sl_price"]:
                    raw_exit_px = min(open_pos["sl_price"], opt_bar.bid_price)
                    exit_reason = "STOP_LOSS"
                elif opt_bar.high_price >= open_pos["target_price"]:
                    raw_exit_px = max(open_pos["target_price"], opt_bar.bid_price)
                    exit_reason = "TARGET_HIT"
                elif sim_ist.time() >= time(15, 15):
                    raw_exit_px = opt_bar.bid_price
                    exit_reason = "EOD_SQUAREOFF"

                if exit_reason is not None and raw_exit_px is not None:
                    slip_pts = (raw_exit_px * (cfg.slippage_bps / Decimal("10000"))).quantize(Decimal("0.05"))
                    exec_exit_px = max(Decimal("0.05"), raw_exit_px - slip_pts)
                    exit_charges = calculate_option_trade_charges(
                        side="SELL",
                        price=exec_exit_px,
                        quantity=open_pos["quantity"],
                        config=self.cost_config,
                    ).total_charges_inr
                    gross_pnl = (exec_exit_px - open_pos["entry_price"]) * Decimal(open_pos["quantity"])
                    total_charges = open_pos["entry_charges"] + exit_charges
                    total_slip = open_pos["entry_slippage"] + (slip_pts * Decimal(open_pos["quantity"]))
                    net_pnl = (gross_pnl - total_charges).quantize(Decimal("0.01"))

                    trades.append(
                        SimulatedBacktestTrade(
                            trading_symbol=open_pos["trading_symbol"],
                            side="BUY",
                            quantity=open_pos["quantity"],
                            entry_ts=open_pos["entry_ts"],
                            exit_ts=sim_ts,
                            entry_price=open_pos["entry_price"],
                            exit_price=exec_exit_px,
                            gross_pnl_inr=gross_pnl.quantize(Decimal("0.01")),
                            charges_inr=total_charges,
                            slippage_inr=total_slip.quantize(Decimal("0.01")),
                            net_pnl_inr=net_pnl,
                            market_regime=open_pos["market_regime"],
                            exit_reason=exit_reason,
                        )
                    )
                    open_pos = None
                    continue

            # 2. Entry check before 14:45 IST
            if open_pos is None and time(9, 25) <= sim_ist.time() < time(14, 45) and visible_opts:
                ind = calculate_indicators(hist_slice, timeframe="5m")
                regime = classify_market_regime(ind)

                want_type: str | None = None
                if cfg.strategy_code in {"LONG_CALL_MOMENTUM", "BULL_CALL_SPREAD"} and regime.regime == "BULLISH_TREND":
                    want_type = "CE"
                elif cfg.strategy_code in {"LONG_PUT_MOMENTUM", "BEAR_PUT_SPREAD"} and regime.regime == "BEARISH_TREND":
                    want_type = "PE"
                elif cfg.strategy_code == "VWAP_BREAKOUT_SCALP" and regime.regime in {"BULLISH_TREND", "BEARISH_TREND"}:
                    want_type = "CE" if regime.regime == "BULLISH_TREND" else "PE"

                if want_type is not None:
                    candidates = [o for o in visible_opts if o.option_type == want_type]
                    if candidates:
                        chosen = min(candidates, key=lambda o: abs(o.strike_price - current_bar.close_price))
                        max_fill_qty = max(chosen.lot_size, int(chosen.volume * float(cfg.max_participation_pct)))
                        qty = min(chosen.lot_size, (max_fill_qty // chosen.lot_size) * chosen.lot_size)
                        if qty >= chosen.lot_size:
                            slip_pts = (chosen.ask_price * (cfg.slippage_bps / Decimal("10000"))).quantize(
                                Decimal("0.05")
                            )
                            exec_entry_px = chosen.ask_price + slip_pts
                            entry_charges = calculate_option_trade_charges(
                                side="BUY",
                                price=exec_entry_px,
                                quantity=qty,
                                config=self.cost_config,
                            ).total_charges_inr
                            open_pos = {
                                "trading_symbol": chosen.trading_symbol,
                                "option_type": chosen.option_type,
                                "strike_price": chosen.strike_price,
                                "quantity": qty,
                                "entry_ts": sim_ts,
                                "entry_price": exec_entry_px,
                                "sl_price": (exec_entry_px * (Decimal("1") - cfg.stop_loss_pct)).quantize(
                                    Decimal("0.05")
                                ),
                                "target_price": (exec_entry_px * (Decimal("1") + cfg.target_pct)).quantize(
                                    Decimal("0.05")
                                ),
                                "entry_charges": entry_charges,
                                "entry_slippage": slip_pts * Decimal(qty),
                                "market_regime": regime.regime,
                            }

        first_spot = all_bars[0].close_price
        last_spot = all_bars[-1].close_price
        bench_ret = (
            ((last_spot - first_spot) / first_spot * Decimal("100")).quantize(Decimal("0.01"))
            if first_spot > 0
            else Decimal("0.00")
        )
        metrics = compute_backtest_metrics(
            trades=trades,
            initial_capital_inr=cfg.initial_capital_inr,
            benchmark_return_pct=bench_ret,
        )

        # In-sample vs Out-of-sample & Walk-forward 2-fold summary + Sensitivity
        mid_idx = len(trades) // 2
        is_metrics = compute_backtest_metrics(trades=trades[:mid_idx], initial_capital_inr=cfg.initial_capital_inr)
        oos_metrics = compute_backtest_metrics(trades=trades[mid_idx:], initial_capital_inr=cfg.initial_capital_inr)
        monte_carlo = run_monte_carlo_resampling(trades, cfg.initial_capital_inr, iterations=300)

        sensitivity: list[dict[str, Any]] = []
        if cfg.stop_loss_pct == Decimal("0.25"):
            for sl_alt in (Decimal("0.20"), Decimal("0.30")):
                alt_cfg = BacktestConfig(
                    strategy_code=cfg.strategy_code,
                    underlying_name=cfg.underlying_name,
                    start_date=cfg.start_date,
                    end_date=cfg.end_date,
                    initial_capital_inr=cfg.initial_capital_inr,
                    stop_loss_pct=sl_alt,
                    target_pct=cfg.target_pct,
                    slippage_bps=cfg.slippage_bps,
                )
                alt_trades, alt_metrics, _ = self.simulate(dataset, alt_cfg)
                sensitivity.append(
                    {
                        "stop_loss_pct": str(sl_alt),
                        "trades": len(alt_trades),
                        "net_pnl_inr": alt_metrics["net_pnl_inr"],
                        "profit_factor": alt_metrics["profit_factor"],
                    }
                )

        reports = {
            "walk_forward": {
                "in_sample": {"trades": is_metrics["total_trades"], "net_pnl_inr": is_metrics["net_pnl_inr"]},
                "out_of_sample": {"trades": oos_metrics["total_trades"], "net_pnl_inr": oos_metrics["net_pnl_inr"]},
            },
            "monte_carlo": monte_carlo,
            "sensitivity": sensitivity,
            "benchmark_comparison": {
                "underlying_buy_hold_pct": str(bench_ret),
                "strategy_net_return_pct": str(
                    (Decimal(metrics["net_pnl_inr"]) / cfg.initial_capital_inr * Decimal("100")).quantize(
                        Decimal("0.01")
                    )
                ),
            },
        }
        return trades, metrics, reports

    async def run_and_persist(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        cfg: BacktestConfig,
        dataset: HistoricalDataset | None = None,
    ) -> dict[str, Any]:
        settings = get_settings()
        ds = dataset or generate_synthetic_historical_dataset(
            underlying_name=cfg.underlying_name,
            start_date=cfg.start_date,
            end_date=cfg.end_date,
        )
        run = BacktestRun(
            user_id=user_id,
            underlying_name=cfg.underlying_name,
            data_source=ds.data_source,
            dataset_version=ds.dataset_version,
            software_version=settings.app_version,
            start_date=cfg.start_date,
            end_date=cfg.end_date,
            initial_capital_inr=cfg.initial_capital_inr,
            status="RUNNING",
        )
        db.add(run)
        await db.flush()

        trades, metrics, reports = self.simulate(ds, cfg)

        db.add(
            BacktestParameter(
                backtest_run_id=run.id,
                strategy_params={
                    "strategy_code": cfg.strategy_code,
                    "stop_loss_pct": str(cfg.stop_loss_pct),
                    "target_pct": str(cfg.target_pct),
                },
                cost_assumptions={"brokerage_per_order_inr": str(self.cost_config.brokerage_per_order_inr)},
                execution_assumptions={
                    "slippage_bps": str(cfg.slippage_bps),
                    "intraday_squareoff_ist": "15:15",
                },
                validation_config={"walk_forward_folds": 2, "monte_carlo_iterations": 300},
            )
        )
        for t in trades:
            db.add(
                BacktestTrade(
                    backtest_run_id=run.id,
                    trading_symbol=t.trading_symbol,
                    side=t.side,
                    quantity=t.quantity,
                    entry_ts=t.entry_ts,
                    exit_ts=t.exit_ts,
                    entry_price=t.entry_price,
                    exit_price=t.exit_price,
                    gross_pnl_inr=t.gross_pnl_inr,
                    charges_inr=t.charges_inr,
                    slippage_inr=t.slippage_inr,
                    net_pnl_inr=t.net_pnl_inr,
                    market_regime=t.market_regime,
                    exit_reason=t.exit_reason,
                )
            )
        db.add(
            BacktestMetric(
                backtest_run_id=run.id,
                total_trades=metrics["total_trades"],
                net_pnl_inr=Decimal(metrics["net_pnl_inr"]),
                win_rate_pct=Decimal(metrics["win_rate_pct"]),
                profit_factor=Decimal(metrics["profit_factor"]),
                expectancy_inr=Decimal(metrics["expectancy_inr"]),
                max_drawdown_pct=Decimal(metrics["max_drawdown_pct"]),
                sharpe_ratio=Decimal(metrics["sharpe_ratio"]),
                sortino_ratio=Decimal(metrics["sortino_ratio"]),
                avg_winner_inr=Decimal(metrics["avg_winner_inr"]),
                avg_loser_inr=Decimal(metrics["avg_loser_inr"]),
                max_consecutive_losses=metrics["max_consecutive_losses"],
                total_slippage_inr=Decimal(metrics["total_slippage_inr"]),
                total_charges_inr=Decimal(metrics["total_charges_inr"]),
                regime_breakdown=metrics["regime_breakdown"],
            )
        )
        db.add(
            BacktestReport(
                backtest_run_id=run.id,
                walk_forward_summary=reports["walk_forward"],
                monte_carlo_summary=reports["monte_carlo"],
                sensitivity_summary={"variants": reports["sensitivity"]},
                benchmark_comparison=reports["benchmark_comparison"],
                equity_curve=metrics["equity_curve"],
            )
        )
        run.status = "COMPLETED"
        run.completed_at = utc_now()
        await db.commit()

        return {
            "id": str(run.id),
            "status": run.status,
            "data_source": run.data_source,
            "dataset_version": run.dataset_version,
            "software_version": run.software_version,
            "metrics": metrics,
            "reports": reports,
        }
