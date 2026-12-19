"use client";

import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import { Activity, BarChart3, LineChart, RefreshCw, X } from "lucide-react";
import dynamic from "next/dynamic";
import {
  tokenColor,
  type CandlePoint,
  type ChartPriceLine,
  type OverlayLinePoint,
} from "@/components/charts/CandlestickChart";
import { SkeletonRows } from "@/components/common/ui";

// lightweight-charts requires window/DOM: keep it in a lazy chunk even
// inside the (already lazy) drawer (D1). Fallback reserves the 340px
// chart height so the drawer does not shift while the chunk loads.
const CandlestickChart = dynamic(
  () => import("@/components/charts/CandlestickChart").then((m) => m.CandlestickChart),
  {
    ssr: false,
    loading: () => (
      <div className="h-[340px]" aria-busy="true">
        <SkeletonRows rows={5} />
      </div>
    ),
  }
);
import { apiRequest } from "@/lib/api";
import { formatInr } from "@/lib/format";
import type { BacktestResult, Horizon } from "./types";
import { Button, IconButton, Backdrop } from "@/components/common/ui";

function computeEmaOverlay(candles: CandlePoint[], period: number): OverlayLinePoint[] {
  if (candles.length === 0) return [];
  const k = 2 / (period + 1);
  let ema = Number(candles[0].close_price);
  return candles.map((c, idx) => {
    const close = Number(c.close_price);
    ema = idx === 0 ? close : close * k + ema * (1 - k);
    return { time: c.candle_ts_utc, value: Number(ema.toFixed(2)) };
  });
}

