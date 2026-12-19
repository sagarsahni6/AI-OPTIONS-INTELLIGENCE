from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from statistics import NormalDist
from typing import Any

import numpy as np

_EULER_GAMMA = 0.5772156649015329
_NORM = NormalDist()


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
    signal_ts: Any = None
    elm_margin_inr: Decimal = Decimal("0.00")
    margin_required_inr: Decimal = Decimal("0.00")
    exercise_stt_inr: Decimal = Decimal("0.00")
    # Sizing basis for per-lot / per-unit-max-loss expectancy
    # normalization at the gates (C4/H12).
    lots: int = 0
    max_loss_per_lot_inr: Decimal = Decimal("0.00")


def compute_deflated_sharpe_ratio(
    returns: Sequence[float] | np.ndarray,
    *,
    num_trials: int = 1,
    trial_sharpes: Sequence[float] | None = None,
    benchmark_sharpe: float = 0.0,
) -> dict[str, Any]:
    """Compute Bailey & Lopez de Prado Probabilistic and Deflated Sharpe Ratio (DSR)."""
    arr = np.asarray(list(returns), dtype=float)
    arr = arr[np.isfinite(arr)]
    t_len = int(len(arr))
    if t_len < 4:
        return {
            "deflated_sharpe_ratio": "0.0000",
            "probabilistic_sharpe_ratio": "0.0000",
            "observed_period_sharpe": "0.0000",
            "sr0_threshold": "0.0000",
            "num_trials": max(1, int(num_trials)),
            "skewness": "0.0000",
            "kurtosis": "3.0000",
            "sample_count": t_len,
            "dsr_passed": False,
        }

    mean_r = float(np.mean(arr))
    std_r = float(np.std(arr, ddof=1))
    if std_r <= 1e-12:
        sr_hat = 0.0
        skew = 0.0
        kurt = 3.0
    else:
        sr_hat = mean_r / std_r
        z = (arr - mean_r) / std_r
        skew = float(np.mean(z**3))
        kurt = max(1.0, float(np.mean(z**4)))

    # Non-normality adjusted variance of sample Sharpe ratio (Bailey & Lopez de Prado, 2012/2014)
    denom_inner = max(1e-8, 1.0 - skew * sr_hat + ((kurt - 1.0) / 4.0) * (sr_hat**2))
    sr_std = math.sqrt(denom_inner / max(1, t_len - 1))

    psr = _NORM.cdf((sr_hat - benchmark_sharpe) / max(1e-9, sr_std))

    trials = max(1, int(num_trials))
    if trials <= 1:
        sr0 = benchmark_sharpe
    else:
        if trial_sharpes is not None and len(trial_sharpes) >= 2:
            v_sr = max(sr_std**2, float(np.var(np.asarray(list(trial_sharpes), dtype=float), ddof=1)))
        else:
            v_sr = sr_std**2
        p1 = min(1.0 - 1e-12, max(1e-12, 1.0 - (1.0 / float(trials))))
        p2 = min(1.0 - 1e-12, max(1e-12, 1.0 - (1.0 / (float(trials) * math.e))))
        expected_max_z = ((1.0 - _EULER_GAMMA) * _NORM.inv_cdf(p1)) + (_EULER_GAMMA * _NORM.inv_cdf(p2))
        sr0 = max(benchmark_sharpe, math.sqrt(max(1e-12, v_sr)) * expected_max_z)

    dsr = _NORM.cdf((sr_hat - sr0) / max(1e-9, sr_std))
    return {
        "deflated_sharpe_ratio": f"{dsr:.4f}",
        "probabilistic_sharpe_ratio": f"{psr:.4f}",
        "observed_period_sharpe": f"{sr_hat:.4f}",
        "sr0_threshold": f"{sr0:.4f}",
        "num_trials": trials,
        "skewness": f"{skew:.4f}",
        "kurtosis": f"{kurt:.4f}",
        "sample_count": t_len,
        "dsr_passed": dsr >= 0.95 and sr_hat > 0.0,
    }


