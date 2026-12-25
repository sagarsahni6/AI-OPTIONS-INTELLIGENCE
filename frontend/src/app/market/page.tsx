"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { LogIn, Maximize, Minimize, Trash2 } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import dynamic from "next/dynamic";
import type { CandlePoint, OverlayLinePoint } from "@/components/charts/CandlestickChart";
import type { DrawingTool } from "@/components/charts/AdvancedChart";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { EmptyState, PageHeader } from "@/components/common/TerminalUI";
import { Button, PanelError, SectionHeader, SkeletonRows, StaleChip, StatusPill } from "@/components/common/ui";
import { useTerminal } from "@/components/common/TerminalProvider";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { ApiError, apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatIstTime, formatNumber } from "@/lib/format";
import { useNow, usePolling } from "@/lib/polling";
import {
  DEFAULT_PREFS,
  indicatorSetParam,
  mergePrefs,
  nextCandleEligible,
  num,
  type ChartDrawing,
  type ChartPrefs,
  type ChartType,
  type DrawingKind,
  type DrawingPoint,
} from "@/lib/chart-advance";
import {
  normalizeBreadth,
  normalizeEvents,
  normalizeFiiDii,
  normalizeLadder,
  normalizeMovers,
  normalizeNextCandle,
  normalizeOverlays,
  normalizePredictionHistory,
  normalizeVix,
  type BreadthData,
  type ChartOverlays,
  type FiiDiiData,
  type Mover,
  type NextCandleResponse,
  type ScoredPrediction,
  type StrikeLadder,
  type UpcomingEvent,
  type VixData,
} from "@/components/market/types";
import {
  BreadthPanel,
  EventsPanel,
  FiiDiiPanel,
  MoversPanel,
  StrikeLadderPanel,
  VixPanel,
  WatchlistStrip,
  type WatchlistEntry,
} from "@/components/market/MarketPanels";
import { NextCandlePanel } from "@/components/market/NextCandlePanel";
import type { DataProvenance } from "@/types/trading";
import type {
  MtfConfluenceResponse,
  OrderFlowData,
  SectorRotationResponse,
  VolumeProfileData,
} from "@/types/v2";

// lightweight-charts requires window/DOM; chart ships in its own chunk.
const AdvancedChart = dynamic(
  () => import("@/components/charts/AdvancedChart").then((m) => m.AdvancedChart),
  {
    ssr: false,
    loading: () => (
      <div className="min-h-[400px]" aria-busy="true">
        <SkeletonRows rows={6} />
      </div>
    ),
  }
);
const CandlestickChart = dynamic(
  () => import("@/components/charts/CandlestickChart").then((m) => m.CandlestickChart),
  { ssr: false, loading: () => <SkeletonRows rows={4} /> }
);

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
  has_more?: boolean;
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
  series: { ema9: OverlayLinePoint[]; ema20: OverlayLinePoint[]; vwap: OverlayLinePoint[] };
}
interface RegimeData {
  regime: string;
  bias: string;
  trend_strength: string;
  volatility_regime: string;
}

const SYMBOLS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "RELIANCE", "TCS"];
const TIMEFRAMES = ["1m", "3m", "5m", "15m", "30m", "60m", "1D"];
const CHART_TYPES: Array<{ value: ChartType; label: string }> = [
  { value: "candles", label: "Candles" },
  { value: "heikin-ashi", label: "Heikin-Ashi" },
  { value: "line", label: "Line" },
  { value: "area", label: "Area" },
];
const TF_STEP_MS: Record<string, number> = {
  "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "60m": 3_600_000,
};
const PREFS_LS_KEY = "aioi_chart_prefs";
const INDEX_SYMBOLS = ["NIFTY", "BANKNIFTY", "FINNIFTY"];

function biasTone(bias: string | undefined): "profit" | "loss" | "neutral" {
  if (bias === "BULLISH") return "profit";
  if (bias === "BEARISH") return "loss";
  return "neutral";
}
function errMsg(e: unknown, fallback: string): string {
  return e instanceof Error ? e.message : fallback;
}

