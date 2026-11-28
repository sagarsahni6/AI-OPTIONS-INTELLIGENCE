"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { CandlestickChart, type CandlePoint } from "@/components/charts/CandlestickChart";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import type { DataProvenance } from "@/types/trading";

interface IndexQuote {
  trading_symbol: string;
  underlying_name: string;
  ltp: string;
  change: string;
  change_pct: string;
  provenance: DataProvenance;
  is_fresh: boolean;
}

interface CandleResponse {
  trading_symbol: string;
  underlying_name: string;
  timeframe: string;
  candles: CandlePoint[];
}

const SYMBOLS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "RELIANCE", "TCS"];
const TIMEFRAMES = ["1m", "3m", "5m", "15m", "30m", "60m", "1D"];

export default function MarketPage() {
  const [symbol, setSymbol] = useState("NIFTY");
  const [timeframe, setTimeframe] = useState("5m");
  const [indices, setIndices] = useState<IndexQuote[]>([]);
  const [candles, setCandles] = useState<CandlePoint[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!getStoredAccessToken()) {
      setError("Sign in on /login to stream market quotes and candles.");
      return;
    }
    apiRequest<IndexQuote[]>("/market/indices")
      .then(setIndices)
      .catch((e) => setError(e instanceof Error ? e.message : "Failed to load indices"));
  }, []);

  useEffect(() => {
    if (!getStoredAccessToken()) return;
    apiRequest<CandleResponse>(`/market/candles?symbol=${symbol}&timeframe=${timeframe}&limit=100`)
      .then((res) => {
        setCandles(res.candles);
        setError(null);
      })
      .catch((e) => setError(e instanceof Error ? e.message : "Failed to load candles"));
  }, [symbol, timeframe]);

  const latestClose = candles.length > 0 ? candles[candles.length - 1].close_price : "--";

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border pb-3">
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-lg font-semibold text-white">Live Market &amp; Charts</h1>
              <ProvenanceBadge label="PAPER" />
            </div>
            <p className="text-xs text-terminal-muted">
              NIFTY, BANKNIFTY, FINNIFTY &amp; F&amp;O price action with multi-timeframe candles
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            {SYMBOLS.map((s) => (
              <button
                key={s}
                type="button"
                onClick={() => setSymbol(s)}
                className={`px-2.5 py-1 rounded text-xs font-mono border ${
                  symbol === s
                    ? "bg-sky-500/20 border-sky-500/50 text-sky-200"
                    : "bg-terminal-panel border-terminal-border text-terminal-muted hover:text-white"
                }`}
              >
                {s}
              </button>
            ))}
          </div>
        </div>

        {indices.length > 0 && (
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            {indices.map((idx) => (
              <div
                key={idx.underlying_name}
                onClick={() => setSymbol(idx.underlying_name)}
                className="cursor-pointer rounded-lg border border-terminal-border bg-terminal-panel p-3 hover:border-sky-500/50 transition-colors"
              >
                <div className="flex items-center justify-between">
                  <span className="text-xs font-mono font-semibold text-white">
                    {idx.underlying_name}
                  </span>
                  <ProvenanceBadge label={idx.provenance} />
                </div>
                <div className="mt-1 flex items-baseline justify-between font-mono tabular-nums">
                  <span className="text-lg font-semibold text-white">{idx.ltp}</span>
                  <span
                    className={`text-xs ${
                      Number(idx.change) >= 0 ? "text-emerald-400" : "text-rose-400"
                    }`}
                  >
                    {Number(idx.change) >= 0 ? "+" : ""}
                    {idx.change} ({idx.change_pct}%)
                  </span>
                </div>
              </div>
            ))}
          </div>
        )}

        {error && (
          <div className="rounded border border-amber-500/40 bg-amber-500/10 text-amber-200 px-3 py-2 text-xs">
            {error}
          </div>
        )}

        <div className="rounded-lg border border-terminal-border bg-terminal-panel p-3 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-3 text-xs font-mono">
              <span className="text-white font-semibold">{symbol}</span>
              <span className="text-terminal-muted">Last Close:</span>
              <span className="text-sky-300 tabular-nums">{latestClose}</span>
            </div>
            <div className="flex items-center gap-1">
              {TIMEFRAMES.map((tf) => (
                <button
                  key={tf}
                  type="button"
                  onClick={() => setTimeframe(tf)}
                  className={`px-2 py-1 rounded text-[11px] font-mono ${
                    timeframe === tf
                      ? "bg-sky-600 text-white"
                      : "bg-terminal-bg text-terminal-muted hover:text-white"
                  }`}
                >
                  {tf}
                </button>
              ))}
            </div>
          </div>

          <CandlestickChart candles={candles} height={420} />
        </div>
      </div>
    </AppShell>
  );
}
