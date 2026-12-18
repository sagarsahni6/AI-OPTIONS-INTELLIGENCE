"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { LogIn } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import {
  CandlestickChart,
  type CandlePoint,
  type OverlayLinePoint,
} from "@/components/charts/CandlestickChart";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { EmptyState, PageHeader } from "@/components/common/TerminalUI";
import { Button, PanelError, SectionHeader, SkeletonRows, StaleChip, StatusPill } from "@/components/common/ui";
import { useTerminal } from "@/components/common/TerminalProvider";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { ApiError, apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatIstTime, formatNumber } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import type { DataProvenance } from "@/types/trading";
import type {
  MtfConfluenceResponse,
  OrderFlowData,
  SectorRotationResponse,
  VolumeProfileData,
} from "@/types/v2";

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
  supertrend?: string | null;
  supertrend_direction?: string;
  vwap_upper_1sd?: string | null;
  vwap_lower_1sd?: string | null;
  cpr?: Record<string, string>;
  orb?: Record<string, string>;
  volume_profile?: VolumeProfileData;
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
const TF_STEP_MS: Record<string, number> = {
  "1m": 60_000,
  "3m": 180_000,
  "5m": 300_000,
  "15m": 900_000,
  "30m": 1_800_000,
  "60m": 3_600_000,
};

function biasTone(bias: string | undefined): "profit" | "loss" | "neutral" {
  if (bias === "BULLISH") return "profit";
  if (bias === "BEARISH") return "loss";
  return "neutral";
}

