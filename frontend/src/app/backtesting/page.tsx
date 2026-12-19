"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { BarChart3, LogIn } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { EmptyState, NoticeBanner, PageHeader, pnlTone } from "@/components/common/TerminalUI";
import { Button, SectionHeader, SkeletonRows, StatusPill } from "@/components/common/ui";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatInr, formatNumber } from "@/lib/format";
import { useNow } from "@/lib/polling";
import type { BacktestCompareResponse } from "@/types/v2";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";

/** Elapsed-time leaf for long backtest runs (A5); own 1s clock. */
function RunElapsedHint({ startedAt }: { startedAt: number }) {
  const now = useNow(1000);
  const elapsedSec = now === null ? 0 : Math.max(0, Math.floor((now - startedAt) / 1000));
  return (
    <span role="status" className="text-data font-mono text-terminal-muted">
      Running… {elapsedSec}s elapsed (live-stack backtests typically take 20–45s)
    </span>
  );
}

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
  start_date?: string;
  end_date?: string;
  initial_capital_inr?: string;
  underlying_name?: string;
  created_at?: string;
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

const DEFAULT_COMPARE = [
  "LONG_CALL_MOMENTUM",
  "BULL_CALL_SPREAD",
  "IRON_CONDOR",
  "ORB_GAMMA_SCALP",
  "SWING_BULL_CALL_SPREAD",
  "FUTURES_MOMENTUM",
  "EQUITY_MOMENTUM",
];

function isoDate(d: Date): string {
  return d.toISOString().slice(0, 10);
}

function defaultWindow(): { start: string; end: string } {
  const end = new Date();
  const start = new Date(end.getTime() - 30 * 24 * 60 * 60 * 1000);
  return { start: isoDate(start), end: isoDate(end) };
}

/** Equity curve with drawdown shading (M20), rendered as a simple SVG. */
function EquityCurveChart({
  curve,
}: {
  curve: Array<{ trade_index: number; equity_inr: string }>;
}) {
  const points = curve
    .map((p) => ({ x: p.trade_index, y: Number(p.equity_inr) }))
    .filter((p) => Number.isFinite(p.y));
  if (points.length < 2) {
    return (
      <p className="text-xs text-terminal-muted">
        Equity curve unavailable — the run returned fewer than 2 equity points.
      </p>
    );
  }
  const W = 640;
  const H = 180;
  const PAD = 8;
  const minY = Math.min(...points.map((p) => p.y));
  const maxY = Math.max(...points.map((p) => p.y));
  const rangeY = maxY - minY || 1;
  const minX = points[0].x;
  const maxX = points[points.length - 1].x;
  const rangeX = maxX - minX || 1;
  const sx = (x: number) => PAD + ((x - minX) / rangeX) * (W - PAD * 2);
  const sy = (y: number) => H - PAD - ((y - minY) / rangeY) * (H - PAD * 2);

  let peak = points[0].y;
  const peaks = points.map((p) => {
    peak = Math.max(peak, p.y);
    return peak;
  });
  const linePath = points.map((p, i) => `${i === 0 ? "M" : "L"}${sx(p.x).toFixed(1)},${sy(p.y).toFixed(1)}`).join(" ");
  const peakPath = points.map((p, i) => `${i === 0 ? "M" : "L"}${sx(p.x).toFixed(1)},${sy(peaks[i]).toFixed(1)}`).join(" ");
  const ddArea =
    points.map((p, i) => `${i === 0 ? "M" : "L"}${sx(p.x).toFixed(1)},${sy(peaks[i]).toFixed(1)}`).join(" ") +
    " " +
    [...points].reverse().map((p) => `L${sx(p.x).toFixed(1)},${sy(p.y).toFixed(1)}`).join(" ") +
    " Z";
  const finalEquity = points[points.length - 1].y;
  const maxDdInr = Math.max(...points.map((p, i) => peaks[i] - p.y));

  return (
    <figure className="space-y-1">
      <svg
        viewBox={`0 0 ${W} ${H}`}
        className="w-full h-auto"
        role="img"
        aria-label={`Equity curve over ${points.length} trades. Equity ranges from ${formatInr(minY, 0)} to ${formatInr(maxY, 0)}, ending at ${formatInr(finalEquity, 0)}. Largest peak-to-trough drawdown ${formatInr(maxDdInr, 0)}, shaded between the running peak and the equity line.`}
      >
        <path d={ddArea} fill="rgba(225,29,72,0.18)" stroke="none" />
        <path d={peakPath} fill="none" className="stroke-terminal-muted" strokeWidth="1" strokeDasharray="4 3" />
        <path d={linePath} fill="none" className="stroke-info" strokeWidth="2" />
      </svg>
      <figcaption className="flex flex-wrap justify-between gap-2 text-data text-terminal-muted tabular-nums">
        <span>Low {formatInr(minY, 0)}</span>
        <span>
          Dashed = running peak · rose shading = drawdown (max {formatInr(maxDdInr, 0)})
        </span>
        <span>High {formatInr(maxY, 0)} · End {formatInr(finalEquity, 0)}</span>
      </figcaption>
    </figure>
  );
}

