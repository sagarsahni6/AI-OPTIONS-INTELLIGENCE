from __future__ import annotations

import math
import random
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import numpy as np


@dataclass(slots=True)
class SimulatedBacktestTrade:
    trading_symbol: str
    side: str
    quantity: int
    entry_ts: Any
    exit_ts: Any
    entry_price: Decimal
    exit_price: Decimal
    gross_pnl_inr: Decimal
    charges_inr: Decimal
    slippage_inr: Decimal
    net_pnl_inr: Decimal
    market_regime: str
    exit_reason: str


def compute_backtest_metrics(
    *,
    trades: list[SimulatedBacktestTrade],
    initial_capital_inr: Decimal,
    benchmark_return_pct: Decimal = Decimal("0.00"),
) -> dict[str, Any]:
    total = len(trades)
    if total == 0:
        return {
            "total_trades": 0,
            "net_pnl_inr": "0.00",
            "win_rate_pct": "0.00",
            "profit_factor": "0.00",
            "expectancy_inr": "0.00",
            "max_drawdown_pct": "0.00",
            "sharpe_ratio": "0.00",
            "sortino_ratio": "0.00",
            "avg_winner_inr": "0.00",
            "avg_loser_inr": "0.00",
            "max_consecutive_losses": 0,
            "total_slippage_inr": "0.00",
            "total_charges_inr": "0.00",
            "benchmark_return_pct": str(benchmark_return_pct),
            "regime_breakdown": {},
            "equity_curve": [{"trade_index": 0, "equity_inr": str(initial_capital_inr)}],
        }

    pnls = [t.net_pnl_inr for t in trades]
    wins = [p for p in pnls if p > Decimal("0")]
    losses = [p for p in pnls if p < Decimal("0")]
    net_pnl = sum(pnls, Decimal("0.00"))
    gross_profit = sum(wins, Decimal("0.00"))
    gross_loss = abs(sum(losses, Decimal("0.00")))

    win_rate = (Decimal(len(wins)) / Decimal(total) * Decimal("100")).quantize(Decimal("0.01"))
    profit_factor = (
        (gross_profit / gross_loss).quantize(Decimal("0.01"))
        if gross_loss > Decimal("0")
        else (Decimal("99.99") if gross_profit > Decimal("0") else Decimal("0.00"))
    )
    expectancy = (net_pnl / Decimal(total)).quantize(Decimal("0.01"))
    avg_winner = (gross_profit / Decimal(len(wins))).quantize(Decimal("0.01")) if wins else Decimal("0.00")
    avg_loser = (gross_loss / Decimal(len(losses))).quantize(Decimal("0.01")) if losses else Decimal("0.00")

    # Equity curve, max drawdown, consecutive losses
    equity = initial_capital_inr
    peak = equity
    max_dd_pct = Decimal("0.00")
    consec_losses = 0
    max_consec_losses = 0
    equity_curve: list[dict[str, Any]] = [{"trade_index": 0, "equity_inr": str(equity)}]

    for idx, t in enumerate(trades, start=1):
        equity += t.net_pnl_inr
        if equity > peak:
            peak = equity
        if peak > Decimal("0"):
            dd = ((peak - equity) / peak * Decimal("100")).quantize(Decimal("0.01"))
            if dd > max_dd_pct:
                max_dd_pct = dd
        if t.net_pnl_inr < Decimal("0"):
            consec_losses += 1
            max_consec_losses = max(max_consec_losses, consec_losses)
        else:
            consec_losses = 0
        equity_curve.append(
            {
                "trade_index": idx,
                "ts_utc": t.exit_ts.isoformat(),
                "equity_inr": str(equity.quantize(Decimal("0.01"))),
            }
        )

    # Time-normalized annualized Sharpe & Sortino based on active trading sessions
    rets = np.array([float(p / initial_capital_inr) for p in pnls], dtype=float)
    mean_r = float(np.mean(rets))
    std_r = float(np.std(rets, ddof=1)) if len(rets) > 1 else 0.0
    downside = rets[rets < 0]
    down_std = float(np.std(downside, ddof=1)) if len(downside) > 1 else 0.0
    unique_days = len({t.exit_ts.date() for t in trades if getattr(t, "exit_ts", None) is not None})
    eff_days = max(1, unique_days)
    annual_scale = math.sqrt(min(len(rets) * (252.0 / eff_days), len(rets) * 25.0))
    sharpe = round((mean_r / std_r) * annual_scale, 2) if std_r > 1e-9 else 0.0
    sortino = round((mean_r / down_std) * annual_scale, 2) if down_std > 1e-9 else 0.0

    regime_breakdown: dict[str, dict[str, Any]] = {}
    for t in trades:
        bucket = regime_breakdown.setdefault(t.market_regime, {"trades": 0, "wins": 0, "net_pnl_inr": Decimal("0.00")})
        bucket["trades"] += 1
        if t.net_pnl_inr > Decimal("0"):
            bucket["wins"] += 1
        bucket["net_pnl_inr"] += t.net_pnl_inr

    serialized_regime = {
        reg: {
            "trades": data["trades"],
            "win_rate_pct": str(round(data["wins"] / data["trades"] * 100, 2)),
            "net_pnl_inr": str(data["net_pnl_inr"].quantize(Decimal("0.01"))),
        }
        for reg, data in regime_breakdown.items()
    }

    return {
        "total_trades": total,
        "net_pnl_inr": str(net_pnl.quantize(Decimal("0.01"))),
        "win_rate_pct": str(win_rate),
        "profit_factor": str(profit_factor),
        "expectancy_inr": str(expectancy),
        "max_drawdown_pct": str(max_dd_pct),
        "sharpe_ratio": str(sharpe),
        "sortino_ratio": str(sortino),
        "avg_winner_inr": str(avg_winner),
        "avg_loser_inr": str(avg_loser),
        "max_consecutive_losses": max_consec_losses,
        "total_slippage_inr": str(sum((t.slippage_inr for t in trades), Decimal("0.00")).quantize(Decimal("0.01"))),
        "total_charges_inr": str(sum((t.charges_inr for t in trades), Decimal("0.00")).quantize(Decimal("0.01"))),
        "benchmark_return_pct": str(benchmark_return_pct),
        "regime_breakdown": serialized_regime,
        "equity_curve": equity_curve,
    }