export default function MarketPage() {
  const { activeProvenance } = useTerminal();
  const [symbol, setSymbol] = useState("NIFTY");
  const [timeframe, setTimeframe] = useState("5m");
  const [indices, setIndices] = useState<IndexQuote[]>([]);
  const [candles, setCandles] = useState<CandlePoint[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [indicators, setIndicators] = useState<IndicatorData | null>(null);
  const [indicatorSeries, setIndicatorSeries] = useState<Record<string, unknown> | null>(null);
  const [indicatorSeriesError, setIndicatorSeriesError] = useState<string | null>(null);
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

  // Advanced chart state
  const [prefs, setPrefs] = useState<ChartPrefs>(DEFAULT_PREFS);
  const [prefsSource, setPrefsSource] = useState<"server" | "local" | "default">("default");
  const prefsLoadedRef = useRef(false);
  const [overlays, setOverlays] = useState<ChartOverlays | null>(null);
  const [overlaysError, setOverlaysError] = useState<string | null>(null);
  const [drawings, setDrawings] = useState<ChartDrawing[]>([]);
  const [drawingsError, setDrawingsError] = useState<string | null>(null);
  const [drawingTool, setDrawingTool] = useState<DrawingTool>(null);
  const [selectedDrawingId, setSelectedDrawingId] = useState<string | null>(null);
  const [watchlist, setWatchlist] = useState<WatchlistEntry[]>([]);
  const [searchQuery, setSearchQuery] = useState("");
  const [searchResults, setSearchResults] = useState<string[]>([]);
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [breadth, setBreadth] = useState<BreadthData | null>(null);
  const [breadthError, setBreadthError] = useState<string | null>(null);
  const [movers, setMovers] = useState<Mover[]>([]);
  const [moversAsOf, setMoversAsOf] = useState<string | null>(null);
  const [moversError, setMoversError] = useState<string | null>(null);
  const [vix, setVix] = useState<VixData | null>(null);
  const [vixError, setVixError] = useState<string | null>(null);
  const [fiiDii, setFiiDii] = useState<FiiDiiData | null>(null);
  const [fiiDiiError, setFiiDiiError] = useState<string | null>(null);
  const [events, setEvents] = useState<UpcomingEvent[]>([]);
  const [eventsError, setEventsError] = useState<string | null>(null);
  const [panelsLoading, setPanelsLoading] = useState(true);
  const [ladder, setLadder] = useState<StrikeLadder | null>(null);
  const [ladderError, setLadderError] = useState<string | null>(null);
  const [highlightStrike, setHighlightStrike] = useState<number | null>(null);
  const [strikeView, setStrikeView] = useState<{ strike: number; optionType: "CE" | "PE" } | null>(null);
  const [strikeCandles, setStrikeCandles] = useState<CandlePoint[]>([]);
  const [strikeProvenance, setStrikeProvenance] = useState<string | null>(null);
  const [strikeError, setStrikeError] = useState<string | null>(null);
  const [nextCandle, setNextCandle] = useState<NextCandleResponse | null>(null);
  const [nextCandleError, setNextCandleError] = useState<string | null>(null);
  const [nextCandleLoading, setNextCandleLoading] = useState(false);
  const [pastPredictions, setPastPredictions] = useState<ScoredPrediction[]>([]);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [fullscreenHeight, setFullscreenHeight] = useState<number | null>(null);
  const [isSmallScreen, setIsSmallScreen] = useState(false);
  const [mobilePanesExpanded, setMobilePanesExpanded] = useState(false);
  const chartSectionRef = useRef<HTMLElement | null>(null);
  const nowMs = useNow(30_000);

  const symbolRef = useRef(symbol);
  const timeframeRef = useRef(timeframe);
  const candlesRef = useRef(candles);
  const hasMoreRef = useRef(hasMore);
  const loadingOlderRef = useRef(false);
  symbolRef.current = symbol;
  timeframeRef.current = timeframe;
  candlesRef.current = candles;
  hasMoreRef.current = hasMore;
  const requestSeqRef = useRef(0);

  const underlying = INDEX_SYMBOLS.includes(symbol) ? symbol : "NIFTY";
  const effectivePrefs = useMemo<ChartPrefs>(() => {
    if (!isSmallScreen || mobilePanesExpanded) return prefs;
    // Mobile: panes collapse to price+volume unless expanded.
    return { ...prefs, panes: { volume: prefs.panes.volume, rsi: false, macd: false, pcr: false } };
  }, [prefs, isSmallScreen, mobilePanesExpanded]);
  const indicatorSet = useMemo(() => indicatorSetParam(effectivePrefs), [effectivePrefs]);

  useEffect(() => {
    const mq = window.matchMedia("(max-width: 639px)");
    const update = () => setIsSmallScreen(mq.matches);
    update();
    mq.addEventListener("change", update);
    return () => mq.removeEventListener("change", update);
  }, []);

  useEffect(() => {
    const onFs = () => {
      const fs = Boolean(document.fullscreenElement);
      setIsFullscreen(fs);
      setFullscreenHeight(fs ? Math.max(360, window.innerHeight - 260) : null);
    };
    document.addEventListener("fullscreenchange", onFs);
    return () => document.removeEventListener("fullscreenchange", onFs);
  }, []);

  /* ---------- prefs: server first, localStorage fallback (labelled) ---------- */
  useEffect(() => {
    if (!getStoredAccessToken()) {
      try {
        const local = window.localStorage.getItem(PREFS_LS_KEY);
        if (local) {
          setPrefs(mergePrefs(JSON.parse(local)));
          setPrefsSource("local");
        }
      } catch { /* keep defaults */ }
      prefsLoadedRef.current = true;
      return;
    }
    void (async () => {
      try {
        const body = await apiRequest<Record<string, unknown>>("/market/chart-prefs");
        setPrefs(mergePrefs((body as { prefs?: unknown })?.prefs ?? body));
        setPrefsSource("server");
      } catch {
        try {
          const local = window.localStorage.getItem(PREFS_LS_KEY);
          if (local) {
            setPrefs(mergePrefs(JSON.parse(local)));
            setPrefsSource("local");
          }
        } catch { /* defaults */ }
      } finally {
        prefsLoadedRef.current = true;
      }
    })();
  }, []);

  const prefsSaveTimerRef = useRef<number | null>(null);
  const updatePrefs = useCallback((next: ChartPrefs) => {
    setPrefs(next);
    if (!prefsLoadedRef.current) return;
    try {
      window.localStorage.setItem(PREFS_LS_KEY, JSON.stringify(next));
    } catch { /* ignore */ }
    if (!getStoredAccessToken()) {
      setPrefsSource("local");
      return;
    }
    // Debounce server save (height slider / MA period typing fire rapidly).
    if (prefsSaveTimerRef.current) window.clearTimeout(prefsSaveTimerRef.current);
    prefsSaveTimerRef.current = window.setTimeout(() => {
      void apiRequest("/market/chart-prefs", { method: "PUT", body: JSON.stringify({ prefs: next }) })
        .then(() => setPrefsSource("server"))
        .catch(() => setPrefsSource("local"));
    }, 600);
  }, []);

  /* ---------- WS live patching (preserved) ---------- */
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
        if (p.order_flow && typeof p.order_flow === "object") setOrderFlow(p.order_flow as OrderFlowData);
        const tickVolume = num(p.volume);
        setCandles((prev) => {
          if (prev.length === 0) return prev;
          const last = prev[prev.length - 1];
          const stepMs = TF_STEP_MS[timeframeRef.current];
          const tickMs = p.quote_ts_utc ? Date.parse(String(p.quote_ts_utc)) : Date.now();
          const lastMs = Date.parse(last.candle_ts_utc);
          if (stepMs && Number.isFinite(tickMs) && Number.isFinite(lastMs) && tickMs >= lastMs + stepMs) {
            const bucketOffset = Math.floor((tickMs - lastMs) / stepMs) * stepMs;
            return [
              ...prev,
              {
                candle_ts_utc: new Date(lastMs + bucketOffset).toISOString(),
                open_price: livePx, high_price: livePx, low_price: livePx, close_price: livePx,
                volume: tickVolume ?? 0,
              },
            ];
          }
          return [
            ...prev.slice(0, -1),
            {
              ...last,
              close_price: livePx,
              high_price: Math.max(Number(last.high_price), livePx),
              low_price: Math.min(Number(last.low_price), livePx),
              volume: tickVolume !== null ? Math.max(Number(last.volume) || 0, tickVolume) : last.volume,
            },
          ];
        });
      }
    }
  }, []);
  const { connected: wsConnected } = useLiveStream(["market:quotes"], { onMessage: handleStreamMessage });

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
      setIndicesError(errMsg(e, "Failed to load indices"));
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
      setSectorError(errMsg(e, "Failed to load sector rotation"));
    }
  }, []);

  const fetchMarketBundle = useCallback(async (isSwitch: boolean) => {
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
        apiRequest<CandleResponse>(`/market/candles?symbol=${forSymbol}&timeframe=${forTf}&limit=500`),
        apiRequest<IndicatorData>(`/analytics/indicators?symbol=${forSymbol}&timeframe=${forTf}&limit=500`),
        apiRequest<RegimeData>(`/analytics/market-regime?symbol=${forSymbol}&timeframe=${forTf}`),
      ]);
      if (!isCurrent()) return;
      setCandles(cRes.candles);
      setHasMore(Boolean(cRes.has_more));
      setIndicators(iRes);
      setRegime(rRes);
      setChartAt(Date.now());
      setRegimeAt(Date.now());
      setChartLoadedFor(`${forSymbol} ${forTf}`);
      setError(null);
    } catch (e) {
      if (!isCurrent()) return;
      if (!(e instanceof ApiError && e.code === "ABORTED")) setError(errMsg(e, "Failed to load market analytics"));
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
      if (isCurrent()) setMtfError(errMsg(e, "MTF confluence unavailable"));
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
      if (isCurrent())
        setMtfError((prev) => prev ?? (e instanceof Error ? `Quote snapshot unavailable: ${e.message}` : "Quote snapshot unavailable"));
    }
  }, []);

  /* scroll-back lazy load */
  const loadOlder = useCallback(async () => {
    if (loadingOlderRef.current || !hasMoreRef.current || !getStoredAccessToken()) return;
    const current = candlesRef.current;
    if (current.length === 0) return;
    const before = current[0].candle_ts_utc;
    loadingOlderRef.current = true;
    setLoadingOlder(true);
    try {
      const res = await apiRequest<CandleResponse>(
        `/market/candles?symbol=${symbolRef.current}&timeframe=${timeframeRef.current}&limit=500&before=${encodeURIComponent(before)}`
      );
      setHasMore(Boolean(res.has_more) && res.candles.length > 0);
      if (res.candles.length > 0) {
        setCandles((prev) => {
          const seen = new Set(prev.map((c) => c.candle_ts_utc));
          const older = res.candles.filter((c) => !seen.has(c.candle_ts_utc));
          return [...older, ...prev];
        });
      }
    } catch {
      setHasMore(false); // stop hammering; chart keeps what it has
    } finally {
      loadingOlderRef.current = false;
      setLoadingOlder(false);
    }
  }, []);

  /* indicator series (new contract endpoint) */
  const loadIndicatorSeries = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    try {
      const res = await apiRequest<{ as_of?: string; series?: Record<string, unknown> }>(
        `/market/indicators?symbol=${symbolRef.current}&timeframe=${timeframeRef.current}&limit=500&set=${encodeURIComponent(indicatorSet)}`
      );
      setIndicatorSeries(res?.series ?? null);
      setIndicatorSeriesError(res?.series ? null : "Indicator series endpoint returned no series — showing legacy EMA/VWAP only.");
    } catch (e) {
      setIndicatorSeries(null);
      setIndicatorSeriesError(`Indicator series unavailable (${errMsg(e, "request failed")}) — showing legacy EMA/VWAP only.`);
    }
  }, [indicatorSet]);

  const loadOverlays = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    try {
      const res = await apiRequest<unknown>(`/market/chart-overlays?symbol=${symbolRef.current}`);
      setOverlays(normalizeOverlays(res));
      setOverlaysError(null);
    } catch (e) {
      setOverlaysError(errMsg(e, "Overlays unavailable"));
    }
  }, []);

  const loadDrawings = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    try {
      const res = await apiRequest<unknown>(
        `/market/drawings?symbol=${symbolRef.current}&timeframe=${timeframeRef.current}`
      );
      const list = Array.isArray(res)
        ? res
        : res && typeof res === "object" && Array.isArray((res as { drawings?: unknown }).drawings)
          ? ((res as { drawings: unknown[] }).drawings)
          : [];
      setDrawings(
        list.flatMap((d) => {
          if (!d || typeof d !== "object") return [];
          const dr = d as Record<string, unknown>;
          const kind = dr.kind as DrawingKind;
          if (!["trendline", "hline", "fibonacci", "rectangle"].includes(kind)) return [];
          const points = Array.isArray(dr.points)
            ? dr.points.flatMap((p) => {
                if (!p || typeof p !== "object") return [];
                const pr = p as Record<string, unknown>;
                const price = num(pr.price);
                return typeof pr.time === "string" && price !== null ? [{ time: pr.time, price }] : [];
              })
            : [];
          return points.length ? [{ id: dr.id !== undefined ? String(dr.id) : undefined, kind, points }] : [];
        })
      );
      setDrawingsError(null);
    } catch (e) {
      setDrawingsError(`Drawings unavailable: ${errMsg(e, "request failed")}`);
    }
  }, []);

  const loadWatchlist = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    try {
      const rows = await apiRequest<Array<Record<string, unknown>>>("/market/watchlist");
      const bySymbol = new Map<string, WatchlistEntry>();
      for (const r of Array.isArray(rows) ? rows : []) {
        const sym = String(r.underlying_name ?? r.trading_symbol ?? "");
        if (!sym || bySymbol.has(sym)) continue;
        bySymbol.set(sym, {
          symbol: sym,
          ltp: num(r.ltp),
          change_pct: num(r.change_pct),
          sparkline: Array.isArray(r.sparkline)
            ? r.sparkline.map((v) => num(v)).filter((v): v is number => v !== null)
            : [],
        });
      }
      setWatchlist([...bySymbol.values()].slice(0, 24));
    } catch {
      setWatchlist([]);
    }
  }, []);

  const loadPanels = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setPanelsLoading(false);
      return;
    }
    const jobs: Array<Promise<void>> = [
      apiRequest<unknown>("/market/breadth")
        .then((r) => { setBreadth(normalizeBreadth(r)); setBreadthError(null); })
        .catch((e) => setBreadthError(errMsg(e, "Breadth unavailable"))),
      apiRequest<unknown>("/market/movers")
        .then((r) => {
          const n = normalizeMovers(r);
          setMovers(n?.movers ?? []);
          setMoversAsOf(n?.as_of ?? null);
          setMoversError(null);
        })
        .catch((e) => setMoversError(errMsg(e, "Movers unavailable"))),
      apiRequest<unknown>("/market/vix")
        .then((r) => { setVix(normalizeVix(r)); setVixError(null); })
        .catch((e) => setVixError(errMsg(e, "VIX unavailable"))),
      apiRequest<unknown>("/market/fii-dii")
        .then((r) => { setFiiDii(normalizeFiiDii(r)); setFiiDiiError(null); })
        .catch((e) => setFiiDiiError(errMsg(e, "FII/DII unavailable"))),
      apiRequest<unknown>("/market/events/upcoming")
        .then((r) => { setEvents(normalizeEvents(r)); setEventsError(null); })
        .catch((e) => setEventsError(errMsg(e, "Events unavailable"))),
    ];
    await Promise.allSettled(jobs);
    setPanelsLoading(false);
  }, []);

  const loadLadder = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    try {
      const res = await apiRequest<unknown>(`/market/strike-ladder?underlying=${underlying}`);
      setLadder(normalizeLadder(res));
      setLadderError(null);
    } catch (e) {
      setLadderError(errMsg(e, "Strike ladder unavailable"));
    }
  }, [underlying]);

  const loadNextCandle = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    if (!nextCandleEligible(symbolRef.current, timeframeRef.current).eligible) return;
    setNextCandleLoading(true);
    try {
      const res = await apiRequest<unknown>(
        `/market/next-candle?symbol=${symbolRef.current}&timeframe=${timeframeRef.current}`
      );
      setNextCandle(normalizeNextCandle(res));
      setNextCandleError(null);
    } catch (e) {
      setNextCandleError(errMsg(e, "Prediction unavailable"));
    } finally {
      setNextCandleLoading(false);
    }
  }, []);

  const loadPredictionHistory = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    if (!prefs.showPastPredictions) {
      setPastPredictions([]);
      return;
    }
    try {
      const res = await apiRequest<unknown>(
        `/market/next-candle/history?symbol=${symbolRef.current}&timeframe=${timeframeRef.current}`
      );
      setPastPredictions(normalizePredictionHistory(res));
    } catch {
      setPastPredictions([]);
    }
  }, [prefs.showPastPredictions]);

  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
    void loadIndices();
    void loadSectors();
    void loadWatchlist();
    void loadPanels();
  }, [loadIndices, loadSectors, loadWatchlist, loadPanels]);

  useEffect(() => {
    void fetchMarketBundle(true);
    void loadIndicatorSeries();
    void loadOverlays();
    void loadDrawings();
    void loadNextCandle();
    setStrikeView(null);
    setSelectedDrawingId(null);
  }, [symbol, timeframe, fetchMarketBundle, loadIndicatorSeries, loadOverlays, loadDrawings, loadNextCandle]);

  useEffect(() => { void loadLadder(); }, [loadLadder]);
  useEffect(() => { void loadPredictionHistory(); }, [loadPredictionHistory, symbol, timeframe]);

  usePolling(() => fetchMarketBundle(false), wsConnected ? 60000 : 20000, {
    enabled: authenticated === true, runImmediately: false,
  });
  usePolling(loadIndices, wsConnected ? 60000 : 20000, { enabled: authenticated === true, runImmediately: false });
  usePolling(loadSectors, 60000, { enabled: authenticated === true, runImmediately: false });
  usePolling(loadPanels, 60000, { enabled: authenticated === true, runImmediately: false });
  usePolling(loadOverlays, 60000, { enabled: authenticated === true, runImmediately: false });
  usePolling(loadLadder, 60000, { enabled: authenticated === true, runImmediately: false });
  usePolling(loadNextCandle, 30000, { enabled: authenticated === true, runImmediately: false });

  /* symbol search (debounced). /market/instruments has no free-text q —
     fetch the instrument list once per session and filter client-side,
     merged with watchlist symbols. */
  const instrumentsCacheRef = useRef<string[] | null>(null);
  useEffect(() => {
    const q = searchQuery.trim().toUpperCase();
    if (!q || !getStoredAccessToken()) {
      setSearchResults([]);
      setSearchError(null);
      return;
    }
    setSearching(true);
    const timer = window.setTimeout(() => {
      const apply = (all: string[]) => {
        const merged = [...new Set([...watchlist.map((w) => w.symbol), ...all])];
        setSearchResults(merged.filter((sym) => sym.toUpperCase().includes(q)).slice(0, 10));
        setSearchError(null);
        setSearching(false);
      };
      if (instrumentsCacheRef.current) {
        apply(instrumentsCacheRef.current);
        return;
      }
      void apiRequest<unknown>("/market/instruments?limit=500")
        .then((res) => {
          const list = Array.isArray(res) ? res : [];
          const symbols = list.flatMap((item) => {
            if (item && typeof item === "object") {
              const r = item as Record<string, unknown>;
              const sym = r.underlying_name ?? r.trading_symbol;
              return typeof sym === "string" && sym ? [sym] : [];
            }
            return [];
          });
          instrumentsCacheRef.current = [...new Set(symbols)];
          apply(instrumentsCacheRef.current);
        })
        .catch((e) => {
          // Watchlist symbols are still searchable locally.
          const local = watchlist.map((w) => w.symbol).filter((sym) => sym.toUpperCase().includes(q));
          setSearchResults(local.slice(0, 10));
          setSearchError(local.length ? null : errMsg(e, "search failed"));
          setSearching(false);
        });
    }, 300);
    return () => window.clearTimeout(timer);
  }, [searchQuery, watchlist]);

  /* strike premium chart */
  useEffect(() => {
    if (!strikeView || !getStoredAccessToken()) return;
    const expiry = ladder?.expiry;
    if (!expiry) {
      setStrikeCandles([]);
      setStrikeError("Strike premium chart unavailable: expiry not reported by the strike ladder.");
      return;
    }
    const strikeTf = ["1m", "3m", "5m", "15m", "30m", "60m"].includes(timeframe) ? timeframe : "5m";
    const params = new URLSearchParams({
      underlying,
      expiry,
      strike: String(strikeView.strike),
      option_type: strikeView.optionType,
      timeframe: strikeTf,
    });
    void apiRequest<{ candles?: CandlePoint[]; provenance?: string }>(`/market/strike-candles?${params.toString()}`)
      .then((res) => {
        setStrikeCandles(res.candles ?? []);
        setStrikeProvenance(typeof res.provenance === "string" ? res.provenance : null);
        setStrikeError(res.candles?.length ? null : "No premium candles returned for this strike.");
      })
      .catch((e) => {
        setStrikeCandles([]);
        setStrikeError(`Strike premium chart unavailable: ${errMsg(e, "request failed")}`);
      });
  }, [strikeView, underlying, timeframe, ladder?.expiry]);

  /* drawing CRUD */
  const handleDrawingCreate = useCallback(
    (kind: DrawingKind, points: DrawingPoint[]) => {
      const tempId = `local-${Date.now()}`;
      setDrawings((prev) => [...prev, { id: tempId, kind, points }]);
      void apiRequest<Record<string, unknown>>("/market/drawings", {
        method: "POST",
        body: JSON.stringify({ symbol: symbolRef.current, timeframe: timeframeRef.current, kind, points }),
      })
        .then((res) => {
          const id = res?.id !== undefined ? String(res.id) : tempId;
          setDrawings((prev) => prev.map((d) => (d.id === tempId ? { ...d, id } : d)));
          setDrawingsError(null);
        })
        .catch((e) =>
          setDrawingsError(`Drawing kept locally only — save failed: ${errMsg(e, "request failed")}`)
        );
    },
    []
  );
  const handleDrawingUpdate = useCallback((drawing: ChartDrawing) => {
    setDrawings((prev) => prev.map((d) => (d.id === drawing.id ? drawing : d)));
    if (!drawing.id || drawing.id.startsWith("local-")) return;
    void apiRequest(`/market/drawings/${encodeURIComponent(drawing.id)}`, {
      method: "PUT",
      body: JSON.stringify({ symbol: symbolRef.current, timeframe: timeframeRef.current, kind: drawing.kind, points: drawing.points }),
    }).catch((e) => setDrawingsError(`Drawing edit not saved: ${errMsg(e, "request failed")}`));
  }, []);
  const handleDrawingDelete = useCallback((id: string | null) => {
    if (!id) return;
    setDrawings((prev) => prev.filter((d) => d.id !== id));
    setSelectedDrawingId(null);
    if (id.startsWith("local-")) return;
    void apiRequest(`/market/drawings/${encodeURIComponent(id)}`, { method: "DELETE" }).catch((e) =>
      setDrawingsError(`Drawing delete not saved: ${errMsg(e, "request failed")}`)
    );
  }, []);

  const toggleFullscreen = useCallback(() => {
    if (document.fullscreenElement) void document.exitFullscreen().catch(() => {});
    else void chartSectionRef.current?.requestFullscreen().catch(() => {});
  }, []);

  const watchlistEntries = useMemo<WatchlistEntry[]>(() => {
    const moverSpark = new Map(movers.map((m) => [m.symbol, m.sparkline]));
    const base: WatchlistEntry[] =
      watchlist.length > 0
        ? watchlist
        : indices.map((i) => ({
            symbol: i.underlying_name,
            ltp: num(i.ltp),
            change_pct: num(i.change_pct),
            sparkline: [],
          }));
    return base.map((en) => ({
      ...en,
      change_pct: en.change_pct ?? num(indices.find((i) => i.underlying_name === en.symbol)?.change_pct),
      sparkline: en.sparkline.length ? en.sparkline : moverSpark.get(en.symbol) ?? [],
    }));
  }, [watchlist, indices, movers]);

  const latestClose = liveLtp ?? (candles.length > 0 ? candles[candles.length - 1].close_price : null);
  const feedProvenance: DataProvenance = indices[0]?.provenance ?? activeProvenance;
  const tickMs = lastTickTsUtc ? Date.parse(lastTickTsUtc) : null;
  const chartStale = error !== null && candles.length > 0;
  const showingPrevious = switching && chartLoadedFor !== null && chartLoadedFor !== `${symbol} ${timeframe}`;
  const signedOut = authenticated === false;
  const chartHeight = fullscreenHeight ?? prefs.height;

  const paneToggle = (key: keyof ChartPrefs["panes"], label: string) => (
    <Button
      variant="toggle"
      pressed={prefs.panes[key]}
      disabled={signedOut}
      onClick={() => updatePrefs({ ...prefs, panes: { ...prefs.panes, [key]: !prefs.panes[key] } })}
    >
      {label} {prefs.panes[key] ? "ON" : "OFF"}
    </Button>
  );

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Live Market & Charts"
          subtitle="Advanced chart: panes, indicators, OI overlays, drawings, strike ladder & next-candle probability"
          badge={
            <>
              <ProvenanceBadge label={feedProvenance} />
              <StatusPill tone={wsConnected ? "profit" : "neutral"}>{wsConnected ? "WS LIVE" : "REST"}</StatusPill>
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
            <div role="radiogroup" aria-label="Select symbol" className="flex flex-wrap items-center gap-1.5">
              {SYMBOLS.map((s) => (
                <Button variant="tab" className="font-mono font-medium" key={s} role="radio" aria-checked={symbol === s} onClick={() => setSymbol(s)}>
                  {s}
                </Button>
              ))}
            </div>
          }
        />

        {signedOut && (
          <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-terminal-secondary max-w-xl">
              Sign in to stream market quotes, candles, indicators, overlays and predictions. No placeholder
              market data is shown while signed out — panels below say UNAVAILABLE until you sign in.
            </p>
            <Link
              href="/login?next=/market"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md bg-info-solid hover:bg-info-solid-hover px-4 py-2 text-xs font-semibold text-white transition-colors"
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
                <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
                  <span>Refresh failed ({indicesError}) — showing last indices from {formatIstTime(indicesAt)}.</span>
                  <Button variant="outline" onClick={() => void loadIndices()}>Retry</Button>
                </div>
              )}
              <div className={`grid grid-cols-1 sm:grid-cols-3 gap-3 ${indicesError ? "opacity-60" : ""}`}>
                {indices.map((idx) => {
                  const isPositive = Number(idx.change) >= 0;
                  const isSelected = symbol === idx.underlying_name;
                  return (
                    <Button variant="tab" pressed={isSelected} className="text-left transition-all" key={idx.underlying_name} onClick={() => setSymbol(idx.underlying_name)}>
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-xs font-mono font-semibold text-terminal-text">{idx.underlying_name}</span>
                        <span className="flex items-center gap-1.5">
                          <ProvenanceBadge label={idx.provenance} />
                          <StaleChip updatedAt={indicesAt} />
                        </span>
                      </div>
                      <div className="mt-1.5 flex flex-wrap items-baseline justify-between gap-2 font-mono tabular-nums">
                        <span className="text-lg font-semibold text-terminal-text break-words">{formatNumber(idx.ltp, 2)}</span>
                        <span className={`text-xs font-semibold ${isPositive ? "text-profit" : "text-loss"}`}>
                          {isPositive ? "▲ +" : "▼ "}
                          {formatNumber(idx.change, 2)} ({formatNumber(idx.change_pct, 2)}%)
                        </span>
                      </div>
                    </Button>
                  );
                })}
              </div>
            </>
          )}
        </section>

        <WatchlistStrip
          entries={signedOut ? [] : watchlistEntries}
          activeSymbol={symbol}
          onSelect={setSymbol}
          searchQuery={searchQuery}
          onSearchQuery={setSearchQuery}
          searchResults={searchResults}
          searching={searching}
          searchError={searchError}
        />

        <section
          ref={chartSectionRef}
          aria-label="Chart and indicators"
          className="terminal-card p-3.5 space-y-3 bg-terminal-panel"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-3 text-xs font-mono">
              <span className="text-terminal-text font-bold">{symbol}</span>
              <StaleChip updatedAt={chartAt} />
              {switching && <StatusPill tone="info">Loading {symbol} {timeframe}…</StatusPill>}
              <span className="text-terminal-text font-semibold tabular-nums">
                LTP: {latestClose !== null ? formatNumber(latestClose, 2) : "Unavailable"}
                {tickMs ? ` (${formatIstTime(tickMs)})` : ""}
              </span>
              <span className="text-terminal-secondary">EMA9: {indicators?.ema_9 ?? "—"}</span>
              <span className="text-terminal-secondary">EMA20: {indicators?.ema_20 ?? "—"}</span>
              <span className="text-terminal-secondary">VWAP: {indicators?.vwap ?? "—"}</span>
              <span className="text-data text-terminal-muted">
                prefs: {prefsSource === "server" ? "saved to account" : prefsSource === "local" ? "saved in this browser only" : "defaults"}
              </span>
            </div>
            <div
              role="radiogroup"
              aria-label="Select timeframe"
              className="flex max-w-full items-center gap-1 overflow-x-auto bg-terminal-surface p-1 rounded-md border border-terminal-border"
            >
              {TIMEFRAMES.map((tf) => (
                <Button variant="tab" className="shrink-0 font-mono font-medium" key={tf} role="radio" aria-checked={timeframe === tf} onClick={() => setTimeframe(tf)}>
                  {tf}
                </Button>
              ))}
            </div>
          </div>

          {/* Chart controls */}
          <fieldset disabled={signedOut} className="space-y-2">
            <legend className="sr-only">Chart controls</legend>
            <div className="flex flex-wrap items-center gap-1.5">
              <div role="radiogroup" aria-label="Chart type" className="flex flex-wrap items-center gap-1">
                {CHART_TYPES.map((ct) => (
                  <Button
                    key={ct.value}
                    variant="tab"
                    role="radio"
                    aria-checked={prefs.chartType === ct.value}
                    onClick={() => updatePrefs({ ...prefs, chartType: ct.value })}
                  >
                    {ct.label}
                  </Button>
                ))}
              </div>
              {paneToggle("volume", "Volume")}
              {paneToggle("rsi", "RSI")}
              {paneToggle("macd", "MACD")}
              {paneToggle("pcr", "PCR")}
              {isSmallScreen && (
                <Button variant="toggle" pressed={mobilePanesExpanded} onClick={() => setMobilePanesExpanded(!mobilePanesExpanded)}>
                  {mobilePanesExpanded ? "Collapse panes" : "Expand panes"}
                </Button>
              )}
              <Button
                variant="toggle"
                pressed={prefs.showOverlays}
                onClick={() => updatePrefs({ ...prefs, showOverlays: !prefs.showOverlays })}
              >
                OI overlays {prefs.showOverlays ? "ON" : "OFF"}
              </Button>
              <Button
                variant="toggle"
                pressed={prefs.showEventMarkers}
                onClick={() => updatePrefs({ ...prefs, showEventMarkers: !prefs.showEventMarkers })}
              >
                Events {prefs.showEventMarkers ? "ON" : "OFF"}
              </Button>
              <span className="ml-auto flex flex-wrap items-center gap-2">
                <label htmlFor="chart-height" className="text-data font-mono text-terminal-muted">
                  Height
                </label>
                <input
                  id="chart-height"
                  type="range"
                  min={320}
                  max={800}
                  step={20}
                  value={prefs.height}
                  onChange={(e) => updatePrefs({ ...prefs, height: Number(e.target.value) })}
                  className="w-24"
                />
                <Button variant="outline" onClick={toggleFullscreen} aria-label={isFullscreen ? "Exit fullscreen chart" : "Fullscreen chart"}>
                  {isFullscreen ? <Minimize className="w-3.5 h-3.5" aria-hidden="true" /> : <Maximize className="w-3.5 h-3.5" aria-hidden="true" />}
                  {isFullscreen ? "Exit fullscreen" : "Fullscreen"}
                </Button>
              </span>
            </div>

            <div className="flex flex-wrap items-start gap-3">
              <details className="rounded-md border border-terminal-border bg-terminal-bg px-3 py-2">
                <summary className="min-h-[32px] cursor-pointer text-xs font-mono font-semibold text-terminal-text">
                  Indicator settings
                </summary>
                <div className="mt-2 space-y-2 text-xs font-mono">
                  {prefs.mas.map((ma, i) => (
                    <div key={i} className="flex flex-wrap items-center gap-2">
                      <label className="flex items-center gap-1.5">
                        <input
                          type="checkbox"
                          checked={ma.enabled}
                          onChange={(e) => {
                            const mas = prefs.mas.map((m, j) => (j === i ? { ...m, enabled: e.target.checked } : m));
                            updatePrefs({ ...prefs, mas });
                          }}
                        />
                        MA {i + 1}
                      </label>
                      <label className="sr-only" htmlFor={`ma-kind-${i}`}>MA {i + 1} type</label>
                      <select
                        id={`ma-kind-${i}`}
                        value={ma.kind}
                        onChange={(e) => {
                          const mas = prefs.mas.map((m, j) => (j === i ? { ...m, kind: e.target.value as "ema" | "sma" } : m));
                          updatePrefs({ ...prefs, mas });
                        }}
                        className="min-h-[36px] rounded border border-terminal-border-strong bg-terminal-panel px-2 text-terminal-text"
                      >
                        <option value="ema">EMA</option>
                        <option value="sma">SMA</option>
                      </select>
                      <label className="sr-only" htmlFor={`ma-period-${i}`}>MA {i + 1} period</label>
                      <input
                        id={`ma-period-${i}`}
                        type="number"
                        min={2}
                        max={500}
                        value={ma.period}
                        onChange={(e) => {
                          const period = Math.min(500, Math.max(2, Number(e.target.value) || 2));
                          const mas = prefs.mas.map((m, j) => (j === i ? { ...m, period } : m));
                          updatePrefs({ ...prefs, mas });
                        }}
                        className="min-h-[36px] w-20 rounded border border-terminal-border-strong bg-terminal-panel px-2 text-terminal-text"
                      />
                    </div>
                  ))}
                  {(
                    [
                      ["showVwapBands", "VWAP ±1σ/±2σ bands"],
                      ["showBollinger", "Bollinger Bands (20, 2)"],
                      ["showSupertrend", "Supertrend (10, 3)"],
                    ] as Array<[keyof ChartPrefs, string]>
                  ).map(([key, label]) => (
                    <label key={key} className="flex items-center gap-1.5">
                      <input
                        type="checkbox"
                        checked={Boolean(prefs[key])}
                        onChange={(e) => updatePrefs({ ...prefs, [key]: e.target.checked })}
                      />
                      {label}
                    </label>
                  ))}
                  {indicatorSeriesError && <p className="text-warn">{indicatorSeriesError}</p>}
                </div>
              </details>

              <div className="space-y-1.5" role="group" aria-label="Drawing tools">
                <div className="flex flex-wrap items-center gap-1.5">
                  {(
                    [
                      ["select", "Select / move"],
                      ["trendline", "Trendline"],
                      ["hline", "H-line"],
                      ["fibonacci", "Fibonacci"],
                      ["rectangle", "Rectangle"],
                    ] as Array<[DrawingTool, string]>
                  ).map(([tool, label]) => (
                    <Button
                      key={tool}
                      variant="toggle"
                      pressed={drawingTool === tool}
                      disabled={isSmallScreen}
                      onClick={() => setDrawingTool(drawingTool === tool ? null : tool)}
                      aria-label={`${label} drawing tool`}
                    >
                      {label}
                    </Button>
                  ))}
                  <Button
                    variant="danger-outline"
                    disabled={!selectedDrawingId}
                    onClick={() => handleDrawingDelete(selectedDrawingId)}
                    aria-label="Delete selected drawing"
                  >
                    <Trash2 className="w-3.5 h-3.5" aria-hidden="true" /> Delete
                  </Button>
                </div>
                <p className="text-data font-mono text-terminal-muted">
                  {isSmallScreen
                    ? "Drawings are read-only on small screens."
                    : drawingTool === "select"
                      ? "Drag a drawing endpoint to edit it; select from the list to delete."
                      : drawingTool
                        ? `Click ${drawingTool === "hline" ? "once" : "two points"} on the price pane to place the ${drawingTool}. Saved per symbol + timeframe.`
                        : `${drawings.length} drawing(s) for ${symbol} ${timeframe}. Pick a tool to draw.`}
                </p>
                {drawingsError && <p className="text-data font-mono text-warn">{drawingsError}</p>}
                {drawings.length > 0 && (
                  <ul className="flex flex-wrap gap-1.5" aria-label="Drawings list">
                    {drawings.map((d, i) => (
                      <li key={d.id ?? i}>
                        <Button
                          variant="toggle"
                          pressed={d.id !== undefined && d.id === selectedDrawingId}
                          onClick={() => setSelectedDrawingId(d.id ?? null)}
                          aria-label={`Select ${d.kind} drawing ${i + 1}`}
                        >
                          {d.kind} {i + 1}
                          {d.id?.startsWith("local-") ? " (unsaved)" : ""}
                        </Button>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
          </fieldset>

          {indicatorSeriesError && !signedOut && (
            <p className="text-xs font-mono text-warn">{indicatorSeriesError}</p>
          )}
          {prefs.panes.pcr && (!overlays || overlays.pcr_series.length === 0) && !signedOut && (
            <p className="text-xs font-mono text-terminal-muted">
              PCR pane: no PCR series returned by overlays yet — pane stays empty rather than interpolated.
            </p>
          )}
          {overlaysError && prefs.showOverlays && (
            <p className="text-xs font-mono text-warn">
              Options overlays UNAVAILABLE: {overlaysError} — OI walls / max pain / gamma flip are not shown rather than guessed.
            </p>
          )}
          {overlays && prefs.showOverlays && overlays.oi_walls.length === 0 && overlays.max_pain === null && (
            <p className="text-xs font-mono text-terminal-muted">
              Options overlays returned no OI walls or max pain for {symbol} (null from source) — nothing plotted.
              {overlays.ivp !== null ? ` IVP ${formatNumber(overlays.ivp, 0)}.` : ""}
            </p>
          )}

          {error && candles.length === 0 && authenticated ? (
            <PanelError message={`Market analytics unavailable: ${error}`} onRetry={() => void fetchMarketBundle(true)} />
          ) : signedOut ? (
            <div className="flex min-h-[320px] items-center justify-center rounded-lg border border-terminal-border bg-terminal-bg px-4 text-center">
              <p className="max-w-md text-xs font-mono text-terminal-muted">
                Chart UNAVAILABLE while signed out. Sign in to load 500 candles, indicator panes, OI overlays,
                drawings and the next-candle probability bar. No placeholder candles are drawn.
              </p>
            </div>
          ) : (
            <>
              {chartStale && (
                <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
                  <span>Refresh failed ({error}) — chart shows last data from {formatIstTime(chartAt)}.</span>
                  <Button variant="outline" onClick={() => void fetchMarketBundle(true)}>Retry</Button>
                </div>
              )}
              {showingPrevious && (
                <p className="text-xs text-info" role="status">
                  Showing previous {chartLoadedFor} data while {symbol} {timeframe} loads — chart height is preserved.
                </p>
              )}
              <div className={`relative ${switching || chartStale ? "opacity-60" : ""}`} style={{ minHeight: chartHeight }}>
                {candles.length === 0 && authenticated ? (
                  <SkeletonRows rows={6} />
                ) : (
                  <AdvancedChart
                    candles={candles}
                    symbol={symbol}
                    timeframe={timeframe}
                    prefs={effectivePrefs}
                    height={chartHeight}
                    indicatorSeries={indicatorSeries}
                    fallbackSeries={indicators?.series}
                    overlays={overlays}
                    highlightStrike={highlightStrike}
                    ghost={nextCandle?.prediction ?? null}
                    showGhost={prefs.ghostOptIn && nextCandleEligible(symbol, timeframe).eligible}
                    pastPredictions={prefs.showPastPredictions ? pastPredictions : []}
                    drawings={drawings}
                    drawingTool={drawingTool}
                    selectedDrawingId={selectedDrawingId}
                    drawingsReadOnly={isSmallScreen}
                    onSelectDrawing={setSelectedDrawingId}
                    onDrawingCreate={handleDrawingCreate}
                    onDrawingUpdate={handleDrawingUpdate}
                    onNeedOlder={() => void loadOlder()}
                    hasMore={hasMore}
                    loadingOlder={loadingOlder}
                  />
                )}
                {switching && candles.length > 0 && (
                  <div className="absolute inset-0 flex items-start justify-end p-2" aria-hidden="true">
                    <span className="rounded bg-info-solid px-2 py-1 text-data font-semibold text-white">Updating…</span>
                  </div>
                )}
              </div>
              <p className="text-data font-mono text-terminal-muted">
                {candles.length} candles loaded{hasMore ? " · scroll left to load older history" : " · start of available history"}.
                {!wsConnected && " WebSocket down — REST refresh every 20s; last candle may lag."}
              </p>
            </>
          )}

          {indicators && (
            <div className="space-y-2 pt-2.5 border-t border-terminal-border text-xs font-mono tabular-nums">
              <div className="grid grid-cols-2 sm:grid-cols-6 gap-2">
                <div><span className="text-terminal-muted">RSI(14): </span><span className="text-terminal-text font-semibold">{indicators.rsi_14 ?? "—"}</span></div>
                <div><span className="text-terminal-muted">MACD: </span><span className="text-terminal-text font-semibold">{indicators.macd ?? "—"}</span></div>
                <div><span className="text-terminal-muted">ATR(14): </span><span className="text-terminal-text font-semibold">{indicators.atr_14 ?? "—"}</span></div>
                <div><span className="text-terminal-muted">ADX(14): </span><span className="text-terminal-text font-semibold">{indicators.adx_14 ?? "—"}</span></div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <StatusPill tone="profit">Support</StatusPill>
                  <span className="font-semibold text-terminal-text">{indicators.support_levels.slice(-2).join(", ") || "—"}</span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <StatusPill tone="loss">Resistance</StatusPill>
                  <span className="font-semibold text-terminal-text">{indicators.resistance_levels.slice(-2).join(", ") || "—"}</span>
                </div>
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 pt-2 border-t border-terminal-border/70 text-data">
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
                    <span className="text-terminal-secondary">({indicators.orb.orb_low}–{indicators.orb.orb_high})</span>
                  )}
                </div>
                <div>
                  <span className="text-terminal-muted">CPR (BC/PP/TC): </span>
                  <span className="text-terminal-secondary font-semibold">
                    {indicators.cpr?.pp ? `${indicators.cpr.bc}/${indicators.cpr.pp}/${indicators.cpr.tc}` : "—"}
                  </span>
                </div>
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 pt-2 border-t border-terminal-border/70 text-data">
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
                  <StatusPill tone={orderFlow?.pressure?.includes("BUY") ? "profit" : orderFlow?.pressure?.includes("SELL") ? "loss" : "neutral"}>
                    {orderFlow?.pressure ?? "unknown"}
                  </StatusPill>
                  {orderFlow?.imbalance_ratio != null && (
                    <span className="text-terminal-secondary">
                      ({Math.round(orderFlow.imbalance_ratio * 100)}% imb · B:{orderFlow.bid_qty_total ?? 0}/A:{orderFlow.ask_qty_total ?? 0})
                    </span>
                  )}
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-terminal-muted">MTF Confluence:</span>
                  {mtf ? (
                    <StatusPill tone={biasTone(mtf.bias)}>{mtf.bias} ({mtf.alignment_score}/100)</StatusPill>
                  ) : (
                    <StatusPill tone="warn">Unavailable</StatusPill>
                  )}
                </div>
              </div>
            </div>
          )}
        </section>

        <NextCandlePanel
          symbol={symbol}
          timeframe={timeframe}
          data={nextCandle}
          error={signedOut ? "Sign in to load the prediction." : nextCandleError}
          loading={nextCandleLoading}
          ghostOptIn={prefs.ghostOptIn}
          onGhostOptIn={(v) => updatePrefs({ ...prefs, ghostOptIn: v })}
          showPast={prefs.showPastPredictions}
          onShowPast={(v) => updatePrefs({ ...prefs, showPastPredictions: v })}
        />

        <div className="grid grid-cols-1 xl:grid-cols-3 gap-4">
          <div className="xl:col-span-2 space-y-4">
            <StrikeLadderPanel
              ladder={ladder}
              error={signedOut ? "Sign in to load the strike ladder." : ladderError}
              loading={panelsLoading}
              underlying={underlying}
              onHoverStrike={setHighlightStrike}
              onSelectStrike={(strike, optionType) => setStrikeView({ strike, optionType })}
              selected={strikeView}
            />
            {strikeView && (
              <section aria-label="Strike premium chart" className="terminal-card p-3.5 space-y-2">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="text-xs font-mono font-bold text-terminal-text">
                    {underlying} {strikeView.strike} {strikeView.optionType} premium · {timeframe}
                    {ladder?.expiry ? ` · expiry ${ladder.expiry}` : ""}
                  </h2>
                  <StatusPill tone="info">
                    {strikeProvenance ? `source: ${strikeProvenance}` : "provenance not reported by source"}
                  </StatusPill>
                  <Button variant="outline" className="ml-auto" onClick={() => setStrikeView(null)}>
                    Close strike chart
                  </Button>
                </div>
                {strikeError && strikeCandles.length === 0 ? (
                  <PanelError message={strikeError} />
                ) : (
                  <CandlestickChart candles={strikeCandles} height={320} />
                )}
                <p className="text-data font-mono text-terminal-muted">
                  Premium candles from recorder/backfill. Backfilled bars may have no bid/ask — treat thin
                  premium history with care. No next-candle prediction on option premium.
                </p>
              </section>
            )}
          </div>
          <div className="space-y-4">
            <VixPanel data={vix} error={signedOut ? "Sign in to load VIX." : vixError} loading={panelsLoading} />
            <FiiDiiPanel data={fiiDii} error={signedOut ? "Sign in to load FII/DII." : fiiDiiError} loading={panelsLoading} />
            <EventsPanel events={events} error={signedOut ? "Sign in to load events." : eventsError} loading={panelsLoading} nowMs={nowMs} />
          </div>
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <BreadthPanel
            data={breadth}
            error={signedOut ? "Sign in to load breadth." : breadthError}
            loading={panelsLoading}
            onSelect={setSymbol}
          />
          <MoversPanel
            movers={movers}
            asOf={moversAsOf}
            error={signedOut ? "Sign in to load movers." : moversError}
            loading={panelsLoading}
            onSelect={setSymbol}
          />
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <section aria-label="Multi-timeframe alignment" className="terminal-card p-4 space-y-2.5 text-xs font-mono">
            <SectionHeader title={`Multi-timeframe alignment (${symbol})`} actions={<StaleChip updatedAt={mtfAt} />} />
            {mtfError && !mtf ? (
              <PanelError message={`MTF confluence unavailable: ${mtfError}`} onRetry={() => void fetchMarketBundle(false)} />
            ) : mtf ? (
              <div className={mtfError ? "opacity-60 space-y-2.5" : "space-y-2.5"}>
                {mtfError && <p className="text-warn">Refresh failed ({mtfError}) — showing last MTF data.</p>}
                <div className="flex justify-end">
                  <StatusPill tone={biasTone(mtf.bias)}>{mtf.bias} · {mtf.alignment_score}/100</StatusPill>
                </div>
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                  {Object.entries(mtf.timeframes).map(([tfKey, info]) => (
                    <div key={tfKey} className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 space-y-1">
                      <div className="flex flex-wrap items-center justify-between gap-1 font-bold text-terminal-text">
                        <span>{tfKey}</span>
                        <StatusPill tone={biasTone(info.bias)}>{info.bias}</StatusPill>
                      </div>
                      <div className="text-data text-terminal-muted">RSI {info.rsi_14 ?? "—"} · ST {info.supertrend ?? "—"}</div>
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
                {sectorError && <p className="text-warn">Refresh failed ({sectorError}) — showing last sector data.</p>}
                <div className="grid grid-cols-2 sm:grid-cols-3 gap-2">
                  {sectorData.sectors.map((sec) => (
                    <div key={sec.symbol} className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 space-y-1">
                      <div className="flex flex-wrap items-center justify-between gap-1 font-semibold text-terminal-text">
                        <span className="break-words">{sec.symbol.replace("NIFTY ", "")}</span>
                        <StatusPill tone={sec.quadrant === "LEADING" ? "profit" : sec.quadrant === "LAGGING" ? "loss" : "warn"}>
                          {sec.quadrant}
                        </StatusPill>
                      </div>
                      <div className="text-data text-terminal-secondary tabular-nums">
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
