"use client";

import React, { useCallback, useEffect, useState } from "react";
import { BarChart3 } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { NoticeBanner, PageHeader, pnlTone } from "@/components/common/TerminalUI";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import type { BacktestCompareResponse } from "@/types/v2";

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

interface DatasetItem {
  id: string;
  name: string;
  underlying_name: string;
  data_source: string;
  start_date: string;
  end_date: string;
  row_count: number;
}

interface BacktestDetail {
  id: string;
  data_source: string;
  is_synthetic?: boolean;
  synthetic_warning?: string | null;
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
      rolling_folds?: Array<{
        fold: number;
        in_sample: { trades: number; net_pnl_inr: string };
        out_of_sample: { trades: number; net_pnl_inr: string };
      }>;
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
    equity_curve?: Array<{ trade_index: number; equity_inr: string }>;
  } | null;
}

const ALL_STRATEGIES = [
  "LONG_CALL_MOMENTUM",
  "LONG_PUT_MOMENTUM",
  "VWAP_CPR_PULLBACK",
  "GAMMA_SQUEEZE_MOMENTUM",
  "VWAP_BREAKOUT_SCALP",
  "ORB_GAMMA_SCALP",
  "BULL_CALL_SPREAD",
  "BEAR_PUT_SPREAD",
  "BULL_PUT_SPREAD",
  "BEAR_CALL_SPREAD",
  "OI_WALL_CREDIT_SPREAD",
  "IRON_CONDOR",
  "IRON_BUTTERFLY",
  "MAX_PAIN_IRON_FLY",
  "EXPIRY_ZERO_DTE_DECAY",
  "DEFINED_RISK_STRANGLE",
  "LOW_IV_BB_SQUEEZE_STRADDLE",
  "CALENDAR_IV_TERM_SPREAD",
  "PAIR_RELATIVE_STRENGTH_SPREAD",
  "SWING_BULL_CALL_SPREAD",
  "SWING_BEAR_PUT_SPREAD",
  "SWING_THETA_CONDOR",
  "FUTURES_MOMENTUM",
  "EQUITY_MOMENTUM",
];

