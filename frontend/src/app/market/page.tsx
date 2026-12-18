"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import {
  CandlestickChart,
  type CandlePoint,
  type OverlayLinePoint,
} from "@/components/charts/CandlestickChart";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { useTerminal } from "@/components/common/TerminalProvider";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { ApiError, apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatNumber } from "@/lib/format";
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
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const symbolRef = useRef(symbol);
  const timeframeRef = useRef(timeframe);
  symbolRef.current = symbol;
  timeframeRef.current = timeframe;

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

useEffect(() => {
  if (!getStoredAccessToken()) {
    setError("Sign in on /login to stream market quotes, candles, and indicators.");
    return;
  }
  apiRequest<IndexQuote[]>("/market/indices")
    .then((rows) => {
      setIndices(rows);
      setError(null);
    })
    .catch((e) => setError(e instanceof Error ? e.message : "Failed to load indices"));
  apiRequest<SectorRotationResponse>("/analytics/sectors")
    .then(setSectorData)
    .catch(() => { });
}, []);

useEffect(() => {
  if (!getStoredAccessToken()) return;
  let cancelled = false;
  let inFlight = false;
  const controller = new AbortController();
  setLoading(true);
  setCandles([]);
  setIndicators(null);
  setRegime(null);
  setMtf(null);
  setOrderFlow(null);
  setLiveLtp(null);
  setLastTickTsUtc(null);

  const fetchMarketBundle = (isBackground: boolean) => {
    if (isBackground && inFlight) return;
    inFlight = true;
    Promise.all([
      apiRequest<CandleResponse>(`/market/candles?symbol=${symbol}&timeframe=${timeframe}&limit=100`, {
        signal: controller.signal,
      }),
      apiRequest<IndicatorData>(
        `/analytics/indicators?symbol=${symbol}&timeframe=${timeframe}&limit=100`,
        { signal: controller.signal }
      ),
      apiRequest<RegimeData>(`/analytics/market-regime?symbol=${symbol}&timeframe=${timeframe}`, {
        signal: controller.signal,
      }),
      apiRequest<MtfConfluenceResponse>(`/analytics/mtf-confluence?symbol=${symbol}`, {
        signal: controller.signal,
      }).catch(() => null),
      apiRequest<{ ltp?: string; quote_ts_utc?: string; order_flow?: OrderFlowData }>(
        `/market/quotes?symbol=${symbol}`,
        { signal: controller.signal }
      ).catch(() => null),
    ])
      .then(([cRes, iRes, rRes, mtfRes, qRes]) => {
        if (cancelled) return;
        setCandles(cRes.candles);
        setIndicators(iRes);
        setRegime(rRes);
        setMtf(mtfRes);
        if (qRes?.order_flow) setOrderFlow(qRes.order_flow);
        if (qRes?.ltp) setLiveLtp(String(qRes.ltp));
        if (qRes?.quote_ts_utc) setLastTickTsUtc(String(qRes.quote_ts_utc));
        setError(null);
      })
      .catch((e) => {
        if (!cancelled && !isBackground && !(e instanceof ApiError && e.code === "ABORTED")) {
          setError(e instanceof Error ? e.message : "Failed to load market analytics");
        }
      })
      .finally(() => {
        inFlight = false;
        if (!cancelled && !isBackground) setLoading(false);
      });
  };

  fetchMarketBundle(false);
  const timer = window.setInterval(() => fetchMarketBundle(true), 20000);
  return () => {
    cancelled = true;
    controller.abort();
    window.clearInterval(timer);
  };
}, [symbol, timeframe]);