def run_monte_carlo_resampling(
    trades: list[SimulatedBacktestTrade],
    initial_capital_inr: Decimal,
    iterations: int = 500,
    seed: int = 42,
) -> dict[str, Any]:
    if not trades:
        return {"iterations": 0, "p5_net_pnl_inr": "0.00", "p50_net_pnl_inr": "0.00", "p95_max_drawdown_pct": "0.00"}

    rng = random.Random(seed)  # noqa: S311
    pnls = [float(t.net_pnl_inr) for t in trades]
    cap = float(initial_capital_inr)
    final_pnls: list[float] = []
    max_dds: list[float] = []

    for _ in range(iterations):
        sample = rng.choices(pnls, k=len(pnls))
        eq = cap
        peak = cap
        worst_dd = 0.0
        for p in sample:
            eq += p
            if eq > peak:
                peak = eq
            if peak > 0:
                worst_dd = max(worst_dd, ((peak - eq) / peak) * 100.0)
        final_pnls.append(eq - cap)
        max_dds.append(worst_dd)

    return {
        "iterations": iterations,
        "p5_net_pnl_inr": f"{np.percentile(final_pnls, 5):.2f}",
        "p50_net_pnl_inr": f"{np.percentile(final_pnls, 50):.2f}",
        "p95_net_pnl_inr": f"{np.percentile(final_pnls, 95):.2f}",
        "p95_max_drawdown_pct": f"{np.percentile(max_dds, 95):.2f}",
    }