def _downsample_mtm_curve(points: list[dict[str, Any]], max_points: int = 240) -> list[dict[str, Any]]:
    if len(points) <= max_points:
        return points
    step = max(1, len(points) // (max_points - 2))
    out = [points[0]]
    worst_idx = max(range(len(points)), key=lambda i: float(points[i].get("drawdown_pct") or 0.0))
    for i in range(step, len(points) - 1, step):
        out.append(points[i])
    if worst_idx not in {0, len(points) - 1} and worst_idx % step != 0:
        out.append(points[worst_idx])
    out.append(points[-1])
    # Re-sort chronologically by index preservation
    seen: set[int] = set()
    idx_map = {id(p): i for i, p in enumerate(points)}
    unique = []
    for item in sorted(out, key=lambda x: idx_map.get(id(x), 0)):
        key = idx_map.get(id(item), -1)
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def compute_backtest_metrics(
    *,
    trades: list[SimulatedBacktestTrade],
    initial_capital_inr: Decimal,
    benchmark_return_pct: Decimal = Decimal("0.00"),
    mtm_equity_points: list[dict[str, Any]] | None = None,
    num_trials: int = 1,
    trial_sharpes: Sequence[float] | None = None,
    is_synthetic: bool = False,
) -> dict[str, Any]:
    total = len(trades)
    if total == 0:
        dsr_empty = compute_deflated_sharpe_ratio([], num_trials=num_trials)
        return {
            "total_trades": 0,
            "net_pnl_inr": "0.00",
            "win_rate_pct": "0.00",
            "profit_factor": "0.00",
            "expectancy_inr": "0.00",
            "max_drawdown_pct": "0.00",
            "sharpe_ratio": "0.00",
            "deflated_sharpe_ratio": dsr_empty["deflated_sharpe_ratio"],
            "probabilistic_sharpe_ratio": dsr_empty["probabilistic_sharpe_ratio"],
            "deflated_sharpe_details": dsr_empty,
            "sortino_ratio": "0.00",
            "avg_winner_inr": "0.00",
            "avg_loser_inr": "0.00",
            "max_consecutive_losses": 0,
            "total_slippage_inr": "0.00",
            "total_charges_inr": "0.00",
            "total_exercise_stt_inr": "0.00",
            "peak_elm_margin_inr": "0.00",
            "is_synthetic": is_synthetic,
            "benchmark_return_pct": str(benchmark_return_pct),
            "regime_breakdown": {},
            "equity_curve": [{"trade_index": 0, "equity_inr": str(initial_capital_inr), "drawdown_pct": "0.00"}],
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

    # Closed-trade equity curve + consecutive loss tracking
    equity = initial_capital_inr
    peak = equity
    trade_dd_pct = Decimal("0.00")
    consec_losses = 0
    max_consec_losses = 0
    trade_curve: list[dict[str, Any]] = [
        {"trade_index": 0, "equity_inr": str(equity), "realized_equity_inr": str(equity), "drawdown_pct": "0.00"}
    ]

    for idx, t in enumerate(trades, start=1):
        equity += t.net_pnl_inr
        if equity > peak:
            peak = equity
        dd = (
            ((peak - equity) / peak * Decimal("100")).quantize(Decimal("0.01"))
            if peak > Decimal("0")
            else Decimal("0")
        )
        if dd > trade_dd_pct:
            trade_dd_pct = dd
        if t.net_pnl_inr < Decimal("0"):
            consec_losses += 1
            max_consec_losses = max(max_consec_losses, consec_losses)
        else:
            consec_losses = 0
        trade_curve.append(
            {
                "trade_index": idx,
                "ts_utc": t.exit_ts.isoformat(),
                "equity_inr": str(equity.quantize(Decimal("0.01"))),
                "realized_equity_inr": str(equity.quantize(Decimal("0.01"))),
                "unrealized_pnl_inr": "0.00",
                "drawdown_pct": str(dd),
            }
        )

    # Mark-to-market equity curve overrides peak DD when intraday/intrabar unrealized excursions exceed closed DD
    max_dd_pct = trade_dd_pct
    eff_curve = trade_curve
    mtm_returns: list[float] = []
    if mtm_equity_points:
        mtm_peak = float(initial_capital_inr)
        prev_mtm = float(initial_capital_inr)
        mtm_dd_max = 0.0
        formatted_mtm: list[dict[str, Any]] = []
        for idx, pt in enumerate(mtm_equity_points):
            eq_val = float(pt["equity_inr"])
            if eq_val > mtm_peak:
                mtm_peak = eq_val
            dd_val = ((mtm_peak - eq_val) / mtm_peak * 100.0) if mtm_peak > 0 else 0.0
            if dd_val > mtm_dd_max:
                mtm_dd_max = dd_val
            if prev_mtm > 0 and idx > 0:
                ret = (eq_val - prev_mtm) / prev_mtm
                if abs(ret) > 1e-12:
                    mtm_returns.append(ret)
            prev_mtm = eq_val
            formatted_mtm.append(
                {
                    "trade_index": int(pt.get("trade_count", 0)),
                    "ts_utc": pt["ts_utc"],
                    "equity_inr": f"{eq_val:.2f}",
                    "realized_equity_inr": f"{float(pt.get('realized_equity_inr', eq_val)):.2f}",
                    "unrealized_pnl_inr": f"{float(pt.get('unrealized_pnl_inr', 0.0)):.2f}",
                    "drawdown_pct": f"{dd_val:.2f}",
                }
            )
        if Decimal(str(round(mtm_dd_max, 2))) > max_dd_pct:
            max_dd_pct = Decimal(str(round(mtm_dd_max, 2))).quantize(Decimal("0.01"))
        if formatted_mtm:
            eff_curve = _downsample_mtm_curve(formatted_mtm)

    # Time-normalized annualized Sharpe, Sortino & Deflated Sharpe Ratio
    trade_rets = np.array([float(p / initial_capital_inr) for p in pnls], dtype=float)
    use_rets = np.array(mtm_returns, dtype=float) if len(mtm_returns) >= max(8, len(trades)) else trade_rets
    mean_r = float(np.mean(use_rets))
    std_r = float(np.std(use_rets, ddof=1)) if len(use_rets) > 1 else 0.0
    downside = use_rets[use_rets < 0]
    down_std = float(np.std(downside, ddof=1)) if len(downside) > 1 else 0.0
    unique_days = len({t.exit_ts.date() for t in trades if getattr(t, "exit_ts", None) is not None})
    eff_days = max(1, unique_days)
    annual_scale = math.sqrt(min(len(use_rets) * (252.0 / eff_days), len(use_rets) * 45.0))
    sharpe = round((mean_r / std_r) * annual_scale, 2) if std_r > 1e-9 else 0.0
    sortino = round((mean_r / down_std) * annual_scale, 2) if down_std > 1e-9 else 0.0
    dsr_info = compute_deflated_sharpe_ratio(
        use_rets,
        num_trials=num_trials,
        trial_sharpes=trial_sharpes,
    )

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
    peak_elm = max((t.elm_margin_inr for t in trades), default=Decimal("0.00"))
    total_ex_stt = sum((t.exercise_stt_inr for t in trades), Decimal("0.00"))

    return {
        "total_trades": total,
        "net_pnl_inr": str(net_pnl.quantize(Decimal("0.01"))),
        "win_rate_pct": str(win_rate),
        "profit_factor": str(profit_factor),
        "expectancy_inr": str(expectancy),
        "max_drawdown_pct": str(max_dd_pct),
        "sharpe_ratio": str(sharpe),
        "deflated_sharpe_ratio": dsr_info["deflated_sharpe_ratio"],
        "probabilistic_sharpe_ratio": dsr_info["probabilistic_sharpe_ratio"],
        "deflated_sharpe_details": dsr_info,
        "sortino_ratio": str(sortino),
        "avg_winner_inr": str(avg_winner),
        "avg_loser_inr": str(avg_loser),
        "max_consecutive_losses": max_consec_losses,
        "total_slippage_inr": str(sum((t.slippage_inr for t in trades), Decimal("0.00")).quantize(Decimal("0.01"))),
        "total_charges_inr": str(sum((t.charges_inr for t in trades), Decimal("0.00")).quantize(Decimal("0.01"))),
        "total_exercise_stt_inr": str(total_ex_stt.quantize(Decimal("0.01"))),
        "peak_elm_margin_inr": str(peak_elm.quantize(Decimal("0.01"))),
        "is_synthetic": is_synthetic,
        "benchmark_return_pct": str(benchmark_return_pct),
        "regime_breakdown": serialized_regime,
        "equity_curve": eff_curve,
    }


def run_monte_carlo_resampling(
    trades: list[SimulatedBacktestTrade],
    initial_capital_inr: Decimal,
    iterations: int = 500,
    seed: int = 42,
    block_size: int | None = None,
) -> dict[str, Any]:
    """Circular Moving-Block Bootstrap Monte Carlo preserving serial return & volatility clustering."""
    if not trades:
        return {
            "method": "BLOCK_BOOTSTRAP",
            "block_size": 0,
            "iterations": 0,
            "p5_net_pnl_inr": "0.00",
            "p50_net_pnl_inr": "0.00",
            "p95_net_pnl_inr": "0.00",
            "p95_max_drawdown_pct": "0.00",
            "prob_profit_pct": "0.00",
        }

    rng = random.Random(seed)  # noqa: S311
    pnls = [float(t.net_pnl_inr) for t in trades]
    n = len(pnls)
    blk = (
        max(1, int(block_size))
        if block_size is not None
        else (max(2, min(8, round(n ** (1.0 / 3.0)))) if n >= 6 else 1)
    )
    cap = float(initial_capital_inr)
    final_pnls: list[float] = []
    max_dds: list[float] = []
    profitable_runs = 0

    for _ in range(iterations):
        sample: list[float] = []
        while len(sample) < n:
            start_i = rng.randrange(0, n)
            for offset in range(blk):
                if len(sample) >= n:
                    break
                sample.append(pnls[(start_i + offset) % n])
        eq = cap
        peak = cap
        worst_dd = 0.0
        for p in sample:
            eq += p
            if eq > peak:
                peak = eq
            if peak > 0:
                worst_dd = max(worst_dd, ((peak - eq) / peak) * 100.0)
        net_run = eq - cap
        if net_run > 0:
            profitable_runs += 1
        final_pnls.append(net_run)
        max_dds.append(worst_dd)

    return {
        "method": "BLOCK_BOOTSTRAP",
        "block_size": blk,
        "iterations": iterations,
        "p5_net_pnl_inr": f"{np.percentile(final_pnls, 5):.2f}",
        "p50_net_pnl_inr": f"{np.percentile(final_pnls, 50):.2f}",
        "p95_net_pnl_inr": f"{np.percentile(final_pnls, 95):.2f}",
        "p95_max_drawdown_pct": f"{np.percentile(max_dds, 95):.2f}",
        "prob_profit_pct": f"{(profitable_runs / max(1, iterations) * 100.0):.2f}",
    }
