"use client";

import React, { useEffect, useState } from "react";
import { BarChart3 } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

interface BacktestSummary {
  id: string;
  underlying_name: string;
  data_source: string;
  dataset_version: string;
  start_date: string;
  end_date: string;
  status: string;
  net_pnl_inr: string;
  total_trades: number;
  win_rate_pct: string;
}

interface BacktestDetail {
  id: string;
  data_source: string;
  dataset_version: string;
  metrics: {
    total_trades: number;
    net_pnl_inr: string;
    win_rate_pct: string;
    profit_factor: string;
    expectancy_inr: string;
    max_drawdown_pct: string;
    sharpe_ratio: string;
    sortino_ratio: string;
    regime_breakdown: Record<string, { trades: number; win_rate_pct: string; net_pnl_inr: string }>;
  } | null;
  reports: {
    walk_forward: {
      in_sample: { trades: number; net_pnl_inr: string };
      out_of_sample: { trades: number; net_pnl_inr: string };
    };
    monte_carlo: {
      iterations: number;
      p5_net_pnl_inr: string;
      p50_net_pnl_inr: string;
      p95_net_pnl_inr: string;
      p95_max_drawdown_pct: string;
    };
    benchmark_comparison: {
      underlying_buy_hold_pct: string;
      strategy_net_return_pct: string;
    };
  } | null;
}

