from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from app.backtesting.charges import IndianCostModelConfig
from app.backtesting.data_loader import (
    HistoricalDataset,
    PointInTimeWindow,
    generate_synthetic_historical_dataset,
)
from app.backtesting.simulator import BacktestConfig, EventDrivenBacktester
from app.backtesting.validation import compute_backtest_metrics


def calibrate_gamma_blast_parameters(
    *,
    underlying_name: str = "NIFTY",
    start_date: date = date(2026, 11, 2),
    end_date: date = date(2026, 11, 13),
    initial_capital_inr: Decimal = Decimal("50000.00"),
    dataset: HistoricalDataset | None = None,
    cost_config: IndianCostModelConfig | None = None,
) -> dict[str, Any]:
    """Walk-forward parameter calibration across SL, target, and fast-trail settings for EXPIRY_GAMMA_BLAST."""
    ds = dataset or generate_synthetic_historical_dataset(
        underlying_name=underlying_name.upper(),
        start_date=start_date,
        end_date=end_date,
    )
    bars = ds.underlying_bars
    if len(bars) < 40:
        return {
            "underlying_name": ds.underlying_name,
            "data_source": ds.data_source,
            "recommended_params": {
                "stop_loss_pct": "0.25",
                "target_pct": "0.55",
                "trailing_sl_pct": "12.0",
            },
            "in_sample": {"trades": 0, "net_pnl_inr": "0.00", "profit_factor": "0.00"},
            "out_of_sample": {"trades": 0, "net_pnl_inr": "0.00", "profit_factor": "0.00"},
            "top_candidates": [],
        }

    split_idx = max(25, int(len(bars) * 0.62))
    embargo_bars = max(6, min(20, len(bars) // 25))
    in_bars = bars[:split_idx]
    oos_start = min(len(bars) - 25, split_idx + embargo_bars) if (len(bars) - split_idx) > 30 else split_idx
    out_bars = bars[oos_start:]
    pit = PointInTimeWindow(ds)
    bt = EventDrivenBacktester(cost_config=cost_config)
    signals_cache: dict[Any, tuple[Any, Any]] = {}

    sl_grid = [Decimal("0.20"), Decimal("0.25"), Decimal("0.30")]
    tgt_grid = [Decimal("0.45"), Decimal("0.55")]
    trail_grid = [Decimal("8.5"), Decimal("12.0")]

    evaluated: list[dict[str, Any]] = []
    for sl_pct in sl_grid:
        for tgt_pct in tgt_grid:
            for trail_pct in trail_grid:
                cfg = BacktestConfig(
                    strategy_code="EXPIRY_GAMMA_BLAST",
                    underlying_name=ds.underlying_name,
                    start_date=start_date,
                    end_date=end_date,
                    initial_capital_inr=initial_capital_inr,
                    stop_loss_pct=sl_pct,
                    target_pct=tgt_pct,
                    trailing_sl_pct=trail_pct,
                    holding_mode="INTRADAY",
                    use_config_stops=True,
                )
                in_trades = bt._simulate_bars(
                    ds,
                    cfg,
                    in_bars,
                    pit=pit,
                    signals_cache=signals_cache,
                    cache_prefix_bars=True,
                )
                m = compute_backtest_metrics(trades=in_trades, initial_capital_inr=initial_capital_inr)
                evaluated.append(
                    {
                        "stop_loss_pct": str(sl_pct),
                        "target_pct": str(tgt_pct),
                        "trailing_sl_pct": str(trail_pct),
                        "trades": len(in_trades),
                        "net_pnl_inr": str(m["net_pnl_inr"]),
                        "profit_factor": str(m["profit_factor"]),
                        "win_rate_pct": str(m["win_rate_pct"]),
                        "max_drawdown_pct": str(m["max_drawdown_pct"]),
                        "_sort": (
                            float(m["net_pnl_inr"]),
                            float(m["profit_factor"]),
                            -float(m["max_drawdown_pct"]),
                        ),
                    }
                )

    evaluated.sort(key=lambda row: row["_sort"], reverse=True)
    best = evaluated[0]

    best_cfg = BacktestConfig(
        strategy_code="EXPIRY_GAMMA_BLAST",
        underlying_name=ds.underlying_name,
        start_date=start_date,
        end_date=end_date,
        initial_capital_inr=initial_capital_inr,
        stop_loss_pct=Decimal(best["stop_loss_pct"]),
        target_pct=Decimal(best["target_pct"]),
        trailing_sl_pct=Decimal(best["trailing_sl_pct"]),
        holding_mode="INTRADAY",
        use_config_stops=True,
    )
    oos_trades = bt._simulate_bars(
        ds,
        best_cfg,
        out_bars,
        pit=pit,
        signals_cache=signals_cache,
        cache_prefix_bars=True,
    )
    oos_m = compute_backtest_metrics(trades=oos_trades, initial_capital_inr=initial_capital_inr)

    top_clean = [{k: v for k, v in row.items() if k != "_sort"} for row in evaluated[:5]]
    return {
        "underlying_name": ds.underlying_name,
        "data_source": ds.data_source,
        "candidates_evaluated": len(evaluated),
        "recommended_params": {
            "stop_loss_pct": best["stop_loss_pct"],
            "target_pct": best["target_pct"],
            "trailing_sl_pct": best["trailing_sl_pct"],
        },
        "in_sample": {
            "trades": best["trades"],
            "net_pnl_inr": best["net_pnl_inr"],
            "profit_factor": best["profit_factor"],
            "win_rate_pct": best["win_rate_pct"],
            "max_drawdown_pct": best["max_drawdown_pct"],
        },
        "out_of_sample": {
            "trades": len(oos_trades),
            "net_pnl_inr": str(oos_m["net_pnl_inr"]),
            "profit_factor": str(oos_m["profit_factor"]),
            "win_rate_pct": str(oos_m["win_rate_pct"]),
            "max_drawdown_pct": str(oos_m["max_drawdown_pct"]),
        },
        "top_candidates": top_clean,
    }