export default function BacktestingPage() {
  const [runs, setRuns] = useState<BacktestSummary[]>([]);
  const [datasets, setDatasets] = useState<DatasetItem[]>([]);
  const [selectedDatasetId, setSelectedDatasetId] = useState<string>("");
  const [dataSourceMode, setDataSourceMode] = useState<"RECORDED_HISTORY" | "SYNTHETIC">("RECORDED_HISTORY");
  const [historyBarsCount, setHistoryBarsCount] = useState<number | null>(null);
  const [historyStatsError, setHistoryStatsError] = useState<string | null>(null);
  const [selected, setSelected] = useState<BacktestDetail | null>(null);
  const [viewingHistorical, setViewingHistorical] = useState(false);
  const [strategyCode, setStrategyCode] = useState("LONG_CALL_MOMENTUM");
  const [compareSelection, setCompareSelection] = useState<string[]>(DEFAULT_COMPARE);
  const [underlying, setUnderlying] = useState("NIFTY");
  const [holdingMode, setHoldingMode] = useState<"INTRADAY" | "SWING">("INTRADAY");
  const [compareResults, setCompareResults] = useState<BacktestCompareResponse | null>(null);
  const [trailingSlPct, setTrailingSlPct] = useState("");
  const initialWindow = useMemo(defaultWindow, []);
  const [startDate, setStartDate] = useState(initialWindow.start);
  const [endDate, setEndDate] = useState(initialWindow.end);
  const [capitalInr, setCapitalInr] = useState("");
  const [capitalSource, setCapitalSource] = useState("enter capital (risk-limits lookup pending)");
  const [csvName, setCsvName] = useState("");
  const [csvText, setCsvText] = useState("");
  const [csvFileName, setCsvFileName] = useState("");
  const [csvPreview, setCsvPreview] = useState<{ headers: string[]; rows: string[][]; totalRows: number } | null>(null);
  const [csvError, setCsvError] = useState<string | null>(null);
  const [lotSize, setLotSize] = useState("");
  const [lotSizeSource, setLotSizeSource] = useState("lot size lookup pending");
  const [loading, setLoading] = useState(false);
  const [runStartedAt, setRunStartedAt] = useState<number | null>(null);
  const [listLoading, setListLoading] = useState(true);
  const [notice, setNotice] = useState<string | null>(null);
  const [noticeTone, setNoticeTone] = useState<"warning" | "success" | "info">("warning");
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const [detailLoadingId, setDetailLoadingId] = useState<string | null>(null);

  const showNotice = (message: string, tone: "warning" | "success" | "info" = "warning") => {
    setNotice(message);
    setNoticeTone(tone);
  };

  // Elapsed-time hint anchor for long live-stack backtest runs (A5).
  useEffect(() => {
    if (loading) {
      setRunStartedAt((prev) => prev ?? Date.now());
    } else {
      setRunStartedAt(null);
    }
  }, [loading]);

  const loadDetail = useCallback(async (id: string, historical: boolean) => {
    setDetailLoadingId(id);
    try {
      const detail = await apiRequest<BacktestDetail>(`/backtests/${id}`);
      setSelected(detail);
      setViewingHistorical(historical);
    } catch (e) {
      showNotice(e instanceof Error ? e.message : "Failed to load backtest run");
    } finally {
      setDetailLoadingId(null);
    }
  }, []);

  const loadRuns = useCallback(
    async (selectFirstIfEmpty = false) => {
      if (!getStoredAccessToken()) {
        setAuthenticated(false);
        setListLoading(false);
        return;
      }
      setAuthenticated(true);
      try {
        const [list, dsList] = await Promise.all([
          apiRequest<BacktestSummary[]>("/backtests"),
          apiRequest<DatasetItem[]>("/backtests/datasets"),
        ]);
        setRuns(list);
        setDatasets(dsList);
        if (selectFirstIfEmpty && list.length > 0) {
          await loadDetail(list[0].id, true);
        }
      } catch (e) {
        showNotice(e instanceof Error ? e.message : "Failed to load backtests");
      } finally {
        setListLoading(false);
      }
      try {
        const histStats = await apiRequest<{ total_option_bars: number }>("/market/history/stats");
        setHistoryBarsCount(histStats.total_option_bars ?? null);
        setHistoryStatsError(null);
      } catch (e) {
        setHistoryBarsCount(null);
        setHistoryStatsError(e instanceof Error ? e.message : "history stats unavailable");
      }
    },
    [loadDetail]
  );

  const loadCapitalAndLot = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    try {
      const limits = await apiRequest<{ capital_inr: string }>("/risk/limits");
      if (limits.capital_inr && Number(limits.capital_inr) > 0) {
        setCapitalInr((prev) => (prev ? prev : String(Number(limits.capital_inr))));
        setCapitalSource("capital seeded from your risk-limits config — edit if needed");
      } else {
        setCapitalSource("risk-limits config has no capital — enter it manually");
      }
    } catch (e) {
      setCapitalSource(
        `risk-limits lookup failed (${e instanceof Error ? e.message : "error"}) — enter capital manually`
      );
    }
    try {
      const rows = await apiRequest<Array<{ underlying_name: string; instrument_type: string; lot_size: number }>>(
        "/market/watchlist"
      );
      const match =
        rows.find((r) => r.underlying_name === underlying && r.instrument_type === "INDEX") ??
        rows.find((r) => r.underlying_name === underlying);
      if (match && match.lot_size > 0) {
        setLotSize(String(match.lot_size));
        setLotSizeSource(`lot size from scrip master (watchlist) for ${underlying}`);
      } else {
        setLotSizeSource(`lot size for ${underlying} not in scrip master — enter it manually`);
      }
    } catch (e) {
      setLotSizeSource(
        `lot-size lookup failed (${e instanceof Error ? e.message : "error"}) — enter it manually`
      );
    }
  }, [underlying]);

  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
    void loadRuns(true);
  }, [loadRuns]);

  useEffect(() => {
    void loadCapitalAndLot();
  }, [loadCapitalAndLot]);

  const windowError = useMemo(() => {
    if (!startDate || !endDate) return "Choose a start and end date.";
    if (startDate > endDate) return "Start date must be on or before end date.";
    const cap = Number(capitalInr);
    if (!capitalInr || !Number.isFinite(cap) || cap <= 0) return "Enter initial capital greater than ₹0.";
    if (trailingSlPct.trim() !== "") {
      const tsl = Number(trailingSlPct);
      if (!Number.isFinite(tsl) || tsl <= 0 || tsl >= 100)
        return "Trailing SL % must be greater than 0 and less than 100 (e.g. 2.5 for 2.5%).";
    }
    return null;
  }, [startDate, endDate, capitalInr, trailingSlPct]);

  async function runBacktest() {
    if (windowError) {
      showNotice(windowError);
      return;
    }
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
          start_date: startDate,
          end_date: endDate,
          initial_capital_inr: Number(capitalInr).toFixed(2),
          // Full precision: toFixed(2) quantised 2.5% to 3% (M13).
          trailing_sl_pct: trailingSlPct ? (Number(trailingSlPct) / 100).toFixed(4) : null,
          holding_mode: resolvedHolding,
          asset_class: assetClass,
          data_source_mode: selectedDatasetId ? "CSV" : dataSourceMode,
          allow_synthetic: !selectedDatasetId && dataSourceMode === "SYNTHETIC",
          dataset_id: selectedDatasetId || null,
        }),
      });
      await loadDetail(res.id, false);
      await loadRuns();
    } catch (e) {
      showNotice(e instanceof Error ? e.message : "Backtest failed");
    } finally {
      setLoading(false);
    }
  }

  async function runStrategyComparison() {
    if (windowError) {
      showNotice(windowError);
      return;
    }
    if (compareSelection.length < 2) {
      showNotice("Select at least 2 strategies to compare.");
      return;
    }
    setLoading(true);
    setNotice(null);
    try {
      const res = await apiRequest<BacktestCompareResponse>("/backtests/compare", {
        method: "POST",
        body: JSON.stringify({
          strategy_codes: compareSelection,
          underlying_name: underlying,
          start_date: startDate,
          end_date: endDate,
          holding_mode: holdingMode,
          initial_capital_inr: Number(capitalInr).toFixed(2),
          data_source_mode: selectedDatasetId ? "CSV" : dataSourceMode,
          allow_synthetic: !selectedDatasetId && dataSourceMode === "SYNTHETIC",
          dataset_id: selectedDatasetId || null,
        }),
      });
      setCompareResults(res);
    } catch (e) {
      showNotice(e instanceof Error ? e.message : "Strategy comparison failed");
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
      showNotice(`Captured broker dataset '${res.name}' (${res.row_count} option bars).`, "success");
      await loadRuns();
    } catch (e) {
      showNotice(e instanceof Error ? e.message : "Failed to capture broker candle dataset");
    } finally {
      setLoading(false);
    }
  }

  async function handleCsvFile(file: File | null) {
    setCsvError(null);
    setCsvPreview(null);
    setCsvText("");
    setCsvFileName("");
    if (!file) return;
    try {
      const text = await file.text();
      const lines = text.split(/\r?\n/).filter((l) => l.trim().length > 0);
      if (lines.length < 2) {
        setCsvError("CSV needs a header row plus at least one data row.");
        return;
      }
      const headers = lines[0].split(",").map((h) => h.trim());
      const rows = lines.slice(1, 6).map((l) => l.split(",").map((c) => c.trim()));
      setCsvText(text);
      setCsvFileName(file.name);
      setCsvPreview({ headers, rows, totalRows: lines.length - 1 });
      if (!csvName) setCsvName(file.name.replace(/\.csv$/i, ""));
    } catch (e) {
      setCsvError(e instanceof Error ? e.message : "Could not read the selected file");
    }
  }

  async function uploadCsvDataset(e: React.FormEvent) {
    e.preventDefault();
    const lot = Number(lotSize);
    if (!csvName || !csvText) {
      setCsvError("Choose a CSV file and dataset name first.");
      return;
    }
    if (!Number.isFinite(lot) || lot <= 0) {
      setCsvError("Enter a valid lot size (units per lot) before uploading.");
      return;
    }
    setLoading(true);
    setNotice(null);
    try {
      const res = await apiRequest<DatasetItem>("/backtests/datasets/upload", {
        method: "POST",
        body: JSON.stringify({
          name: csvName,
          underlying_name: underlying,
          lot_size: lot,
          csv_text: csvText,
        }),
      });
      setSelectedDatasetId(res.id);
      setCsvName("");
      setCsvText("");
      setCsvFileName("");
      setCsvPreview(null);
      showNotice(`Uploaded CSV dataset '${res.name}' (${res.row_count} rows).`, "success");
      await loadRuns();
    } catch (err) {
      showNotice(err instanceof Error ? err.message : "CSV upload failed");
    } finally {
      setLoading(false);
    }
  }

  const selectedSummary = runs.find((r) => r.id === selected?.id);
  const runWindow = selected
    ? {
        start: selected.start_date ?? selectedSummary?.start_date ?? startDate,
        end: selected.end_date ?? selectedSummary?.end_date ?? endDate,
        capital: selected.initial_capital_inr ?? capitalInr,
        fromPayload: Boolean(selected.start_date ?? selectedSummary?.start_date),
      }
    : null;

  const degradation = useMemo(() => {
    const wf = selected?.reports?.walk_forward;
    if (!wf) return null;
    const isExp = wf.in_sample.trades > 0 ? Number(wf.in_sample.net_pnl_inr) / wf.in_sample.trades : null;
    const oosExp =
      wf.out_of_sample.trades > 0 ? Number(wf.out_of_sample.net_pnl_inr) / wf.out_of_sample.trades : null;
    if (isExp === null || oosExp === null || isExp === 0) return { isExp, oosExp, pct: null as number | null };
    return { isExp, oosExp, pct: ((oosExp - isExp) / Math.abs(isExp)) * 100 };
  }, [selected]);

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Backtesting & Walk-Forward Lab"
          subtitle="Event-driven simulation with Indian F&O charges, slippage, walk-forward OOS, and Monte Carlo checks"
          badge={<ProvenanceBadge label="BACKTEST" />}
        />

        {authenticated === false && (
          <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-terminal-secondary max-w-xl">
              Sign in to run and inspect historical backtests.
            </p>
            <Link
              href="/login?next=/backtesting"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md bg-info-solid hover:bg-info-solid-hover px-4 py-2 text-xs font-semibold text-white transition-colors"
            >
              <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
              Sign in to view backtests
            </Link>
          </div>
        )}

        {/* Run controls (H12): explicit window + capital, never hardcoded */}
        <section aria-label="Backtest run controls" className="terminal-card p-4 space-y-3">
          <SectionHeader title="Run a backtest" />
          <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-xs">
            <label className="space-y-1">
              <span className="block font-medium text-terminal-muted">Underlying</span>
              <select
                value={underlying}
                onChange={(e) => setUnderlying(e.target.value)}
                className="terminal-input w-full min-h-[40px]"
              >
                {["NIFTY", "BANKNIFTY", "FINNIFTY"].map((u) => (
                  <option key={u} value={u}>
                    {u}
                  </option>
                ))}
              </select>
            </label>
            <label className="space-y-1">
              <span className="block font-medium text-terminal-muted">Strategy</span>
              <select
                value={strategyCode}
                onChange={(e) => setStrategyCode(e.target.value)}
                className="terminal-input w-full min-h-[40px]"
              >
                {ALL_STRATEGIES.map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </select>
            </label>
            <label className="space-y-1">
              <span className="block font-medium text-terminal-muted">Start date</span>
              <input
                type="date"
                value={startDate}
                max={endDate || undefined}
                onChange={(e) => setStartDate(e.target.value)}
                className="terminal-input w-full min-h-[40px]"
              />
            </label>
            <label className="space-y-1">
              <span className="block font-medium text-terminal-muted">End date</span>
              <input
                type="date"
                value={endDate}
                min={startDate || undefined}
                onChange={(e) => setEndDate(e.target.value)}
                className="terminal-input w-full min-h-[40px]"
              />
            </label>
            <label className="space-y-1">
              <span className="block font-medium text-terminal-muted">Initial capital (₹)</span>
              <input
                type="number"
                min={1}
                step="any"
                value={capitalInr}
                onChange={(e) => setCapitalInr(e.target.value)}
                placeholder="e.g. 100000"
                className="terminal-input w-full min-h-[40px]"
              />
              <span className="block text-data text-terminal-muted">{capitalSource}</span>
            </label>
            <label className="space-y-1">
              <span className="block font-medium text-terminal-muted">Dataset</span>
              <select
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
                    const ds = datasets.find((d) => d.id === v);
                    if (ds?.start_date) setStartDate(ds.start_date);
                    if (ds?.end_date) setEndDate(ds.end_date);
                  }
                }}
                className="terminal-input w-full min-h-[40px]"
              >
                <option value="__RECORDED__">
                  RECORDED_OPTION_HISTORY ({historyBarsCount !== null ? `${historyBarsCount} bars` : "bar count unavailable"})
                </option>
                <option value="__SYNTHETIC__">SYNTHETIC_BSM_REPLAY (Explicit Simulation Only)</option>
                {datasets.map((d) => (
                  <option key={d.id} value={d.id}>
                    {d.name} ({d.data_source})
                  </option>
                ))}
              </select>
              {historyStatsError && (
                <span className="block text-data text-warn">
                  Recorded-history bar count unavailable: {historyStatsError}
                </span>
              )}
            </label>
            <label className="space-y-1">
              <span className="block font-medium text-terminal-muted">Holding mode</span>
              <select
                value={holdingMode}
                onChange={(e) => setHoldingMode(e.target.value as "INTRADAY" | "SWING")}
                className="terminal-input w-full min-h-[40px]"
              >
                <option value="INTRADAY">INTRADAY</option>
                <option value="SWING">SWING (Multi-Day)</option>
              </select>
            </label>
            <label className="space-y-1">
              <span className="block font-medium text-terminal-muted">Trailing SL % (optional)</span>
              <input
                type="number"
                step="any"
                min="0"
                max="100"
                value={trailingSlPct}
                aria-invalid={
                  trailingSlPct.trim() !== "" &&
                  (!Number.isFinite(Number(trailingSlPct)) ||
                    Number(trailingSlPct) <= 0 ||
                    Number(trailingSlPct) >= 100)
                    ? true
                    : undefined
                }
                onChange={(e) => setTrailingSlPct(e.target.value)}
                placeholder="e.g. 2.5"
                className="terminal-input w-full min-h-[40px]"
              />
              <span className="block text-data text-terminal-muted">Percent, greater than 0 and less than 100.</span>
            </label>
          </div>

          {windowError && (
            <p role="alert" className="text-xs text-loss">
              {windowError}
            </p>
          )}
          <p className="text-data text-terminal-muted">
            Window: {startDate || "—"} → {endDate || "—"} · Capital:{" "}
            {capitalInr && Number(capitalInr) > 0 ? formatInr(capitalInr, 0) : "not set"} · Metrics
            below always show this window and the trade count beside them.
          </p>

          <div className="flex flex-wrap items-center gap-2">
            <Button variant="primary" busy={loading} disabled={Boolean(windowError)} onClick={() => void runBacktest()}>
              <BarChart3 className="w-3.5 h-3.5" aria-hidden="true" />
              Run Backtest
            </Button>
            <Button variant="outline" busy={loading} onClick={() => void fetchBrokerCandlesDataset()}>
              Capture Broker Candles
            </Button>
            {loading && runStartedAt !== null && <RunElapsedHint startedAt={runStartedAt} />}
          </div>

          <fieldset className="space-y-2">
            <legend className="text-xs font-medium text-terminal-muted">
              Strategies to compare (select at least 2; {compareSelection.length} selected)
            </legend>
            <div className="flex flex-wrap gap-1.5">
              {ALL_STRATEGIES.map((s) => {
                const checked = compareSelection.includes(s);
                return (
                  <label
                    key={s}
                    className={`inline-flex min-h-[40px] cursor-pointer items-center gap-1.5 rounded-md border px-2.5 py-2 text-data font-mono ${
                      checked
                        ? "bg-info-solid border-info-solid text-white"
                        : "bg-terminal-panel border-terminal-border text-terminal-secondary"
                    }`}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={(e) =>
                        setCompareSelection((prev) =>
                          e.target.checked ? [...prev, s] : prev.filter((x) => x !== s)
                        )
                      }
                      className="sr-only"
                    />
                    {s}
                  </label>
                );
              })}
            </div>
            <Button
              variant="outline"
              busy={loading}
              disabled={Boolean(windowError) || compareSelection.length < 2}
              onClick={() => void runStrategyComparison()}
            >
              Compare selected strategies
            </Button>
          </fieldset>
        </section>

        {notice && <NoticeBanner message={notice} tone={noticeTone} />}

        {compareResults && (
          <div className="terminal-card overflow-x-auto">
            <div className="px-4 py-2.5 border-b border-terminal-border flex flex-wrap items-center justify-between gap-2 text-xs font-mono bg-terminal-bg/60">
              <span className="font-semibold uppercase tracking-wider text-terminal-muted">
                Strategy comparison ({compareResults.underlying_name} · {compareResults.data_source} ·{" "}
                {startDate} → {endDate} · {formatInr(capitalInr, 0)})
              </span>
              <span className="text-terminal-muted">Sorted by out-of-sample (stitched) expectancy</span>
            </div>
            <Table caption="Strategy comparison results sorted by expectancy" className="min-w-[820px]">
              
              <TableHead>
                <Tr>
                  <Th scope="col" className="">Strategy</Th>
                  <Th scope="col" className="">Asset / Mode</Th>
                  <Th scope="col" className="">Trades</Th>
                  <Th scope="col" className="">Win %</Th>
                  <Th scope="col" className="">PF</Th>
                  <Th scope="col" className="">Expectancy (OOS)</Th>
                  <Th scope="col" className="">Max DD</Th>
                  <Th scope="col" className="">Net P&amp;L</Th>
                </Tr>
              </TableHead>
              <tbody className="divide-y divide-terminal-border">
                {compareResults.results.map((row) => (
                  <Tr key={row.strategy_code} className="hover:bg-terminal-surface/60">
                    <Th scope="row" className="font-semibold text-info">{row.strategy_code}</Th>
                    <Td className="text-terminal-muted">
                      {row.asset_class} · {row.holding_mode}
                    </Td>
                    <Td className="text-terminal-secondary">
                      {row.total_trades}
                      {row.total_trades < 30 && (
                        <span className="ml-1.5">
                          <StatusPill tone="warn">n&lt;30 — weak evidence</StatusPill>
                        </span>
                      )}
                    </Td>
                    <Td className="text-terminal-secondary">{row.win_rate_pct}%</Td>
                    <Td className="text-terminal-secondary">{row.profit_factor}</Td>
                    <Td className={`py-2 font-semibold ${pnlTone(row.expectancy_inr)}`}>
                      {formatInr(row.expectancy_inr, 2, { signed: true })}
                    </Td>
                    <Td className="text-loss">{row.max_drawdown_pct}%</Td>
                    <Td className={`py-2 font-semibold ${pnlTone(row.net_pnl_inr)}`}>
                      {formatInr(row.net_pnl_inr, 2, { signed: true })}
                    </Td>
                  </Tr>
                ))}
              </tbody>
            </Table>
          </div>
        )}

        {/* CSV upload (M20): real file input with parsed preview */}
        <form onSubmit={uploadCsvDataset} className="terminal-card p-3.5 space-y-3 text-xs">
          <SectionHeader title="Upload real NSE historical option CSV" />
          <p className="text-data text-terminal-muted font-mono">
            Expected columns: bar_ts, trading_symbol, expiry_date, strike_price, option_type, open,
            high, low, close, volume, open_interest, spot_price
          </p>
          <div className="grid grid-cols-1 sm:grid-cols-4 gap-2">
            <label className="space-y-1">
              <span className="block font-medium text-terminal-muted">CSV file</span>
              <input
                type="file"
                accept=".csv,text/csv"
                aria-label="Choose CSV file"
                onChange={(e) => void handleCsvFile(e.target.files?.[0] ?? null)}
                className="terminal-input w-full min-h-[40px]"
              />
            </label>
            <label className="space-y-1">
              <span className="block font-medium text-terminal-muted">Dataset name</span>
              <input
                type="text"
                value={csvName}
                onChange={(e) => setCsvName(e.target.value)}
                placeholder="Dataset name (e.g. NIFTY Nov)"
                className="terminal-input w-full min-h-[40px]"
              />
            </label>
            <label className="space-y-1">
              <span className="block font-medium text-terminal-muted">Lot size (units/lot)</span>
              <input
                type="number"
                min={1}
                value={lotSize}
                onChange={(e) => setLotSize(e.target.value)}
                placeholder="Enter lot size"
                className="terminal-input w-full min-h-[40px]"
              />
              <span className="block text-data text-terminal-muted">{lotSizeSource}</span>
            </label>
            <div className="flex items-end">
              <Button type="submit" variant="primary" busy={loading} disabled={!csvName || !csvText}>
                Save CSV Dataset
              </Button>
            </div>
          </div>
          {csvError && (
            <p role="alert" className="text-loss">
              {csvError}
            </p>
          )}
          {csvPreview && (
            <div className="space-y-1.5">
              <p className="font-mono text-terminal-secondary">
                {csvFileName}: {formatNumber(csvPreview.totalRows, 0)} data rows ·{" "}
                {csvPreview.headers.length} columns — preview of first {csvPreview.rows.length} rows:
              </p>
              <div className="overflow-x-auto rounded border border-terminal-border">
                <Table caption={<>Preview of uploaded CSV file {csvFileName}</>} className="min-w-[640px] text-data">
                  
                  <TableHead>
                    <Tr>
                      {csvPreview.headers.map((h) => (
                        <Th scope="col" key={h} className="">{h}</Th>
                      ))}
                    </Tr>
                  </TableHead>
                  <tbody className="divide-y divide-terminal-border">
                    {csvPreview.rows.map((r, i) => (
                      <Tr key={i}>
                        {csvPreview.headers.map((_, j) => (
                          <Td key={j} className="text-terminal-secondary">{r[j] ?? "—"}</Td>
                        ))}
                      </Tr>
                    ))}
                  </tbody>
                </Table>
              </div>
            </div>
          )}
        </form>

        {/* Selected run evidence */}
        {selected?.metrics && runWindow && (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
              {viewingHistorical && (
                <StatusPill tone="warn">
                  Viewing historical run from {runWindow.start} → {runWindow.end}
                </StatusPill>
              )}
              <span className="text-terminal-muted">
                Dataset: {selected.data_source} ({selected.dataset_version})
                {runWindow.fromPayload ? "" : " · window shown is the requested (payload did not echo it)"}
              </span>
              {selected.is_synthetic && <StatusPill tone="warn">Synthetic replay only</StatusPill>}
              {selected.synthetic_warning && (
                <span className="text-warn">{selected.synthetic_warning}</span>
              )}
            </div>

            <div className="flex flex-wrap items-center gap-2 text-xs">
              <StatusPill tone="info">
                Window {runWindow.start} → {runWindow.end}
              </StatusPill>
              <StatusPill tone={selected.metrics.total_trades < 30 ? "warn" : "neutral"}>
                {selected.metrics.total_trades} trades
              </StatusPill>
              <StatusPill tone="neutral">
                Capital {runWindow.capital ? formatInr(runWindow.capital, 0) : "unavailable"}
              </StatusPill>
            </div>
            {selected.metrics.total_trades < 30 && (
              <NoticeBanner
                tone="warning"
                message={`Only ${selected.metrics.total_trades} trades in this window — below the 30-trade minimum for meaningful expectancy. Treat these metrics as weak evidence, not proof of edge.`}
              />
            )}

            <NoticeBanner
              tone="info"
              message="Headline metrics below are out-of-sample (stitched) — the numbers the live gates consume. In-sample figures appear only in the walk-forward panel for context, never as the headline. The backtest runs the live selection stack with documented equivalents where history is unavailable (no ΔOI/VIX/FII/MTF/order-flow series; ML off)."
            />

            <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-6 gap-2.5 text-xs font-mono tabular-nums">
              <div className="terminal-card p-3">
                <div className="text-data text-terminal-muted">NET P&amp;L ({selected.metrics.total_trades} trades)</div>
                <div className={`font-semibold mt-0.5 break-words ${pnlTone(selected.metrics.net_pnl_inr)}`}>
                  {formatInr(selected.metrics.net_pnl_inr, 2, { signed: true })}
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-data text-terminal-muted">TRADES / WIN%</div>
                <div className="text-terminal-text font-semibold mt-0.5">
                  {selected.metrics.total_trades} / {selected.metrics.win_rate_pct}%
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-data text-terminal-muted">PROFIT FACTOR</div>
                <div className="text-terminal-text font-semibold mt-0.5">{selected.metrics.profit_factor}</div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-data text-terminal-muted">EXPECTANCY / TRADE</div>
                <div className={`font-semibold mt-0.5 break-words ${pnlTone(selected.metrics.expectancy_inr)}`}>
                  {formatInr(selected.metrics.expectancy_inr, 2, { signed: true })}
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-data text-terminal-muted">MAX DD%</div>
                <div className="text-loss font-semibold mt-0.5">{selected.metrics.max_drawdown_pct}%</div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-data text-terminal-muted">SHARPE / SORTINO</div>
                <div className="text-terminal-text font-semibold mt-0.5">
                  {selected.metrics.sharpe_ratio} / {selected.metrics.sortino_ratio}
                </div>
              </div>
            </div>

            {selected.reports?.equity_curve && (
              <section aria-label="Equity curve" className="terminal-card p-4 space-y-2">
                <SectionHeader title="Equity curve & drawdown" />
                <EquityCurveChart curve={selected.reports.equity_curve} />
              </section>
            )}

            {Object.keys(selected.metrics.regime_breakdown ?? {}).length > 0 && (
              <section aria-label="Regime breakdown" className="terminal-card overflow-x-auto">
                <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
                  Regime breakdown
                </div>
                <Table caption="Backtest performance by market regime" className="min-w-[560px]">
                  
                  <TableHead>
                    <Tr>
                      <Th scope="col" className="">Regime</Th>
                      <Th scope="col" className="">Trades</Th>
                      <Th scope="col" className="">Win %</Th>
                      <Th scope="col" className="">Net P&amp;L</Th>
                      <Th scope="col" className="">Expectancy / trade</Th>
                    </Tr>
                  </TableHead>
                  <tbody className="divide-y divide-terminal-border">
                    {Object.entries(selected.metrics.regime_breakdown).map(([regime, r]) => (
                      <Tr key={regime} className="hover:bg-terminal-surface/60">
                        <Th scope="row" className="font-semibold text-terminal-text">
                          {regime.replaceAll("_", " ")}
                        </Th>
                        <Td className="text-terminal-secondary">{r.trades}</Td>
                        <Td className="text-terminal-secondary">{r.win_rate_pct}%</Td>
                        <Td className={`py-2 font-semibold ${pnlTone(r.net_pnl_inr)}`}>
                          {formatInr(r.net_pnl_inr, 2, { signed: true })}
                        </Td>
                        <Td className="text-terminal-secondary">
                          {r.trades > 0
                            ? formatInr(Number(r.net_pnl_inr) / r.trades, 2, { signed: true })
                            : "—"}
                        </Td>
                      </Tr>
                    ))}
                  </tbody>
                </Table>
              </section>
            )}

            {selected.reports && (
              <div className="grid grid-cols-1 md:grid-cols-3 gap-3 text-xs font-mono">
                <div className="terminal-card p-3.5 space-y-1.5 text-terminal-secondary">
                  <div className="text-data font-semibold text-terminal-muted uppercase">
                    Walk-Forward (IS vs OOS)
                  </div>
                  <div>
                    In-sample (context only): {selected.reports.walk_forward.in_sample.trades} trades ·{" "}
                    {formatInr(selected.reports.walk_forward.in_sample.net_pnl_inr, 2, { signed: true })}
                    {degradation?.isExp != null &&
                      ` (${formatInr(degradation.isExp, 2, { signed: true })}/trade)`}
                  </div>
                  <div>
                    Out-of-sample (stitched — headline): {selected.reports.walk_forward.out_of_sample.trades} trades ·{" "}
                    {formatInr(selected.reports.walk_forward.out_of_sample.net_pnl_inr, 2, { signed: true })}
                    {degradation?.oosExp != null &&
                      ` (${formatInr(degradation.oosExp, 2, { signed: true })}/trade)`}
                  </div>
                  <div>
                    IS→OOS expectancy change:{" "}
                    {degradation?.pct != null ? (
                      <span className={`font-semibold ${degradation.pct < -25 ? "text-loss" : degradation.pct < 0 ? "text-warn" : "text-profit"}`}>
                        {degradation.pct >= 0 ? "+" : ""}
                        {formatNumber(degradation.pct, 1)}%
                        {degradation.pct < -25 ? " — heavy degradation, likely overfit" : ""}
                      </span>
                    ) : (
                      <span className="text-warn">unavailable (needs trades in both samples)</span>
                    )}
                  </div>
                  {selected.reports.walk_forward.rolling_folds &&
                    selected.reports.walk_forward.rolling_folds.length > 0 && (
                      <div className="pt-1 border-t border-terminal-border space-y-0.5">
                        {selected.reports.walk_forward.rolling_folds.map((f) => (
                          <div key={f.fold}>
                            Fold {f.fold}: IS {f.in_sample.trades}t {formatInr(f.in_sample.net_pnl_inr, 0, { signed: true })} → OOS{" "}
                            {f.out_of_sample.trades}t {formatInr(f.out_of_sample.net_pnl_inr, 0, { signed: true })}
                          </div>
                        ))}
                      </div>
                    )}
                </div>
                <div className="terminal-card p-3.5 space-y-1.5 text-terminal-secondary">
                  <div className="text-data font-semibold text-terminal-muted uppercase">
                    Monte Carlo ({selected.reports.monte_carlo.iterations} runs)
                  </div>
                  <div>
                    P5 (bad tail):{" "}
                    <span className={`font-semibold ${pnlTone(selected.reports.monte_carlo.p5_net_pnl_inr)}`}>
                      {formatInr(selected.reports.monte_carlo.p5_net_pnl_inr, 2, { signed: true })}
                    </span>
                  </div>
                  <div>
                    P50 (median):{" "}
                    <span className={`font-semibold ${pnlTone(selected.reports.monte_carlo.p50_net_pnl_inr)}`}>
                      {formatInr(selected.reports.monte_carlo.p50_net_pnl_inr, 2, { signed: true })}
                    </span>
                  </div>
                  <div>
                    P95 (good tail):{" "}
                    <span className={`font-semibold ${pnlTone(selected.reports.monte_carlo.p95_net_pnl_inr)}`}>
                      {formatInr(selected.reports.monte_carlo.p95_net_pnl_inr, 2, { signed: true })}
                    </span>
                  </div>
                  <div>P95 Max DD: {selected.reports.monte_carlo.p95_max_drawdown_pct}%</div>
                </div>
                <div className="terminal-card p-3.5 space-y-1.5 text-terminal-secondary">
                  <div className="text-data font-semibold text-terminal-muted uppercase">
                    Benchmark Comparison
                  </div>
                  <div>Underlying Hold: {selected.reports.benchmark_comparison.underlying_buy_hold_pct}%</div>
                  <div>Strategy Net: {selected.reports.benchmark_comparison.strategy_net_return_pct}%</div>
                </div>
              </div>
            )}
          </div>
        )}

        {/* Historical runs (L3): real buttons, no aria-selected on <tr> */}
        <section aria-label="Historical backtest runs" className="terminal-card overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
            Historical Runs
          </div>
          {listLoading && runs.length === 0 && authenticated ? (
            <div className="p-4">
              <SkeletonRows rows={4} />
            </div>
          ) : runs.length === 0 && authenticated ? (
            <div className="p-4">
              <EmptyState
                title="No backtest runs recorded yet"
                description="Run a backtest above — its window, trade count and evidence will appear here."
              />
            </div>
          ) : (
            <Table caption="Historical backtest runs; use the View button to load a run" className="min-w-[760px]">
              
              <TableHead>
                <Tr>
                  <Th scope="col" className="">Run</Th>
                  <Th scope="col" className="">Underlying</Th>
                  <Th scope="col" className="">Period</Th>
                  <Th scope="col" className="">Source</Th>
                  <Th scope="col" className="">Trades</Th>
                  <Th scope="col" className="">Win %</Th>
                  <Th scope="col" className="">Net P&amp;L</Th>
                </Tr>
              </TableHead>
              <tbody className="divide-y divide-terminal-border">
                {runs.map((r) => {
                  const isActive = selected?.id === r.id;
                  return (
                    <Tr key={r.id} className={isActive ? "bg-info-bg" : "hover:bg-terminal-surface/60"}>
                      <Td className="">
                        <Button
                          variant={isActive ? "primary" : "outline"}
                          busy={detailLoadingId === r.id}
                          aria-current={isActive ? "true" : undefined}
                          aria-label={`View backtest run for ${r.underlying_name}, ${r.start_date} to ${r.end_date}, ${r.total_trades} trades`}
                          onClick={() => void loadDetail(r.id, true)}
                        >
                          {isActive ? "Viewing" : "View run"}
                        </Button>
                      </Td>
                      <Th scope="row" className="font-semibold text-terminal-text">{r.underlying_name}</Th>
                      <Td className="text-terminal-secondary">
                        {r.start_date} → {r.end_date}
                      </Td>
                      <Td className="text-terminal-muted">{r.data_source}</Td>
                      <Td className="text-terminal-secondary">
                        {r.total_trades}
                        {r.total_trades < 30 && (
                          <span className="ml-1.5">
                            <StatusPill tone="warn">n&lt;30</StatusPill>
                          </span>
                        )}
                      </Td>
                      <Td className="text-terminal-secondary">{r.win_rate_pct}%</Td>
                      <Td className={`py-2 font-semibold ${pnlTone(r.net_pnl_inr)}`}>
                        {formatInr(r.net_pnl_inr, 2, { signed: true })}
                      </Td>
                    </Tr>
                  );
                })}
              </tbody>
            </Table>
          )}
        </section>
      </div>
    </AppShell>
  );
}