export default function BacktestingPage() {
  const [runs, setRuns] = useState<BacktestSummary[]>([]);
  const [selected, setSelected] = useState<BacktestDetail | null>(null);
  const [strategyCode, setStrategyCode] = useState("LONG_CALL_MOMENTUM");
  const [underlying, setUnderlying] = useState("NIFTY");
  const [loading, setLoading] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  async function loadRuns() {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to run and inspect historical backtests.");
      return;
    }
    try {
      const list = await apiRequest<BacktestSummary[]>("/backtests");
      setRuns(list);
      if (list.length > 0 && !selected) {
        const detail = await apiRequest<BacktestDetail>(`/backtests/${list[0].id}`);
        setSelected(detail);
      }
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Failed to load backtests");
    }
  }

  useEffect(() => {
    loadRuns();
  }, []);

  async function runBacktest() {
    setLoading(true);
    setNotice(null);
    try {
      const res = await apiRequest<{ id: string }>("/backtests", {
        method: "POST",
        body: JSON.stringify({
          strategy_code: strategyCode,
          underlying_name: underlying,
          start_date: "2026-11-02",
          end_date: "2026-11-13",
          initial_capital_inr: "50000.00",
        }),
      });
      const detail = await apiRequest<BacktestDetail>(`/backtests/${res.id}`);
      setSelected(detail);
      await loadRuns();
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Backtest failed");
    } finally {
      setLoading(false);
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border pb-3">
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-lg font-semibold text-white">Backtesting &amp; Walk-Forward Lab</h1>
              <ProvenanceBadge label="BACKTEST" />
            </div>
            <p className="text-xs text-terminal-muted">
              Event-driven simulation with Indian F&amp;O charges, slippage, walk-forward OOS, and Monte Carlo checks
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
            <select
              value={underlying}
              onChange={(e) => setUnderlying(e.target.value)}
              className="rounded border border-terminal-border bg-terminal-panel px-2.5 py-1.5 text-white"
            >
              {["NIFTY", "BANKNIFTY", "FINNIFTY"].map((u) => (
                <option key={u} value={u}>
                  {u}
                </option>
              ))}
            </select>
            <select
              value={strategyCode}
              onChange={(e) => setStrategyCode(e.target.value)}
              className="rounded border border-terminal-border bg-terminal-panel px-2.5 py-1.5 text-white"
            >
              <option value="LONG_CALL_MOMENTUM">LONG_CALL_MOMENTUM</option>
              <option value="LONG_PUT_MOMENTUM">LONG_PUT_MOMENTUM</option>
              <option value="VWAP_BREAKOUT_SCALP">VWAP_BREAKOUT_SCALP</option>
            </select>
            <button
              type="button"
              onClick={runBacktest}
              disabled={loading}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded bg-sky-600 hover:bg-sky-500 disabled:opacity-60 text-white font-sans font-medium"
            >
              <BarChart3 className="w-3.5 h-3.5" />
              <span>{loading ? "Simulating..." : "Run Backtest"}</span>
            </button>
          </div>
        </div>

        {notice && (
          <div className="rounded border border-amber-500/40 bg-amber-500/10 text-amber-200 px-3 py-2 text-xs">
            {notice}
          </div>
        )}

        {selected?.metrics && (
          <div className="space-y-3">
            <div className="text-[11px] font-mono text-terminal-muted">
              Dataset: {selected.data_source} ({selected.dataset_version})
            </div>
            <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-6 gap-2 text-xs font-mono tabular-nums">
              <div className="rounded border border-terminal-border bg-terminal-panel p-2.5">
                <div className="text-terminal-muted">NET P&amp;L</div>
                <div className="text-white font-semibold">₹{selected.metrics.net_pnl_inr}</div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-panel p-2.5">
                <div className="text-terminal-muted">TRADES / WIN%</div>
                <div className="text-sky-300 font-semibold">
                  {selected.metrics.total_trades} / {selected.metrics.win_rate_pct}%
                </div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-panel p-2.5">
                <div className="text-terminal-muted">PROFIT FACTOR</div>
                <div className="text-white font-semibold">{selected.metrics.profit_factor}</div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-panel p-2.5">
                <div className="text-terminal-muted">EXPECTANCY</div>
                <div className="text-white font-semibold">₹{selected.metrics.expectancy_inr}</div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-panel p-2.5">
                <div className="text-terminal-muted">MAX DD%</div>
                <div className="text-rose-300 font-semibold">{selected.metrics.max_drawdown_pct}%</div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-panel p-2.5">
                <div className="text-terminal-muted">SHARPE / SORTINO</div>
                <div className="text-white font-semibold">
                  {selected.metrics.sharpe_ratio} / {selected.metrics.sortino_ratio}
                </div>
              </div>
            </div>

            {selected.reports && (
              <div className="grid grid-cols-1 md:grid-cols-3 gap-3 text-xs font-mono">
                <div className="rounded border border-terminal-border bg-terminal-panel p-3 space-y-1">
                  <div className="text-terminal-muted uppercase">Walk-Forward (IS vs OOS)</div>
                  <div>
                    IS: {selected.reports.walk_forward.in_sample.trades} trades · ₹
                    {selected.reports.walk_forward.in_sample.net_pnl_inr}
                  </div>
                  <div>
                    OOS: {selected.reports.walk_forward.out_of_sample.trades} trades · ₹
                    {selected.reports.walk_forward.out_of_sample.net_pnl_inr}
                  </div>
                </div>
                <div className="rounded border border-terminal-border bg-terminal-panel p-3 space-y-1">
                  <div className="text-terminal-muted uppercase">
                    Monte Carlo ({selected.reports.monte_carlo.iterations} runs)
                  </div>
                  <div>P50 Net P&amp;L: ₹{selected.reports.monte_carlo.p50_net_pnl_inr}</div>
                  <div>P95 Max DD: {selected.reports.monte_carlo.p95_max_drawdown_pct}%</div>
                </div>
                <div className="rounded border border-terminal-border bg-terminal-panel p-3 space-y-1">
                  <div className="text-terminal-muted uppercase">Benchmark Comparison</div>
                  <div>Underlying Hold: {selected.reports.benchmark_comparison.underlying_buy_hold_pct}%</div>
                  <div>Strategy Net: {selected.reports.benchmark_comparison.strategy_net_return_pct}%</div>
                </div>
              </div>
            )}
          </div>
        )}

        <div className="rounded-lg border border-terminal-border bg-terminal-panel overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono uppercase tracking-wider text-terminal-muted">
            Historical Runs
          </div>
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="bg-terminal-bg/60 text-terminal-muted border-b border-terminal-border">
              <tr>
                <th className="px-3 py-2">Underlying</th>
                <th className="px-3 py-2">Period</th>
                <th className="px-3 py-2">Source</th>
                <th className="px-3 py-2">Trades</th>
                <th className="px-3 py-2">Win %</th>
                <th className="px-3 py-2">Net P&amp;L</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border/60">
              {runs.map((r) => (
                <tr
                  key={r.id}
                  onClick={() => apiRequest<BacktestDetail>(`/backtests/${r.id}`).then(setSelected)}
                  className="cursor-pointer hover:bg-terminal-surface/50"
                >
                  <td className="px-3 py-2 text-white">{r.underlying_name}</td>
                  <td className="px-3 py-2">
                    {r.start_date} → {r.end_date}
                  </td>
                  <td className="px-3 py-2 text-terminal-muted">{r.data_source}</td>
                  <td className="px-3 py-2">{r.total_trades}</td>
                  <td className="px-3 py-2">{r.win_rate_pct}%</td>
                  <td className="px-3 py-2 text-sky-300">₹{r.net_pnl_inr}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </AppShell>
  );
}