export default function BacktestingPage() {
  const [runs, setRuns] = useState<BacktestSummary[]>([]);
  const [datasets, setDatasets] = useState<DatasetItem[]>([]);
  const [selectedDatasetId, setSelectedDatasetId] = useState<string>("");
  const [dataSourceMode, setDataSourceMode] = useState<"RECORDED_HISTORY" | "SYNTHETIC">("RECORDED_HISTORY");
  const [historyBarsCount, setHistoryBarsCount] = useState<number>(0);
  const [selected, setSelected] = useState<BacktestDetail | null>(null);
  const [strategyCode, setStrategyCode] = useState("LONG_CALL_MOMENTUM");
  const [underlying, setUnderlying] = useState("NIFTY");
  const [holdingMode, setHoldingMode] = useState<"INTRADAY" | "SWING">("INTRADAY");
  const [compareResults, setCompareResults] = useState<BacktestCompareResponse | null>(null);
  const [trailingSlPct, setTrailingSlPct] = useState("");
  const [csvName, setCsvName] = useState("");
  const [csvText, setCsvText] = useState("");
  const [loading, setLoading] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  const loadRuns = useCallback(async (selectFirstIfEmpty = false) => {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to run and inspect historical backtests.");
      return;
    }
    try {
      const [list, dsList, histStats] = await Promise.all([
        apiRequest<BacktestSummary[]>("/backtests"),
        apiRequest<DatasetItem[]>("/backtests/datasets"),
        apiRequest<{ total_option_bars: number }>("/market/history/stats").catch(() => ({ total_option_bars: 0 })),
      ]);
      setRuns(list);
      setDatasets(dsList);
      setHistoryBarsCount(histStats.total_option_bars || 0);
      if (selectFirstIfEmpty && list.length > 0) {
        const detail = await apiRequest<BacktestDetail>(`/backtests/${list[0].id}`);
        setSelected(detail);
      }
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Failed to load backtests");
    }
  }, []);

  useEffect(() => {
    loadRuns(true);
  }, [loadRuns]);

  async function runBacktest() {
    setLoading(true);
    setNotice(null);
    const assetClass =
      strategyCode === "EQUITY_MOMENTUM"
        ? "EQUITY"
        : strategyCode === "FUTURES_MOMENTUM"
          ? "FUTURES"
          : "OPTIONS";
    const resolvedHolding =
      strategyCode.startsWith("SWING_") || strategyCode === "EQUITY_MOMENTUM"
        ? "SWING"
        : holdingMode;
    try {
      const res = await apiRequest<{ id: string }>("/backtests", {
        method: "POST",
        body: JSON.stringify({
          strategy_code: strategyCode,
          underlying_name: underlying,
          start_date: "2026-11-02",
          end_date: "2026-11-13",
          initial_capital_inr: "50000.00",
          trailing_sl_pct: trailingSlPct ? (Number(trailingSlPct) / 100).toFixed(2) : null,
          holding_mode: resolvedHolding,
          asset_class: assetClass,
          data_source_mode: selectedDatasetId ? "CSV" : dataSourceMode,
          allow_synthetic: !selectedDatasetId && dataSourceMode === "SYNTHETIC",
          dataset_id: selectedDatasetId || null,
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

  async function runStrategyComparison() {
    setLoading(true);
    setNotice(null);
    try {
      const res = await apiRequest<BacktestCompareResponse>("/backtests/compare", {
        method: "POST",
        body: JSON.stringify({
          strategy_codes: [
            "LONG_CALL_MOMENTUM",
            "BULL_CALL_SPREAD",
            "IRON_CONDOR",
            "ORB_GAMMA_SCALP",
            "SWING_BULL_CALL_SPREAD",
            "FUTURES_MOMENTUM",
            "EQUITY_MOMENTUM",
          ],
          underlying_name: underlying,
          start_date: "2026-11-02",
          end_date: "2026-11-13",
          holding_mode: holdingMode,
          initial_capital_inr: "50000.00",
          data_source_mode: selectedDatasetId ? "CSV" : dataSourceMode,
          allow_synthetic: !selectedDatasetId && dataSourceMode === "SYNTHETIC",
          dataset_id: selectedDatasetId || null,
        }),
      });
      setCompareResults(res);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Strategy comparison failed");
    } finally {
      setLoading(false);
    }
  }

  async function fetchBrokerCandlesDataset() {
    setLoading(true);
    setNotice(null);
    try {
      const res = await apiRequest<DatasetItem>("/backtests/datasets/fetch-candles", {
        method: "POST",
        body: JSON.stringify({
          name: `${underlying} Broker 5m Candles`,
          underlying_name: underlying,
          timeframe: "5m",
          limit: 200,
        }),
      });
      setSelectedDatasetId(res.id);
      setNotice(`Captured broker dataset '${res.name}' (${res.row_count} option bars).`);
      await loadRuns();
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Failed to capture broker candle dataset");
    } finally {
      setLoading(false);
    }
  }

  async function uploadCsvDataset(e: React.FormEvent) {
    e.preventDefault();
    if (!csvName || !csvText) return;
    setLoading(true);
    setNotice(null);
    try {
      const res = await apiRequest<DatasetItem>("/backtests/datasets/upload", {
        method: "POST",
        body: JSON.stringify({
          name: csvName,
          underlying_name: underlying,
          lot_size: 75,
          csv_text: csvText,
        }),
      });
      setSelectedDatasetId(res.id);
      setCsvName("");
      setCsvText("");
      setNotice(`Uploaded CSV dataset '${res.name}' (${res.row_count} rows).`);
      await loadRuns();
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "CSV upload failed");
    } finally {
      setLoading(false);
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Backtesting & Walk-Forward Lab"
          subtitle="Event-driven simulation with Indian F&O charges, slippage, walk-forward OOS, and Monte Carlo checks"
          badge={<ProvenanceBadge label="BACKTEST" />}
          actions={
            <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
              <select
                aria-label="Select underlying"
                value={underlying}
                onChange={(e) => setUnderlying(e.target.value)}
                className="terminal-input"
              >
                {["NIFTY", "BANKNIFTY", "FINNIFTY"].map((u) => (
                  <option key={u} value={u}>
                    {u}
                  </option>
                ))}
              </select>
              <select
                aria-label="Select strategy"
                value={strategyCode}
                onChange={(e) => setStrategyCode(e.target.value)}
                className="terminal-input"
              >
                {ALL_STRATEGIES.map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </select>
              <select
                aria-label="Select dataset"
                value={selectedDatasetId || (dataSourceMode === "SYNTHETIC" ? "__SYNTHETIC__" : "__RECORDED__")}
                onChange={(e) => {
                  const v = e.target.value;
                  if (v === "__SYNTHETIC__") {
                    setSelectedDatasetId("");
                    setDataSourceMode("SYNTHETIC");
                  } else if (v === "__RECORDED__") {
                    setSelectedDatasetId("");
                    setDataSourceMode("RECORDED_HISTORY");
                  } else {
                    setDataSourceMode("RECORDED_HISTORY");
                    setSelectedDatasetId(v);
                  }
                }}
                className="terminal-input"
              >
                <option value="__RECORDED__">
                  RECORDED_OPTION_HISTORY ({historyBarsCount} bars)
                </option>
                <option value="__SYNTHETIC__">SYNTHETIC_BSM_REPLAY (Explicit Simulation Only)</option>
                {datasets.map((d) => (
                  <option key={d.id} value={d.id}>
                    {d.name} ({d.data_source})
                  </option>
                ))}
              </select>
              <input
                type="text"
                aria-label="Trailing SL %"
                value={trailingSlPct}
                onChange={(e) => setTrailingSlPct(e.target.value)}
                placeholder="Trail%"
                className="terminal-input w-16"
              />
              <button
                type="button"
                onClick={fetchBrokerCandlesDataset}
                disabled={loading}
                className="px-2.5 py-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface text-terminal-secondary font-sans font-medium"
              >
                Capture Broker Candles
              </button>
              <select
                aria-label="Select holding mode"
                value={holdingMode}
                onChange={(e) => setHoldingMode(e.target.value as "INTRADAY" | "SWING")}
                className="terminal-input"
              >
                <option value="INTRADAY">INTRADAY</option>
                <option value="SWING">SWING (Multi-Day)</option>
              </select>
              <button
                type="button"
                onClick={runStrategyComparison}
                disabled={loading}
                className="px-2.5 py-1.5 rounded-md border border-sky-200 bg-sky-50 hover:bg-sky-100 text-sky-800 font-sans font-semibold"
              >
                Compare Strategies
              </button>
              <button
                type="button"
                onClick={runBacktest}
                disabled={loading}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 disabled:opacity-60 text-white font-sans font-semibold shadow-panel transition-colors"
              >
                <BarChart3 className="w-3.5 h-3.5" aria-hidden="true" />
                <span>{loading ? "Simulating..." : "Run Backtest"}</span>
              </button>
            </div>
          }
        />

        {notice && <NoticeBanner message={notice} tone="warning" />}

        {compareResults && (
          <div className="terminal-card overflow-x-auto">
            <div className="px-4 py-2.5 border-b border-terminal-border flex items-center justify-between text-xs font-mono bg-terminal-bg/60">
              <span className="font-semibold uppercase tracking-wider text-terminal-muted">
                Multi-Asset Strategy Comparison Matrix ({compareResults.underlying_name} · {compareResults.data_source})
              </span>
              <span className="text-terminal-muted">Sorted by Expectancy INR</span>
            </div>
            <table className="w-full text-left text-xs font-mono tabular-nums">
              <thead className="terminal-table-head">
                <tr>
                  <th className="px-3 py-2">Strategy</th>
                  <th className="px-3 py-2">Asset / Mode</th>
                  <th className="px-3 py-2">Trades</th>
                  <th className="px-3 py-2">Win %</th>
                  <th className="px-3 py-2">PF</th>
                  <th className="px-3 py-2">Expectancy</th>
                  <th className="px-3 py-2">Max DD</th>
                  <th className="px-3 py-2">Net P&amp;L</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-terminal-border">
                {compareResults.results.map((row) => (
                  <tr key={row.strategy_code} className="hover:bg-terminal-surface/60">
                    <td className="px-3 py-2 font-semibold text-sky-700">{row.strategy_code}</td>
                    <td className="px-3 py-2 text-terminal-muted">
                      {row.asset_class} · {row.holding_mode}
                    </td>
                    <td className="px-3 py-2 text-terminal-secondary">{row.total_trades}</td>
                    <td className="px-3 py-2 text-terminal-secondary">{row.win_rate_pct}%</td>
                    <td className="px-3 py-2 text-terminal-secondary">{row.profit_factor}</td>
                    <td className={`px-3 py-2 font-semibold ${pnlTone(row.expectancy_inr)}`}>
                      ₹{row.expectancy_inr}
                    </td>
                    <td className="px-3 py-2 text-rose-700">{row.max_drawdown_pct}%</td>
                    <td className={`px-3 py-2 font-semibold ${pnlTone(row.net_pnl_inr)}`}>
                      ₹{row.net_pnl_inr}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        <form onSubmit={uploadCsvDataset} className="terminal-card p-3.5 space-y-2 text-xs font-mono">
          <div className="text-[11px] font-semibold uppercase tracking-wider text-terminal-muted">
            Upload Real NSE Historical Option CSV (bar_ts, trading_symbol, expiry_date, strike_price, option_type, open, high, low, close, volume, open_interest, spot_price)
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-4 gap-2">
            <input
              type="text"
              value={csvName}
              onChange={(e) => setCsvName(e.target.value)}
              placeholder="Dataset name (e.g. NIFTY Nov)"
              className="terminal-input"
            />
            <textarea
              value={csvText}
              onChange={(e) => setCsvText(e.target.value)}
              placeholder="Paste CSV rows..."
              rows={1}
              className="terminal-input sm:col-span-2"
            />
            <button
              type="submit"
              disabled={loading || !csvName || !csvText}
              className="px-3 py-1.5 rounded-md bg-emerald-700 hover:bg-emerald-800 disabled:opacity-50 text-white font-sans font-semibold"
            >
              Save CSV Dataset
            </button>
          </div>
        </form>

        {selected?.metrics && (
          <div className="space-y-3">
            <div className="text-[11px] font-mono text-terminal-muted">
              Dataset: {selected.data_source} ({selected.dataset_version})
              {selected.is_synthetic && (
                <span className="ml-2 px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 font-semibold">
                  SYNTHETIC REPLAY ONLY
                </span>
              )}
            </div>
            <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-6 gap-2.5 text-xs font-mono tabular-nums">
              <div className="terminal-card p-3">
                <div className="text-[11px] text-terminal-muted">NET P&amp;L</div>
                <div className={`font-semibold mt-0.5 ${pnlTone(selected.metrics.net_pnl_inr)}`}>
                  ₹{selected.metrics.net_pnl_inr}
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-[11px] text-terminal-muted">TRADES / WIN%</div>
                <div className="text-sky-700 font-semibold mt-0.5">
                  {selected.metrics.total_trades} / {selected.metrics.win_rate_pct}%
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-[11px] text-terminal-muted">PROFIT FACTOR</div>
                <div className="text-terminal-text font-semibold mt-0.5">
                  {selected.metrics.profit_factor}
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-[11px] text-terminal-muted">EXPECTANCY</div>
                <div className="text-terminal-text font-semibold mt-0.5">
                  ₹{selected.metrics.expectancy_inr}
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-[11px] text-terminal-muted">MAX DD%</div>
                <div className="text-rose-700 font-semibold mt-0.5">
                  {selected.metrics.max_drawdown_pct}%
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-[11px] text-terminal-muted">SHARPE / SORTINO</div>
                <div className="text-terminal-text font-semibold mt-0.5">
                  {selected.metrics.sharpe_ratio} / {selected.metrics.sortino_ratio}
                </div>
              </div>
            </div>

            {selected.reports && (
              <div className="grid grid-cols-1 md:grid-cols-3 gap-3 text-xs font-mono">
                <div className="terminal-card p-3.5 space-y-1 text-terminal-secondary">
                  <div className="text-[11px] font-semibold text-terminal-muted uppercase">
                    Walk-Forward (IS vs OOS)
                  </div>
                  <div>
                    IS: {selected.reports.walk_forward.in_sample.trades} trades · ₹
                    {selected.reports.walk_forward.in_sample.net_pnl_inr}
                  </div>
                  <div>
                    OOS: {selected.reports.walk_forward.out_of_sample.trades} trades · ₹
                    {selected.reports.walk_forward.out_of_sample.net_pnl_inr}
                  </div>
                </div>
                <div className="terminal-card p-3.5 space-y-1 text-terminal-secondary">
                  <div className="text-[11px] font-semibold text-terminal-muted uppercase">
                    Monte Carlo ({selected.reports.monte_carlo.iterations} runs)
                  </div>
                  <div>P50 Net P&amp;L: ₹{selected.reports.monte_carlo.p50_net_pnl_inr}</div>
                  <div>P95 Max DD: {selected.reports.monte_carlo.p95_max_drawdown_pct}%</div>
                </div>
                <div className="terminal-card p-3.5 space-y-1 text-terminal-secondary">
                  <div className="text-[11px] font-semibold text-terminal-muted uppercase">
                    Benchmark Comparison
                  </div>
                  <div>
                    Underlying Hold: {selected.reports.benchmark_comparison.underlying_buy_hold_pct}%
                  </div>
                  <div>
                    Strategy Net: {selected.reports.benchmark_comparison.strategy_net_return_pct}%
                  </div>
                </div>
              </div>
            )}
          </div>
        )}

        <div className="terminal-card overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
            Historical Runs
          </div>
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="terminal-table-head">
              <tr>
                <th className="px-3 py-2.5">Underlying</th>
                <th className="px-3 py-2.5">Period</th>
                <th className="px-3 py-2.5">Source</th>
                <th className="px-3 py-2.5">Trades</th>
                <th className="px-3 py-2.5">Win %</th>
                <th className="px-3 py-2.5">Net P&amp;L</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border">
              {runs.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-3 py-8 text-center text-terminal-muted font-sans">
                    No backtest runs recorded yet.
                  </td>
                </tr>
              ) : (
                runs.map((r) => {
                  const isActive = selected?.id === r.id;
                  return (
                    <tr
                      key={r.id}
                      tabIndex={0}
                      aria-selected={isActive}
                      onClick={() => apiRequest<BacktestDetail>(`/backtests/${r.id}`).then(setSelected)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          void apiRequest<BacktestDetail>(`/backtests/${r.id}`).then(setSelected);
                        }
                      }}
                      className={`cursor-pointer transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-sky-600 ${
                        isActive
                          ? "bg-sky-50 border-l-2 border-l-sky-700"
                          : "hover:bg-terminal-surface/60"
                      }`}
                    >
                      <td className="px-3 py-2 font-semibold text-terminal-text">
                        {r.underlying_name}
                      </td>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {r.start_date} → {r.end_date}
                      </td>
                      <td className="px-3 py-2 text-terminal-muted">{r.data_source}</td>
                      <td className="px-3 py-2 text-terminal-secondary">{r.total_trades}</td>
                      <td className="px-3 py-2 text-terminal-secondary">{r.win_rate_pct}%</td>
                      <td className={`px-3 py-2 font-semibold ${pnlTone(r.net_pnl_inr)}`}>
                        ₹{r.net_pnl_inr}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>
    </AppShell>
  );
}