export function SignalChartDrawer({
  symbol,
  horizon,
  capitalInr,
  entryPrice,
  stopLoss,
  target1,
  target2,
  onClose,
}: {
  symbol: string;
  horizon: Horizon;
  capitalInr: number;
  entryPrice?: number;
  stopLoss?: number;
  target1?: number;
  target2?: number;
  onClose: () => void;
}) {
  const titleId = useId();
  const panelRef = useRef<HTMLDivElement | null>(null);
  const closeRef = useRef<HTMLButtonElement | null>(null);
  const previouslyFocusedRef = useRef<Element | null>(null);
  const [candles, setCandles] = useState<CandlePoint[]>([]);
  const [loadingChart, setLoadingChart] = useState(false);
  const [backtest, setBacktest] = useState<BacktestResult | null>(null);
  const [runningBt, setRunningBt] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Modal drawer semantics (M36): focus moves in on open and is restored on
  // close, Escape closes, Tab stays trapped inside the dialog.
  useEffect(() => {
    previouslyFocusedRef.current = document.activeElement;
    const t = window.setTimeout(() => closeRef.current?.focus(), 0);
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        onClose();
        return;
      }
      if (e.key !== "Tab" || !panelRef.current) return;
      const focusables = panelRef.current.querySelectorAll<HTMLElement>(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])'
      );
      if (focusables.length === 0) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.clearTimeout(t);
      window.removeEventListener("keydown", onKeyDown);
      const prev = previouslyFocusedRef.current;
      if (prev instanceof HTMLElement) prev.focus();
    };
  }, [onClose]);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      setLoadingChart(true);
      setError(null);
      setBacktest(null);
      try {
        const res = await apiRequest<{ candles: CandlePoint[] }>(
          `/market/candles?symbol=${encodeURIComponent(symbol)}&timeframe=1D&limit=120`
        );
        if (!cancelled) {
          setCandles(res.candles || []);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to load daily candles");
        }
      } finally {
        if (!cancelled) setLoadingChart(false);
      }
    }
    void load();
    return () => {
      cancelled = true;
    };
  }, [symbol]);

  const handleRunBacktest = async () => {
    setRunningBt(true);
    setError(null);
    try {
      const res = await apiRequest<BacktestResult>(
        `/equity-delivery/backtest/${encodeURIComponent(symbol)}`,
        {
          method: "POST",
          body: JSON.stringify({ horizon, lookback_days: 90, capital_inr: capitalInr }),
        }
      );
      setBacktest(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to run 90D backtest");
    } finally {
      setRunningBt(false);
    }
  };

  const { ema9, ema20 } = useMemo(() => {
    const sorted = [...candles].sort(
      (a, b) => new Date(a.candle_ts_utc).getTime() - new Date(b.candle_ts_utc).getTime()
    );
    return {
      ema9: computeEmaOverlay(sorted, 9),
      ema20: computeEmaOverlay(sorted, 20),
    };
  }, [candles]);

  const priceLines = useMemo<ChartPriceLine[]>(() => {
    const lines: ChartPriceLine[] = [];
    if (stopLoss && stopLoss > 0) lines.push({ price: stopLoss, color: tokenColor("--loss-solid", "#e11d48"), title: `SL ₹${stopLoss}` });
    if (entryPrice && entryPrice > 0) {
      lines.push({ price: entryPrice, color: tokenColor("--info-solid", "#0284c7"), title: `Entry ₹${entryPrice}`, lineStyle: 0 });
    }
    if (target1 && target1 > 0) lines.push({ price: target1, color: tokenColor("--profit-solid", "#10b981"), title: `T1 ₹${target1}` });
    if (target2 && target2 > 0) lines.push({ price: target2, color: tokenColor("--profit-solid", "#059669"), title: `T2 ₹${target2}` });
    return lines;
  }, [entryPrice, stopLoss, target1, target2]);

  return (
    <div className="fixed inset-0 z-[60] flex items-end sm:items-center justify-center p-3 sm:p-4" role="presentation">
      <Backdrop className="absolute" label="Close chart dialog" onClick={onClose} />
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="relative w-full max-w-5xl max-h-[92vh] overflow-y-auto rounded-lg border border-info/40 bg-terminal-panel shadow-panel-md"
      >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border px-4 py-2.5 bg-terminal-surface/50">
        <div className="flex items-center gap-2">
          <LineChart className="w-4 h-4 text-info" />
          <h2 id={titleId} className="text-sm font-semibold text-terminal-text">
            {symbol} — Daily Candlestick + EMA 9/20 + Risk Levels ({horizon})
          </h2>
        </div>
        <div className="flex items-center gap-2">
          <Button variant="ai" onClick={handleRunBacktest} disabled={runningBt}>
            {runningBt ? <RefreshCw className="w-3.5 h-3.5 animate-spin" /> : <BarChart3 className="w-3.5 h-3.5" />}
            <span>{runningBt ? "Simulating 90D..." : "Run 90D Backtest"}</span>
          </Button>
          <IconButton label={`Close chart dialog for ${symbol}`} variant="outline" ref={closeRef} onClick={onClose}>
            <X className="w-4 h-4" aria-hidden="true" />
          </IconButton>
        </div>
      </div>

      {error && (
        <div role="alert" className="px-4 py-2 text-xs text-loss bg-loss/10 border-b border-terminal-border">
          {error}
        </div>
      )}

      <div className="p-3 grid grid-cols-1 lg:grid-cols-3 gap-3">
        <div className="lg:col-span-2">
          {loadingChart ? (
            <div className="h-[340px] flex items-center justify-center text-xs text-terminal-muted border border-terminal-border rounded-lg">
              Loading 1D candles for {symbol}...
            </div>
          ) : (
            <CandlestickChart candles={candles} ema9={ema9} ema20={ema20} priceLines={priceLines} height={340} />
          )}
        </div>

        <div className="rounded-lg border border-terminal-border bg-terminal-bg/60 p-3 flex flex-col justify-between space-y-3 text-xs">
          {!backtest ? (
            <div className="space-y-2 my-auto text-center">
              <Activity className="w-6 h-6 text-violet mx-auto" />
              <div className="font-semibold text-terminal-text">Walk-Forward 90D Strategy Test</div>
              <p className="text-data text-terminal-muted">
                Simulates historical {horizon} entries across trailing 90 daily candles with zero look-ahead,
                staged 50% T1 booking, and ATR Trailing SL.
              </p>
              <Button variant="ai" onClick={handleRunBacktest} disabled={runningBt}>
                {runningBt ? "Running..." : `Backtest ${symbol}`}
              </Button>
            </div>
          ) : (
            <div className="space-y-3">
              <div className="flex items-center justify-between">
                <span className="font-semibold text-terminal-text">90D Backtest Results</span>
                <span className="text-data font-mono text-terminal-muted">{backtest.total_trades} trades</span>
              </div>
              <div className="grid grid-cols-2 gap-2 font-mono text-data">
                <div className="rounded border border-terminal-border p-2 bg-terminal-surface/40">
                  <div className="text-data text-terminal-muted">Win Rate</div>
                  <div className="text-sm font-bold text-profit">
                    {backtest.win_rate_pct}%
                  </div>
                </div>
                <div className="rounded border border-terminal-border p-2 bg-terminal-surface/40">
                  <div className="text-meta text-terminal-muted">Profit Factor</div>
                  <div className="text-sm font-bold text-info">{backtest.profit_factor}x</div>
                </div>
                <div className="rounded border border-terminal-border p-2 bg-terminal-surface/40">
                  <div className="text-meta text-terminal-muted">Expectancy / Trade</div>
                  <div
                    className={`text-sm font-bold ${
                      backtest.expectancy_pct >= 0
                        ? "text-profit"
                        : "text-loss"
                    }`}
                  >
                    {backtest.expectancy_pct >= 0 ? "+" : ""}
                    {backtest.expectancy_pct}%
                  </div>
                </div>
                <div className="rounded border border-terminal-border p-2 bg-terminal-surface/40">
                  <div className="text-meta text-terminal-muted">Max DD • Avg Hold</div>
                  <div className="text-xs font-bold text-terminal-text">
                    {backtest.max_drawdown_pct}% • {backtest.avg_hold_days}d
                  </div>
                </div>
              </div>

              {backtest.recent_trades.length > 0 ? (
                <div className="space-y-1 max-h-40 overflow-y-auto pr-1">
                  <div className="text-meta uppercase text-terminal-muted font-semibold">Recent Simulated Trades</div>
                  {backtest.recent_trades.map((tr, i) => (
                    <div
                      key={i}
                      className="flex items-center justify-between text-meta font-mono border-b border-terminal-border/60 py-1"
                    >
                      <span className="text-terminal-muted">
                        {tr.entry_date} ({tr.hold_days}d · {tr.exit_reason})
                      </span>
                      <span
                        className={
                          tr.return_pct >= 0
                            ? "text-profit font-semibold"
                            : "text-loss font-semibold"
                        }
                      >
                        {tr.return_pct >= 0 ? "+" : ""}
                        {tr.return_pct}% ({formatInr(tr.exit_price)})
                      </span>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="text-data text-terminal-muted">{backtest.note || "No historical triggers found."}</p>
              )}
            </div>
          )}
        </div>
      </div>
      </div>
    </div>
  );
}