const latestClose = liveLtp ?? (candles.length > 0 ? candles[candles.length - 1].close_price : "--");
const feedProvenance: DataProvenance = indices[0]?.provenance ?? activeProvenance;
const tickClockIst = lastTickTsUtc
  ? new Intl.DateTimeFormat("en-IN", {
      timeZone: "Asia/Kolkata",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(new Date(lastTickTsUtc))
  : null;

return (
  <AppShell>
    <div className="space-y-4">
      <PageHeader
        title="Live Market & Charts"
        subtitle="Candlesticks, EMA 9/20/50, VWAP, RSI, MACD, ATR, Support/Resistance & Regime"
        badge={
          <>
            <ProvenanceBadge label={feedProvenance} />
            <span
              className={`text-[10px] font-mono font-semibold px-2 py-0.5 rounded border ${wsConnected
                  ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                  : "border-slate-200 bg-slate-100 text-slate-700"
                }`}
            >
              {wsConnected ? "WS LIVE" : "REST"}
            </span>
            {regime && (
              <span className="text-[10px] font-mono font-semibold px-2 py-0.5 rounded border border-sky-200 bg-sky-50 text-sky-800">
                REGIME: {regime.regime.replaceAll("_", " ")} ({regime.bias})
              </span>
            )}
          </>
        }
        actions={
          <div className="flex flex-wrap items-center gap-1.5">
            {SYMBOLS.map((s) => (
              <button
                key={s}
                type="button"
                onClick={() => setSymbol(s)}
                className={`px-2.5 py-1 rounded-md text-xs font-mono font-medium border transition-colors ${symbol === s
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

      {indices.length > 0 && (
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
          {indices.map((idx) => {
            const isPositive = Number(idx.change) >= 0;
            const isSelected = symbol === idx.underlying_name;
            return (
              <button
                key={idx.underlying_name}
                type="button"
                onClick={() => setSymbol(idx.underlying_name)}
                aria-pressed={isSelected}
                className={`text-left rounded-lg border p-3.5 transition-all shadow-panel ${isSelected
                    ? "border-sky-600 bg-sky-50/40 ring-1 ring-sky-600/20"
                    : "border-terminal-border bg-terminal-panel hover:border-sky-300"
                  }`}
              >
                <div className="flex items-center justify-between">
                  <span className="text-xs font-mono font-semibold text-terminal-text">
                    {idx.underlying_name}
                  </span>
                  <ProvenanceBadge label={idx.provenance} />
                </div>
                <div className="mt-1.5 flex items-baseline justify-between font-mono tabular-nums">
                  <span className="text-lg font-semibold text-terminal-text">
                    {formatNumber(idx.ltp, 2)}
                  </span>
                  <span
                    className={`text-xs font-semibold ${isPositive ? "text-emerald-700" : "text-rose-700"
                      }`}
                  >
                    {isPositive ? "+" : ""}
                    {formatNumber(idx.change, 2)} ({formatNumber(idx.change_pct, 2)}%)
                  </span>
                </div>
              </button>
            );
          })}
        </div>
      )}

      {error && <NoticeBanner message={error} tone="warning" />}

      <div className="terminal-card p-3.5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-3 text-xs font-mono">
            <span className="text-terminal-text font-bold">{symbol}</span>
            {loading && (
              <span className="px-2 py-0.5 rounded bg-sky-50 text-sky-700 border border-sky-200">
                Loading...
              </span>
            )}
            <span className="text-sky-800 font-semibold tabular-nums">
              LTP: {latestClose}
              {tickClockIst ? ` (${tickClockIst} IST)` : ""}
            </span>
            <span className="text-sky-700">EMA9: {indicators?.ema_9 ?? "-"}</span>
            <span className="text-amber-700">EMA20: {indicators?.ema_20 ?? "-"}</span>
            <span className="text-violet-700">VWAP: {indicators?.vwap ?? "-"}</span>
          </div>
          <div className="flex items-center gap-1 bg-terminal-surface p-0.5 rounded-md border border-terminal-border">
            {TIMEFRAMES.map((tf) => (
              <button
                key={tf}
                type="button"
                onClick={() => setTimeframe(tf)}
                className={`px-2 py-1 rounded text-[11px] font-mono font-medium transition-colors ${timeframe === tf
                    ? "bg-sky-700 text-white shadow-panel"
                    : "text-terminal-muted hover:text-terminal-text"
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
          <div className="space-y-2 pt-2.5 border-t border-terminal-border text-xs font-mono tabular-nums">
            <div className="grid grid-cols-2 sm:grid-cols-6 gap-2">
              <div>
                <span className="text-terminal-muted">RSI(14): </span>
                <span className="text-terminal-text font-semibold">{indicators.rsi_14 ?? "-"}</span>
              </div>
              <div>
                <span className="text-terminal-muted">MACD: </span>
                <span className="text-terminal-text font-semibold">{indicators.macd ?? "-"}</span>
              </div>
              <div>
                <span className="text-terminal-muted">ATR(14): </span>
                <span className="text-terminal-text font-semibold">{indicators.atr_14 ?? "-"}</span>
              </div>
              <div>
                <span className="text-terminal-muted">ADX(14): </span>
                <span className="text-terminal-text font-semibold">{indicators.adx_14 ?? "-"}</span>
              </div>
              <div>
                <span className="text-terminal-muted">S: </span>
                <span className="text-emerald-700 font-semibold">
                  {indicators.support_levels.slice(-2).join(", ") || "-"}
                </span>
              </div>
              <div>
                <span className="text-terminal-muted">R: </span>
                <span className="text-rose-700 font-semibold">
                  {indicators.resistance_levels.slice(-2).join(", ") || "-"}
                </span>
              </div>
            </div>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 pt-2 border-t border-terminal-border/70 text-[11px]">
              <div>
                <span className="text-terminal-muted">Supertrend: </span>
                <span
                  className={`font-semibold ${indicators.supertrend_direction === "BULLISH"
                      ? "text-emerald-700"
                      : indicators.supertrend_direction === "BEARISH"
                        ? "text-rose-700"
                        : "text-terminal-text"
                    }`}
                >
                  {indicators.supertrend ?? "-"} ({indicators.supertrend_direction ?? "-"})
                </span>
              </div>
              <div>
                <span className="text-terminal-muted">VWAP ±1σ: </span>
                <span className="text-violet-700 font-semibold">
                  {indicators.vwap_lower_1sd ?? "-"} – {indicators.vwap_upper_1sd ?? "-"}
                </span>
              </div>
              <div>
                <span className="text-terminal-muted">ORB(15m): </span>
                <span className="text-sky-800 font-semibold">
                  {indicators.orb?.status ?? "-"}
                  {indicators.orb?.orb_high ? ` (${indicators.orb.orb_low}–${indicators.orb.orb_high})` : ""}
                </span>
              </div>
              <div>
                <span className="text-terminal-muted">CPR (BC/PP/TC): </span>
                <span className="text-terminal-secondary font-semibold">
                  {indicators.cpr?.pp
                    ? `${indicators.cpr.bc}/${indicators.cpr.pp}/${indicators.cpr.tc}`
                    : "-"}
                </span>
              </div>
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 pt-2 border-t border-terminal-border/70 text-[11px]">
              <div>
                <span className="text-terminal-muted">Volume Profile (VAL/POC/VAH): </span>
                <span className="text-sky-800 font-semibold">
                  {indicators.volume_profile?.poc
                    ? `${indicators.volume_profile.val} / ${indicators.volume_profile.poc} / ${indicators.volume_profile.vah} (${indicators.volume_profile.price_position ?? ""})`
                    : "-"}
                </span>
              </div>
              <div>
                <span className="text-terminal-muted">5-Lvl Order Flow: </span>
                <span
                  className={`font-semibold ${orderFlow?.pressure?.includes("BUY")
                      ? "text-emerald-700"
                      : orderFlow?.pressure?.includes("SELL")
                        ? "text-rose-700"
                        : "text-terminal-text"
                    }`}
                >
                  {orderFlow?.pressure ?? "-"}
                  {orderFlow?.imbalance_ratio != null
                    ? ` (${Math.round(orderFlow.imbalance_ratio * 100)}% imb · B:${orderFlow.bid_qty_total ?? 0}/A:${orderFlow.ask_qty_total ?? 0})`
                    : ""}
                </span>
              </div>
              <div>
                <span className="text-terminal-muted">MTF Confluence: </span>
                <span
                  className={`font-semibold ${mtf?.bias === "BULLISH"
                      ? "text-emerald-700"
                      : mtf?.bias === "BEARISH"
                        ? "text-rose-700"
                        : "text-terminal-text"
                    }`}
                >
                  {mtf ? `${mtf.bias} (${mtf.alignment_score}/100)` : "-"}
                </span>
              </div>
            </div>
          </div>
        )}
      </div>

      {(mtf || sectorData) && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          {mtf && (
            <div className="terminal-card p-4 space-y-2.5 text-xs font-mono">
              <div className="flex items-center justify-between">
                <span className="text-[11px] font-semibold uppercase tracking-wider text-terminal-muted">
                  Multi-Timeframe Alignment ({symbol})
                </span>
                <span className="px-2 py-0.5 rounded border border-sky-200 bg-sky-50 text-sky-800 font-semibold">
                  {mtf.bias} · {mtf.alignment_score}
                </span>
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                {Object.entries(mtf.timeframes).map(([tfKey, info]) => (
                  <div
                    key={tfKey}
                    className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 space-y-1"
                  >
                    <div className="flex items-center justify-between font-bold text-terminal-text">
                      <span>{tfKey}</span>
                      <span
                        className={
                          info.bias === "BULLISH"
                            ? "text-emerald-700"
                            : info.bias === "BEARISH"
                              ? "text-rose-700"
                              : "text-terminal-muted"
                        }
                      >
                        {info.bias}
                      </span>
                    </div>
                    <div className="text-[10px] text-terminal-muted">
                      RSI {info.rsi_14 ?? "-"} · ST {info.supertrend ?? "-"}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {sectorData && sectorData.sectors.length > 0 && (
            <div className="terminal-card p-4 space-y-2.5 text-xs font-mono">
              <div className="flex items-center justify-between">
                <span className="text-[11px] font-semibold uppercase tracking-wider text-terminal-muted">
                  NSE Sector Rotation vs {sectorData.benchmark}
                </span>
                <span className="text-[10px] text-terminal-muted">
                  Relative Strength &amp; Quadrant
                </span>
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-3 gap-2">
                {sectorData.sectors.map((sec) => (
                  <div
                    key={sec.symbol}
                    className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 space-y-1"
                  >
                    <div className="flex items-center justify-between font-semibold text-terminal-text">
                      <span className="truncate">{sec.symbol.replace("NIFTY ", "")}</span>
                      <span
                        className={`text-[10px] px-1.5 py-0.2 rounded border ${sec.quadrant === "LEADING"
                            ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                            : sec.quadrant === "LAGGING"
                              ? "border-rose-200 bg-rose-50 text-rose-800"
                              : "border-amber-200 bg-amber-50 text-amber-800"
                          }`}
                      >
                        {sec.quadrant}
                      </span>
                    </div>
                    <div className="text-[11px] text-terminal-secondary tabular-nums">
                      Chg {sec.change_pct}% · RS {sec.relative_strength_vs_nifty}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  </AppShell>
);
}