export default function MarketPage() {
  const { activeProvenance } = useTerminal();
  const [symbol, setSymbol] = useState("NIFTY");
  const [timeframe, setTimeframe] = useState("5m");
  const [indices, setIndices] = useState<IndexQuote[]>([]);
  const [candles, setCandles] = useState<CandlePoint[]>([]);
  const [indicators, setIndicators] = useState<IndicatorData | null>(null);
  const [regime, setRegime] = useState<RegimeData | null>(null);
  const [mtf, setMtf] = useState<MtfConfluenceResponse | null>(null);
  const [orderFlow, setOrderFlow] = useState<OrderFlowData | null>(null);
  const [sectorData, setSectorData] = useState<SectorRotationResponse | null>(null);
  const [liveLtp, setLiveLtp] = useState<string | null>(null);
  const [lastTickTsUtc, setLastTickTsUtc] = useState<string | null>(null);
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const [switching, setSwitching] = useState(false);
  const [chartLoadedFor, setChartLoadedFor] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [indicesError, setIndicesError] = useState<string | null>(null);
  const [sectorError, setSectorError] = useState<string | null>(null);
  const [mtfError, setMtfError] = useState<string | null>(null);
  const [indicesAt, setIndicesAt] = useState<number | null>(null);
  const [chartAt, setChartAt] = useState<number | null>(null);
  const [regimeAt, setRegimeAt] = useState<number | null>(null);
  const [mtfAt, setMtfAt] = useState<number | null>(null);
  const [sectorAt, setSectorAt] = useState<number | null>(null);
  const symbolRef = useRef(symbol);
  const timeframeRef = useRef(timeframe);
  symbolRef.current = symbol;
  timeframeRef.current = timeframe;
  const requestSeqRef = useRef(0);

  const handleStreamMessage = useCallback((msg: LiveStreamMessage) => {
    if (msg.channel !== "market:quotes") return;
    const p = msg.payload;
    if (typeof p.underlying_name !== "string") return;

    if (msg.event_type === "INDEX_QUOTE") {
      setIndices((prev) =>
        prev.map((item) =>
          item.underlying_name === p.underlying_name
            ? {
                ...item,
                ltp: String(p.ltp ?? item.ltp),
                change: String(p.change ?? item.change),
                change_pct: String(p.change_pct ?? item.change_pct),
                provenance: (p.provenance as DataProvenance) || item.provenance,
              }
            : item
        )
      );
      setIndicesAt(Date.now());
    }

    if (p.underlying_name === symbolRef.current && p.ltp != null) {
      const livePx = Number(p.ltp);
      if (Number.isFinite(livePx) && livePx > 0) {
        setLiveLtp(String(p.ltp));
        setLastTickTsUtc(String(p.quote_ts_utc ?? msg.ts_utc));
        if (p.order_flow && typeof p.order_flow === "object") {
          setOrderFlow(p.order_flow as OrderFlowData);
        }
        setCandles((prev) => {
          if (prev.length === 0) return prev;
          const last = prev[prev.length - 1];
          const stepMs = TF_STEP_MS[timeframeRef.current];
          const tickMs = p.quote_ts_utc ? Date.parse(String(p.quote_ts_utc)) : Date.now();
          const lastMs = Date.parse(last.candle_ts_utc);
          if (stepMs && Number.isFinite(tickMs) && Number.isFinite(lastMs) && tickMs >= lastMs + stepMs) {
            const bucketOffset = Math.floor((tickMs - lastMs) / stepMs) * stepMs;
            const nextIso = new Date(lastMs + bucketOffset).toISOString();
            return [
              ...prev,
              {
                candle_ts_utc: nextIso,
                open_price: livePx,
                high_price: livePx,
                low_price: livePx,
                close_price: livePx,
                volume: 0,
              },
            ];
          }
          const nextHigh = Math.max(Number(last.high_price), livePx);
          const nextLow = Math.min(Number(last.low_price), livePx);
          return [
            ...prev.slice(0, -1),
            {
              ...last,
              close_price: livePx,
              high_price: nextHigh,
              low_price: nextLow,
            },
          ];
        });
      }
    }
  }, []);

  const { connected: wsConnected } = useLiveStream(["market:quotes"], {
    onMessage: handleStreamMessage,
  });

  const loadIndices = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setAuthenticated(false);
      return;
    }
    setAuthenticated(true);
    try {
      const rows = await apiRequest<IndexQuote[]>("/market/indices");
      setIndices(rows);
      setIndicesAt(Date.now());
      setIndicesError(null);
    } catch (e) {
      setIndicesError(e instanceof Error ? e.message : "Failed to load indices");
    }
  }, []);

  const loadSectors = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    try {
      const res = await apiRequest<SectorRotationResponse>("/analytics/sectors");
      setSectorData(res);
      setSectorAt(Date.now());
      setSectorError(null);
    } catch (e) {
      setSectorError(e instanceof Error ? e.message : "Failed to load sector rotation");
    }
  }, []);

  // M33: on symbol/timeframe switch keep previous data visible (dimmed)
  // under a loading overlay instead of clearing the chart.
  const fetchMarketBundle = useCallback(
    async (isSwitch: boolean) => {
      if (!getStoredAccessToken()) {
        setAuthenticated(false);
        return;
      }
      setAuthenticated(true);
      const seq = ++requestSeqRef.current;
      const forSymbol = symbolRef.current;
      const forTf = timeframeRef.current;
      if (isSwitch) setSwitching(true);
      const isCurrent = () => requestSeqRef.current === seq;
      try {
        const [cRes, iRes, rRes] = await Promise.all([
          apiRequest<CandleResponse>(`/market/candles?symbol=${forSymbol}&timeframe=${forTf}&limit=100`),
          apiRequest<IndicatorData>(`/analytics/indicators?symbol=${forSymbol}&timeframe=${forTf}&limit=100`),
          apiRequest<RegimeData>(`/analytics/market-regime?symbol=${forSymbol}&timeframe=${forTf}`),
        ]);
        if (!isCurrent()) return;
        setCandles(cRes.candles);
        setIndicators(iRes);
        setRegime(rRes);
        setChartAt(Date.now());
        setRegimeAt(Date.now());
        setChartLoadedFor(`${forSymbol} ${forTf}`);
        setError(null);
      } catch (e) {
        if (!isCurrent()) return;
        if (!(e instanceof ApiError && e.code === "ABORTED")) {
          setError(e instanceof Error ? e.message : "Failed to load market analytics");
        }
      } finally {
        if (isCurrent()) setSwitching(false);
      }

      try {
        const mtfRes = await apiRequest<MtfConfluenceResponse>(`/analytics/mtf-confluence?symbol=${forSymbol}`);
        if (!isCurrent()) return;
        setMtf(mtfRes);
        setMtfAt(Date.now());
        setMtfError(null);
      } catch (e) {
        if (!isCurrent()) return;
        setMtfError(e instanceof Error ? e.message : "MTF confluence unavailable");
      }

      try {
        const qRes = await apiRequest<{ ltp?: string; quote_ts_utc?: string; order_flow?: OrderFlowData }>(
          `/market/quotes?symbol=${forSymbol}`
        );
        if (!isCurrent()) return;
        if (qRes?.order_flow) setOrderFlow(qRes.order_flow);
        if (qRes?.ltp) setLiveLtp(String(qRes.ltp));
        if (qRes?.quote_ts_utc) setLastTickTsUtc(String(qRes.quote_ts_utc));
      } catch (e) {
        if (!isCurrent()) return;
        setMtfError((prev) => prev ?? (e instanceof Error ? `Quote snapshot unavailable: ${e.message}` : "Quote snapshot unavailable"));
      }
    },
    []
  );

  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
    void loadIndices();
    void loadSectors();
  }, [loadIndices, loadSectors]);

  useEffect(() => {
    // Symbol/timeframe changed: fetch with previous data kept on screen.
    void fetchMarketBundle(true);
  }, [symbol, timeframe, fetchMarketBundle]);

  // H40: visibility-paused polling; REST backs off while WS is healthy.
  usePolling(
    () => fetchMarketBundle(false),
    wsConnected ? 60000 : 20000,
    { enabled: authenticated === true, runImmediately: false }
  );
  usePolling(loadIndices, wsConnected ? 60000 : 20000, {
    enabled: authenticated === true,
    runImmediately: false,
  });
  usePolling(loadSectors, 60000, { enabled: authenticated === true, runImmediately: false });

  const latestClose = liveLtp ?? (candles.length > 0 ? candles[candles.length - 1].close_price : null);
  const feedProvenance: DataProvenance = indices[0]?.provenance ?? activeProvenance;
  const tickMs = lastTickTsUtc ? Date.parse(lastTickTsUtc) : null;
  const chartStale = error !== null && candles.length > 0;
  const showingPrevious = switching && chartLoadedFor !== null && chartLoadedFor !== `${symbol} ${timeframe}`;

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Live Market & Charts"
          subtitle="Candlesticks, EMA 9/20/50, VWAP, RSI, MACD, ATR, Support/Resistance & Regime"
          badge={
            <>
              <ProvenanceBadge label={feedProvenance} />
              <StatusPill tone={wsConnected ? "profit" : "neutral"}>
                {wsConnected ? "WS LIVE" : "REST"}
              </StatusPill>
              {regime ? (
                <StatusPill tone={biasTone(regime.bias)}>
                  Regime: {regime.regime.replaceAll("_", " ")} ({regime.bias})
                </StatusPill>
              ) : (
                <StatusPill tone="warn">Regime: unknown</StatusPill>
              )}
              <StaleChip updatedAt={regimeAt} />
            </>
          }
          actions={
            <div
              role="radiogroup"
              aria-label="Select symbol"
              className="flex flex-wrap items-center gap-1.5"
            >
              {SYMBOLS.map((s) => (
                <button
                  key={s}
                  type="button"
                  role="radio"
                  aria-checked={symbol === s}
                  onClick={() => setSymbol(s)}
                  className={`min-h-[40px] px-3 py-2 rounded-md text-xs font-mono font-medium border transition-colors ${symbol === s
                      ? "bg-sky-700 border-sky-700 text-white shadow-panel"
                      : "bg-terminal-panel border-terminal-border-strong text-terminal-secondary hover:bg-terminal-surface hover:text-terminal-text"
                    }`}
                >
                  {s}
                </button>
              ))}
            </div>
          }
        />

        {authenticated === false && (
          <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-terminal-secondary max-w-xl">
              Sign in to stream market quotes, candles, and indicators. No placeholder market data
              is shown while signed out.
            </p>
            <Link
              href="/login?next=/market"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md bg-sky-700 hover:bg-sky-800 px-4 py-2 text-xs font-semibold text-white transition-colors"
            >
              <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
              Sign in to view market
            </Link>
          </div>
        )}

        <section aria-label="Index quotes" className="space-y-2">
          <SectionHeader title="Indices" actions={<StaleChip updatedAt={indicesAt} />} />
          {indicesError && indices.length === 0 && authenticated ? (
            <PanelError message={`Indices unavailable: ${indicesError}`} onRetry={() => void loadIndices()} />
          ) : indices.length === 0 && authenticated ? (
            <SkeletonRows rows={2} />
          ) : (
            <>
              {indicesError && (
                <div className="flex flex-wrap items-center gap-2 text-xs text-amber-800">
                  <span>Refresh failed ({indicesError}) — showing last indices from {formatIstTime(indicesAt)}.</span>
                  <Button variant="outline" onClick={() => void loadIndices()}>
                    Retry
                  </Button>
                </div>
              )}
              <div className={`grid grid-cols-1 sm:grid-cols-3 gap-3 ${indicesError ? "opacity-60" : ""}`}>
                {indices.map((idx) => {
                  const isPositive = Number(idx.change) >= 0;
                  const isSelected = symbol === idx.underlying_name;
                  return (
                    <button
                      key={idx.underlying_name}
                      type="button"
                      onClick={() => setSymbol(idx.underlying_name)}
                      aria-pressed={isSelected}
                      className={`min-h-[40px] text-left rounded-lg border p-3.5 transition-all shadow-panel ${isSelected
                          ? "border-sky-600 bg-sky-50/40 ring-1 ring-sky-600/20"
                          : "border-terminal-border bg-terminal-panel hover:border-sky-300"
                        }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-xs font-mono font-semibold text-terminal-text">
                          {idx.underlying_name}
                        </span>
                        <span className="flex items-center gap-1.5">
                          <ProvenanceBadge label={idx.provenance} />
                          <StaleChip updatedAt={indicesAt} />
                        </span>
                      </div>
                      <div className="mt-1.5 flex flex-wrap items-baseline justify-between gap-2 font-mono tabular-nums">
                        <span className="text-lg font-semibold text-terminal-text break-words">
                          {formatNumber(idx.ltp, 2)}
                        </span>
                        <span className={`text-xs font-semibold ${isPositive ? "text-emerald-700" : "text-rose-700"}`}>
                          {isPositive ? "▲ +" : "▼ "}
                          {formatNumber(idx.change, 2)} ({formatNumber(idx.change_pct, 2)}%)
                        </span>
                      </div>
                    </button>
                  );
                })}
              </div>
            </>
          )}
        </section>

        <section aria-label="Chart and indicators" className="terminal-card p-3.5 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-3 text-xs font-mono">
              <span className="text-terminal-text font-bold">{symbol}</span>
              <StaleChip updatedAt={chartAt} />
              {switching && (
                <StatusPill tone="info">
                  Loading {symbol} {timeframe}…
                </StatusPill>
              )}
              <span className="text-terminal-text font-semibold tabular-nums">
                LTP: {latestClose !== null ? formatNumber(latestClose, 2) : "Unavailable"}
                {tickMs ? ` (${formatIstTime(tickMs)})` : ""}
              </span>
              <span className="text-terminal-secondary">EMA9: {indicators?.ema_9 ?? "—"}</span>
              <span className="text-terminal-secondary">EMA20: {indicators?.ema_20 ?? "—"}</span>
              <span className="text-terminal-secondary">VWAP: {indicators?.vwap ?? "—"}</span>
            </div>
            {/* M39: scrollable timeframe chip rail; M35: radiogroup semantics */}
            <div
              role="radiogroup"
              aria-label="Select timeframe"
              className="flex max-w-full items-center gap-1 overflow-x-auto bg-terminal-surface p-1 rounded-md border border-terminal-border"
            >
              {TIMEFRAMES.map((tf) => (
                <button
                  key={tf}
                  type="button"
                  role="radio"
                  aria-checked={timeframe === tf}
                  onClick={() => setTimeframe(tf)}
                  className={`min-h-[40px] shrink-0 px-3 py-2 rounded text-xs font-mono font-medium transition-colors ${timeframe === tf
                      ? "bg-sky-700 text-white shadow-panel"
                      : "text-terminal-muted hover:text-terminal-text"
                    }`}
                >
                  {tf}
                </button>
              ))}
            </div>
          </div>

          {error && candles.length === 0 && authenticated ? (
            <PanelError message={`Market analytics unavailable: ${error}`} onRetry={() => void fetchMarketBundle(true)} />
          ) : (
            <>
              {chartStale && (
                <div className="flex flex-wrap items-center gap-2 text-xs text-amber-800">
                  <span>
                    Refresh failed ({error}) — chart shows last data from {formatIstTime(chartAt)}.
                  </span>
                  <Button variant="outline" onClick={() => void fetchMarketBundle(true)}>
                    Retry
                  </Button>
                </div>
              )}
              {showingPrevious && (
                <p className="text-xs text-sky-800" role="status">
                  Showing previous {chartLoadedFor} data while {symbol} {timeframe} loads — chart
                  height is preserved.
                </p>
              )}
              <div className={`relative min-h-[400px] ${switching || chartStale ? "opacity-60" : ""}`}>
                {candles.length === 0 && authenticated ? (
                  <SkeletonRows rows={6} />
                ) : (
                  <CandlestickChart
                    candles={candles}
                    ema9={indicators?.series?.ema9 || []}
                    ema20={indicators?.series?.ema20 || []}
                    vwap={indicators?.series?.vwap || []}
                    height={400}
                  />
                )}
                {switching && candles.length > 0 && (
                  <div className="absolute inset-0 flex items-start justify-end p-2" aria-hidden="true">
                    <span className="rounded bg-sky-700 px-2 py-1 text-[11px] font-semibold text-white">
                      Updating…
                    </span>
                  </div>
                )}
              </div>
            </>
          )}

          {indicators && (
            <div className="space-y-2 pt-2.5 border-t border-terminal-border text-xs font-mono tabular-nums">
              <div className="grid grid-cols-2 sm:grid-cols-6 gap-2">
                <div>
                  <span className="text-terminal-muted">RSI(14): </span>
                  <span className="text-terminal-text font-semibold">{indicators.rsi_14 ?? "—"}</span>
                </div>
                <div>
                  <span className="text-terminal-muted">MACD: </span>
                  <span className="text-terminal-text font-semibold">{indicators.macd ?? "—"}</span>
                </div>
                <div>
                  <span className="text-terminal-muted">ATR(14): </span>
                  <span className="text-terminal-text font-semibold">{indicators.atr_14 ?? "—"}</span>
                </div>
                <div>
                  <span className="text-terminal-muted">ADX(14): </span>
                  <span className="text-terminal-text font-semibold">{indicators.adx_14 ?? "—"}</span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <StatusPill tone="profit">Support</StatusPill>
                  <span className="font-semibold text-terminal-text">
                    {indicators.support_levels.slice(-2).join(", ") || "—"}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <StatusPill tone="loss">Resistance</StatusPill>
                  <span className="font-semibold text-terminal-text">
                    {indicators.resistance_levels.slice(-2).join(", ") || "—"}
                  </span>
                </div>
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 pt-2 border-t border-terminal-border/70 text-[11px]">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-terminal-muted">Supertrend:</span>
                  <StatusPill tone={biasTone(indicators.supertrend_direction)}>
                    {indicators.supertrend ?? "—"} ({indicators.supertrend_direction ?? "unknown"})
                  </StatusPill>
                </div>
                <div>
                  <span className="text-terminal-muted">VWAP ±1σ: </span>
                  <span className="text-terminal-text font-semibold">
                    {indicators.vwap_lower_1sd ?? "—"} – {indicators.vwap_upper_1sd ?? "—"}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-terminal-muted">ORB(15m):</span>
                  <StatusPill tone="info">{indicators.orb?.status ?? "unknown"}</StatusPill>
                  {indicators.orb?.orb_high && (
                    <span className="text-terminal-secondary">
                      ({indicators.orb.orb_low}–{indicators.orb.orb_high})
                    </span>
                  )}
                </div>
                <div>
                  <span className="text-terminal-muted">CPR (BC/PP/TC): </span>
                  <span className="text-terminal-secondary font-semibold">
                    {indicators.cpr?.pp
                      ? `${indicators.cpr.bc}/${indicators.cpr.pp}/${indicators.cpr.tc}`
                      : "—"}
                  </span>
                </div>
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 pt-2 border-t border-terminal-border/70 text-[11px]">
                <div>
                  <span className="text-terminal-muted">Volume Profile (VAL/POC/VAH): </span>
                  <span className="text-terminal-text font-semibold">
                    {indicators.volume_profile?.poc
                      ? `${indicators.volume_profile.val} / ${indicators.volume_profile.poc} / ${indicators.volume_profile.vah} (${indicators.volume_profile.price_position ?? ""})`
                      : "—"}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-terminal-muted">5-Lvl Order Flow:</span>
                  <StatusPill
                    tone={
                      orderFlow?.pressure?.includes("BUY")
                        ? "profit"
                        : orderFlow?.pressure?.includes("SELL")
                          ? "loss"
                          : "neutral"
                    }
                  >
                    {orderFlow?.pressure ?? "unknown"}
                  </StatusPill>
                  {orderFlow?.imbalance_ratio != null && (
                    <span className="text-terminal-secondary">
                      ({Math.round(orderFlow.imbalance_ratio * 100)}% imb · B:{orderFlow.bid_qty_total ?? 0}/A:
                      {orderFlow.ask_qty_total ?? 0})
                    </span>
                  )}
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-terminal-muted">MTF Confluence:</span>
                  {mtf ? (
                    <StatusPill tone={biasTone(mtf.bias)}>
                      {mtf.bias} ({mtf.alignment_score}/100)
                    </StatusPill>
                  ) : (
                    <StatusPill tone="warn">Unavailable</StatusPill>
                  )}
                </div>
              </div>
            </div>
          )}
        </section>

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <section aria-label="Multi-timeframe alignment" className="terminal-card p-4 space-y-2.5 text-xs font-mono">
            <SectionHeader
              title={`Multi-timeframe alignment (${symbol})`}
              actions={<StaleChip updatedAt={mtfAt} />}
            />
            {mtfError && !mtf ? (
              <PanelError message={`MTF confluence unavailable: ${mtfError}`} onRetry={() => void fetchMarketBundle(false)} />
            ) : mtf ? (
              <div className={mtfError ? "opacity-60 space-y-2.5" : "space-y-2.5"}>
                {mtfError && <p className="text-amber-800">Refresh failed ({mtfError}) — showing last MTF data.</p>}
                <div className="flex justify-end">
                  <StatusPill tone={biasTone(mtf.bias)}>
                    {mtf.bias} · {mtf.alignment_score}/100
                  </StatusPill>
                </div>
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                  {Object.entries(mtf.timeframes).map(([tfKey, info]) => (
                    <div
                      key={tfKey}
                      className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 space-y-1"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-1 font-bold text-terminal-text">
                        <span>{tfKey}</span>
                        <StatusPill tone={biasTone(info.bias)}>{info.bias}</StatusPill>
                      </div>
                      <div className="text-[11px] text-terminal-muted">
                        RSI {info.rsi_14 ?? "—"} · ST {info.supertrend ?? "—"}
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            ) : authenticated ? (
              <SkeletonRows rows={2} />
            ) : (
              <p className="text-terminal-muted">Sign in to load MTF alignment.</p>
            )}
          </section>

          <section aria-label="Sector rotation" className="terminal-card p-4 space-y-2.5 text-xs font-mono">
            <SectionHeader
              title={sectorData ? `NSE sector rotation vs ${sectorData.benchmark}` : "NSE sector rotation"}
              actions={<StaleChip updatedAt={sectorAt} />}
            />
            {sectorError && !sectorData ? (
              <PanelError message={`Sector rotation unavailable: ${sectorError}`} onRetry={() => void loadSectors()} />
            ) : sectorData && sectorData.sectors.length > 0 ? (
              <div className={sectorError ? "opacity-60 space-y-2.5" : "space-y-2.5"}>
                {sectorError && <p className="text-amber-800">Refresh failed ({sectorError}) — showing last sector data.</p>}
                <div className="grid grid-cols-2 sm:grid-cols-3 gap-2">
                  {sectorData.sectors.map((sec) => (
                    <div
                      key={sec.symbol}
                      className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 space-y-1"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-1 font-semibold text-terminal-text">
                        <span className="break-words">{sec.symbol.replace("NIFTY ", "")}</span>
                        <StatusPill
                          tone={
                            sec.quadrant === "LEADING"
                              ? "profit"
                              : sec.quadrant === "LAGGING"
                                ? "loss"
                                : "warn"
                          }
                        >
                          {sec.quadrant}
                        </StatusPill>
                      </div>
                      <div className="text-[11px] text-terminal-secondary tabular-nums">
                        Chg {sec.change_pct}% · RS {sec.relative_strength_vs_nifty}
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            ) : authenticated ? (
              sectorData ? (
                <EmptyState title="No sector data" description="The sector rotation feed returned no sectors." />
              ) : (
                <SkeletonRows rows={2} />
              )
            ) : (
              <p className="text-terminal-muted">Sign in to load sector rotation.</p>
            )}
          </section>
        </div>
      </div>
    </AppShell>
  );
}
