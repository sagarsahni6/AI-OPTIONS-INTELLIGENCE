"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import {
  CandlestickChart,
  type CandlePoint,
  type OverlayLinePoint,
} from "@/components/charts/CandlestickChart";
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
}

interface CandleResponse {
  candles: CandlePoint[];
}

interface IndicatorData {
  ema_9: string | null;
  ema_20: string | null;
  ema_50: string | null;
  vwap: string | null;
  rsi_14: string | null;
  macd: string | null;
  atr_14: string | null;
  adx_14: string | null;
  support_levels: string[];
  resistance_levels: string[];
  breakout_signal: string;
  series: {
    ema9: OverlayLinePoint[];
    ema20: OverlayLinePoint[];
    vwap: OverlayLinePoint[];
  };
}

interface RegimeData {
  regime: string;
  bias: string;
  trend_strength: string;
  volatility_regime: string;
}

const SYMBOLS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "RELIANCE", "TCS"];
const TIMEFRAMES = ["1m", "3m", "5m", "15m", "30m", "60m", "1D"];

export default function MarketPage() {
  const [symbol, setSymbol] = useState("NIFTY");
  const [timeframe, setTimeframe] = useState("5m");
  const [indices, setIndices] = useState<IndexQuote[]>([]);
  const [candles, setCandles] = useState<CandlePoint[]>([]);
  const [indicators, setIndicators] = useState<IndicatorData | null>(null);
  const [regime, setRegime] = useState<RegimeData | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!getStoredAccessToken()) {
      setError("Sign in on /login to stream market quotes, candles, and indicators.");
      return;
    }
    apiRequest<IndexQuote[]>("/market/indices")
      .then(setIndices)
      .catch((e) => setError(e instanceof Error ? e.message : "Failed to load indices"));
  }, []);

  useEffect(() => {
    if (!getStoredAccessToken()) return;
    let cancelled = false;
    setLoading(true);
    setCandles([]);
    setIndicators(null);
    setRegime(null);
    Promise.all([
      apiRequest<CandleResponse>(`/market/candles?symbol=${symbol}&timeframe=${timeframe}&limit=100`),
      apiRequest<IndicatorData>(`/analytics/indicators?symbol=${symbol}&timeframe=${timeframe}&limit=100`),
      apiRequest<RegimeData>(`/analytics/market-regime?symbol=${symbol}&timeframe=${timeframe}`),
    ])
      .then(([cRes, iRes, rRes]) => {
        if (cancelled) return;
        setCandles(cRes.candles);
        setIndicators(iRes);
        setRegime(rRes);
        setError(null);
      })
      .catch((e) => {
        if (!cancelled) {
          setError(e instanceof Error ? e.message : "Failed to load market analytics");
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [symbol, timeframe]);

  const latestClose = candles.length > 0 ? candles[candles.length - 1].close_price : "--";
  const feedProvenance: DataProvenance = indices[0]?.provenance ?? "PAPER";

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border pb-3">
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-lg font-semibold text-white">Live Market &amp; Charts</h1>
              <ProvenanceBadge label={feedProvenance} />
              {regime && (
                <span className="text-[10px] font-mono px-2 py-0.5 rounded border border-sky-500/40 bg-sky-500/15 text-sky-300">
                  REGIME: {regime.regime} ({regime.bias})
                </span>
              )}
            </div>
            <p className="text-xs text-terminal-muted">
              Candlesticks, EMA 9/20/50, VWAP, RSI, MACD, ATR, Support/Resistance &amp; Regime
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
                  <span className="text-xs font-mono font-semibold text-white">{idx.underlying_name}</span>
                  <ProvenanceBadge label={idx.provenance} />
                </div>
                <div className="mt-1 flex items-baseline justify-between font-mono tabular-nums">
                  <span className="text-lg font-semibold text-white">{idx.ltp}</span>
                  <span className={`text-xs ${Number(idx.change) >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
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
              {loading && <span className="text-sky-400">Loading...</span>}
              <span className="text-sky-300 tabular-nums">Close: {latestClose}</span>
              <span className="text-sky-400">EMA9: {indicators?.ema_9 ?? "-"}</span>
              <span className="text-amber-400">EMA20: {indicators?.ema_20 ?? "-"}</span>
              <span className="text-purple-400">VWAP: {indicators?.vwap ?? "-"}</span>
            </div>
            <div className="flex items-center gap-1">
              {TIMEFRAMES.map((tf) => (
                <button
                  key={tf}
                  type="button"
                  onClick={() => setTimeframe(tf)}
                  className={`px-2 py-1 rounded text-[11px] font-mono ${
                    timeframe === tf ? "bg-sky-600 text-white" : "bg-terminal-bg text-terminal-muted hover:text-white"
                  }`}
                >
                  {tf}
                </button>
              ))}
            </div>
          </div>

          <CandlestickChart
            candles={candles}
            ema9={indicators?.series?.ema9 || []}
            ema20={indicators?.series?.ema20 || []}
            vwap={indicators?.series?.vwap || []}
            height={400}
          />

          {indicators && (
            <div className="grid grid-cols-2 sm:grid-cols-6 gap-2 pt-2 border-t border-terminal-border text-xs font-mono tabular-nums">
              <div>
                <span className="text-terminal-muted">RSI(14): </span>
                <span className="text-white">{indicators.rsi_14 ?? "-"}</span>
              </div>
              <div>
                <span className="text-terminal-muted">MACD: </span>
                <span className="text-white">{indicators.macd ?? "-"}</span>
              </div>
              <div>
                <span className="text-terminal-muted">ATR(14): </span>
                <span className="text-white">{indicators.atr_14 ?? "-"}</span>
              </div>
              <div>
                <span className="text-terminal-muted">ADX(14): </span>
                <span className="text-white">{indicators.adx_14 ?? "-"}</span>
              </div>
              <div>
                <span className="text-terminal-muted">S: </span>
                <span className="text-emerald-300">{indicators.support_levels.slice(-2).join(", ") || "-"}</span>
              </div>
              <div>
                <span className="text-terminal-muted">R: </span>
                <span className="text-rose-300">{indicators.resistance_levels.slice(-2).join(", ") || "-"}</span>
              </div>
            </div>
          )}
        </div>
      </div>
    </AppShell>
  );
}
