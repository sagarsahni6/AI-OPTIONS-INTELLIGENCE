"use client";

/**
 * Advanced live chart (Phase 1–3): lightweight-charts v5 panes, chart types,
 * indicator series, options overlays, drawing tools (SVG overlay synced to
 * chart coordinates), ghost-candle prediction rendering, crosshair OHLC
 * legend, scroll-back lazy-load hook, last-price line + candle countdown.
 * The legacy CandlestickChart stays for other surfaces (SignalChartDrawer).
 */
import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import {
  AreaSeries,
  CandlestickSeries,
  ColorType,
  HistogramSeries,
  LineSeries,
  TickMarkType,
  createChart,
  createSeriesMarkers,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type ISeriesMarkersPluginApi,
  type SeriesType,
  type Time,
} from "lightweight-charts";
import { useTerminal } from "@/components/common/TerminalProvider";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import { Button, StatusPill } from "@/components/common/ui";
import { formatInr, formatNumber } from "@/lib/format";
import { useNow } from "@/lib/polling";
import {
  candleCountdownSec,
  fibLevels,
  formatCountdown,
  ghostColor,
  ghostGeometry,
  heikinAshi,
  logicalIndexToTime,
  timeToLogicalIndex,
  type ChartDrawing,
  type ChartPrefs,
  type CleanCandle,
  type DrawingKind,
  type DrawingPoint,
  type NextCandlePrediction,
} from "@/lib/chart-advance";
import {
  asPoints,
  seriesFor,
  subSeries,
  supertrendPoints,
  type ChartOverlays,
  type ScoredPrediction,
  type SeriesPoint,
} from "@/components/market/types";
import { tokenColor, type CandlePoint, type OverlayLinePoint } from "./CandlestickChart";

export type DrawingTool = DrawingKind | "select" | null;

const MA_COLORS = ["--info-solid", "--warn-solid", "--violet-solid", "--live-solid"];
const MA_FALLBACK = ["#0284c7", "#d97706", "#7c3aed", "#059669"];

function cleanCandles(candles: CandlePoint[]): { clean: CleanCandle[]; dropped: number } {
  const byTime = new Map<number, CleanCandle>();
  let dropped = 0;
  for (const c of candles) {
    const timeSec = Math.floor(new Date(c.candle_ts_utc).getTime() / 1000);
    const open = Number(c.open_price);
    const high = Number(c.high_price);
    const low = Number(c.low_price);
    const close = Number(c.close_price);
    const volume = Number(c.volume);
    if (!Number.isFinite(timeSec) || timeSec <= 0 || ![open, high, low, close].every(Number.isFinite)) {
      dropped++;
      continue;
    }
    byTime.set(timeSec, {
      timeSec,
      open,
      high: Math.max(open, high, low, close),
      low: Math.min(open, high, low, close),
      close,
      volume: Number.isFinite(volume) && volume > 0 ? volume : 0,
    });
  }
  return { clean: [...byTime.values()].sort((a, b) => a.timeSec - b.timeSec), dropped };
}

function toLine(points: SeriesPoint[]): Array<{ time: Time; value: number }> {
  const byTime = new Map<number, number>();
  for (const p of points) {
    const t = Math.floor(new Date(p.time).getTime() / 1000);
    if (Number.isFinite(t) && t > 0 && Number.isFinite(p.value)) byTime.set(t, p.value);
  }
  return [...byTime.entries()].sort((a, b) => a[0] - b[0]).map(([t, v]) => ({ time: t as Time, value: v }));
}

function fmtIst(unixSec: number, withDate: boolean): string {
  const d = new Date(unixSec * 1000);
  if (Number.isNaN(d.getTime())) return "—";
  return new Intl.DateTimeFormat("en-IN", {
    timeZone: "Asia/Kolkata",
    hour12: false,
    ...(withDate ? { day: "2-digit", month: "short" } : {}),
    hour: "2-digit",
    minute: "2-digit",
  }).format(d);
}

export interface AdvancedChartProps {
  candles: CandlePoint[];
  symbol: string;
  timeframe: string;
  prefs: ChartPrefs;
  height: number;
  /** raw `series` object from GET /market/indicators (null = unavailable) */
  indicatorSeries: Record<string, unknown> | null;
  /** legacy /analytics/indicators series, used only if new endpoint has none */
  fallbackSeries?: { ema9: OverlayLinePoint[]; ema20: OverlayLinePoint[]; vwap: OverlayLinePoint[] };
  overlays: ChartOverlays | null;
  highlightStrike: number | null;
  ghost: NextCandlePrediction | null;
  showGhost: boolean;
  pastPredictions: ScoredPrediction[];
  drawings: ChartDrawing[];
  drawingTool: DrawingTool;
  selectedDrawingId: string | null;
  drawingsReadOnly: boolean;
  onSelectDrawing: (id: string | null) => void;
  onDrawingCreate: (kind: DrawingKind, points: DrawingPoint[]) => void;
  onDrawingUpdate: (drawing: ChartDrawing) => void;
  onNeedOlder: () => void;
  hasMore: boolean;
  loadingOlder: boolean;
}

export function AdvancedChart(props: AdvancedChartProps) {
  const {
    candles, symbol, timeframe, prefs, height, indicatorSeries, fallbackSeries,
    overlays, highlightStrike, ghost, showGhost, pastPredictions, drawings,
    drawingTool, selectedDrawingId, drawingsReadOnly,
  } = props;
  const { theme } = useTerminal();
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const mainSeriesRef = useRef<ISeriesApi<SeriesType> | null>(null);
  const seriesRef = useRef<Map<string, ISeriesApi<SeriesType>>>(new Map());
  const markersRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null);
  const priceLinesRef = useRef<IPriceLine[]>([]);
  const savedRangeRef = useRef<{ from: number; to: number } | null>(null);
  const prevSymbolTfRef = useRef<string>("");
  const propsRef = useRef(props);
  propsRef.current = props;
  const [epoch, setEpoch] = useState(0);
  const [overlayTick, setOverlayTick] = useState(0);
  const [crosshairTime, setCrosshairTime] = useState<number | null>(null);
  const [showTable, setShowTable] = useState(false);
  const [draftPoints, setDraftPoints] = useState<DrawingPoint[]>([]);
  const [dragState, setDragState] = useState<{ id: string; pointIndex: number; points: DrawingPoint[] } | null>(null);
  const tableId = useId();
  const nowMs = useNow(1000);

  const { clean, dropped } = useMemo(() => cleanCandles(candles), [candles]);
  const display = useMemo(
    () => (prefs.chartType === "heikin-ashi" ? heikinAshi(clean) : clean),
    [clean, prefs.chartType]
  );
  const timesSec = useMemo(() => clean.map((c) => c.timeSec), [clean]);

  const structuralKey = useMemo(
    () =>
      JSON.stringify({
        t: prefs.chartType,
        panes: prefs.panes,
        mas: prefs.mas,
        vwap: prefs.showVwapBands,
        bb: prefs.showBollinger,
        st: prefs.showSupertrend,
      }),
    [prefs]
  );

  /* ---------- indicator series extraction ---------- */
  const extracted = useMemo(() => {
    const s = indicatorSeries;
    const mas = prefs.mas.map((ma, i) => {
      let pts = asPoints(seriesFor(s, ma.kind, ma.period));
      if (pts.length === 0 && fallbackSeries) {
        if (ma.kind === "ema" && ma.period === 9) pts = fallbackSeries.ema9;
        if (ma.kind === "ema" && ma.period === 20) pts = fallbackSeries.ema20;
      }
      return { ...ma, index: i, points: pts };
    });
    const vwapRaw = seriesFor(s, "vwap_bands") ?? seriesFor(s, "vwap");
    let vwapMid = subSeries(vwapRaw, "vwap", "mid", "value", "middle");
    if (vwapMid.length === 0) vwapMid = asPoints(vwapRaw);
    if (vwapMid.length === 0 && fallbackSeries) vwapMid = fallbackSeries.vwap;
    const bbRaw = seriesFor(s, "bollinger");
    const macdRaw = seriesFor(s, "macd");
    return {
      mas,
      vwapMid,
      vwapUpper1: subSeries(vwapRaw, "upper_1", "upper1", "upper_1sd", "upper"),
      vwapLower1: subSeries(vwapRaw, "lower_1", "lower1", "lower_1sd", "lower"),
      vwapUpper2: subSeries(vwapRaw, "upper_2", "upper2", "upper_2sd"),
      vwapLower2: subSeries(vwapRaw, "lower_2", "lower2", "lower_2sd"),
      bbUpper: subSeries(bbRaw, "upper"),
      bbMid: subSeries(bbRaw, "middle", "mid"),
      bbLower: subSeries(bbRaw, "lower"),
      supertrend: supertrendPoints(seriesFor(s, "supertrend")),
      rsi: asPoints(seriesFor(s, "rsi", 14)),
      macd: subSeries(macdRaw, "macd", "line", "value"),
      macdSignal: subSeries(macdRaw, "signal"),
      macdHist: subSeries(macdRaw, "histogram", "hist"),
      volumeMa: asPoints(seriesFor(s, "volume_ma", 20)),
      pcr: overlays?.pcr_series ?? [],
    };
  }, [indicatorSeries, fallbackSeries, prefs.mas, overlays]);

  const legendValues = useMemo(() => {
    const map = new Map<string, Map<number, number>>();
    const add = (label: string, pts: SeriesPoint[]) => {
      const m = new Map<number, number>();
      for (const p of pts) m.set(Math.floor(new Date(p.time).getTime() / 1000), p.value);
      if (m.size) map.set(label, m);
    };
    for (const ma of extracted.mas) if (ma.enabled) add(`${ma.kind.toUpperCase()} ${ma.period}`, ma.points);
    if (prefs.showVwapBands) add("VWAP", extracted.vwapMid);
    if (prefs.showSupertrend) add("Supertrend", extracted.supertrend);
    if (prefs.panes.rsi) add("RSI", extracted.rsi);
    if (prefs.panes.macd) add("MACD", extracted.macd);
    if (prefs.panes.pcr) add("PCR", extracted.pcr);
    return map;
  }, [extracted, prefs]);

  /* ---------- chart creation (structural changes only) ---------- */
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const isDark = theme === "dark";
    const chart = createChart(container, {
      layout: {
        background: { type: ColorType.Solid, color: tokenColor("--terminal-panel", isDark ? "#0f172a" : "#ffffff") },
        textColor: tokenColor("--terminal-secondary", isDark ? "#cbd5e1" : "#475569"),
        panes: { separatorColor: tokenColor("--terminal-border", "#334155"), separatorHoverColor: tokenColor("--info-solid", "#0284c7") },
      },
      localization: {
        timeFormatter: (time: Time) => (typeof time === "number" ? `${fmtIst(time, true)} IST` : String(time)),
      },
      grid: {
        vertLines: { color: tokenColor("--terminal-surface", isDark ? "#1e293b" : "#eef2f7") },
        horzLines: { color: tokenColor("--terminal-surface", isDark ? "#1e293b" : "#eef2f7") },
      },
      crosshair: {
        vertLine: { color: tokenColor("--terminal-muted", "#64748b"), labelBackgroundColor: tokenColor("--terminal-text", "#0f172a") },
        horzLine: { color: tokenColor("--terminal-muted", "#64748b"), labelBackgroundColor: tokenColor("--terminal-text", "#0f172a") },
      },
      width: container.clientWidth,
      height,
      timeScale: {
        timeVisible: true,
        secondsVisible: false,
        rightOffset: 8,
        borderColor: tokenColor("--terminal-border", "#334155"),
        tickMarkFormatter: (time: Time, tickMarkType: TickMarkType) => {
          if (typeof time !== "number") return String(time);
          const showDate =
            tickMarkType === TickMarkType.DayOfMonth ||
            tickMarkType === TickMarkType.Month ||
            tickMarkType === TickMarkType.Year;
          return fmtIst(time, showDate);
        },
      },
      rightPriceScale: { borderColor: tokenColor("--terminal-border", "#334155") },
    });

    const series = new Map<string, ISeriesApi<SeriesType>>();
    const up = tokenColor("--profit-solid", "#059669");
    const down = tokenColor("--loss-solid", "#e11d48");
    let main: ISeriesApi<SeriesType>;
    if (prefs.chartType === "line") {
      main = chart.addSeries(LineSeries, { color: tokenColor("--info-solid", "#0284c7"), lineWidth: 2, title: symbol }, 0);
    } else if (prefs.chartType === "area") {
      main = chart.addSeries(
        AreaSeries,
        { lineColor: tokenColor("--info-solid", "#0284c7"), topColor: "rgba(2,132,199,0.35)", bottomColor: "rgba(2,132,199,0.02)", lineWidth: 2, title: symbol },
        0
      );
    } else {
      main = chart.addSeries(
        CandlestickSeries,
        { upColor: up, downColor: down, borderVisible: false, wickUpColor: up, wickDownColor: down, title: symbol },
        0
      );
    }
    series.set("main", main);

    prefs.mas.forEach((ma, i) => {
      if (!ma.enabled) return;
      series.set(
        `ma${i}`,
        chart.addSeries(
          LineSeries,
          { color: tokenColor(MA_COLORS[i], MA_FALLBACK[i]), lineWidth: 2, title: `${ma.kind.toUpperCase()} ${ma.period}`, priceLineVisible: false, lastValueVisible: false },
          0
        )
      );
    });
    if (prefs.showVwapBands) {
      const violet = tokenColor("--violet-solid", "#7c3aed");
      series.set("vwap", chart.addSeries(LineSeries, { color: violet, lineWidth: 2, title: "VWAP", priceLineVisible: false, lastValueVisible: false }, 0));
      for (const k of ["vwapU1", "vwapL1", "vwapU2", "vwapL2"]) {
        series.set(k, chart.addSeries(LineSeries, { color: violet, lineWidth: 1, lineStyle: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false }, 0));
      }
    }
    if (prefs.showBollinger) {
      const c = tokenColor("--terminal-muted", "#64748b");
      series.set("bbMid", chart.addSeries(LineSeries, { color: c, lineWidth: 1, title: "BB mid", priceLineVisible: false, lastValueVisible: false }, 0));
      series.set("bbU", chart.addSeries(LineSeries, { color: c, lineWidth: 1, lineStyle: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false }, 0));
      series.set("bbL", chart.addSeries(LineSeries, { color: c, lineWidth: 1, lineStyle: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false }, 0));
    }
    if (prefs.showSupertrend) {
      series.set("supertrend", chart.addSeries(LineSeries, { color: up, lineWidth: 2, title: "Supertrend", priceLineVisible: false, lastValueVisible: false }, 0));
    }

    let pane = 0;
    const paneHeights: Array<[number, number]> = [];
    if (prefs.panes.volume) {
      pane += 1;
      series.set("volume", chart.addSeries(HistogramSeries, { priceFormat: { type: "volume" }, title: "Volume", priceLineVisible: false }, pane));
      series.set("volumeMa", chart.addSeries(LineSeries, { color: tokenColor("--warn-solid", "#d97706"), lineWidth: 1, title: "Vol MA 20", priceLineVisible: false, lastValueVisible: false }, pane));
      paneHeights.push([pane, 70]);
    }
    if (prefs.panes.rsi) {
      pane += 1;
      series.set("rsi", chart.addSeries(LineSeries, { color: tokenColor("--violet-solid", "#7c3aed"), lineWidth: 2, title: "RSI 14", priceLineVisible: false }, pane));
      paneHeights.push([pane, 80]);
    }
    if (prefs.panes.macd) {
      pane += 1;
      series.set("macdHist", chart.addSeries(HistogramSeries, { title: "MACD hist", priceLineVisible: false, lastValueVisible: false }, pane));
      series.set("macd", chart.addSeries(LineSeries, { color: tokenColor("--info-solid", "#0284c7"), lineWidth: 2, title: "MACD", priceLineVisible: false }, pane));
      series.set("macdSignal", chart.addSeries(LineSeries, { color: tokenColor("--warn-solid", "#d97706"), lineWidth: 1, title: "Signal", priceLineVisible: false, lastValueVisible: false }, pane));
      paneHeights.push([pane, 80]);
    }
    if (prefs.panes.pcr) {
      pane += 1;
      series.set("pcr", chart.addSeries(LineSeries, { color: tokenColor("--live-solid", "#059669"), lineWidth: 2, title: "PCR (OI)", priceLineVisible: false }, pane));
      paneHeights.push([pane, 70]);
    }

    chartRef.current = chart;
    mainSeriesRef.current = main;
    seriesRef.current = series;
    markersRef.current = createSeriesMarkers(main, []);
    priceLinesRef.current = [];

    // Sub-pane heights after layout settles.
    requestAnimationFrame(() => {
      const panes = chart.panes();
      for (const [idx, h] of paneHeights) panes[idx]?.setHeight(h);
      setOverlayTick((n) => n + 1);
    });

    const onRange = (range: { from: number; to: number } | null) => {
      if (range) {
        savedRangeRef.current = range;
        const p = propsRef.current;
        if (range.from < 12 && p.hasMore && !p.loadingOlder) p.onNeedOlder();
      }
      setOverlayTick((n) => n + 1);
    };
    chart.timeScale().subscribeVisibleLogicalRangeChange(onRange);
    const onCrosshair = (param: { time?: Time }) => {
      setCrosshairTime(typeof param.time === "number" ? param.time : null);
    };
    chart.subscribeCrosshairMove(onCrosshair);

    const ro = new ResizeObserver((entries) => {
      for (const e of entries) {
        if (e.contentRect.width > 0) chart.applyOptions({ width: Math.floor(e.contentRect.width) });
      }
      setOverlayTick((n) => n + 1);
    });
    ro.observe(container);
    setEpoch((n) => n + 1);

    return () => {
      ro.disconnect();
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(onRange);
      chart.unsubscribeCrosshairMove(onCrosshair);
      chartRef.current = null;
      mainSeriesRef.current = null;
      seriesRef.current = new Map();
      markersRef.current = null;
      priceLinesRef.current = [];
      chart.remove();
    };
    // structuralKey captures prefs structure; height/theme/symbol handled too
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [structuralKey, height, theme, symbol]);

  /* ---------- data ---------- */
  useEffect(() => {
    const chart = chartRef.current;
    const series = seriesRef.current;
    const main = mainSeriesRef.current;
    if (!chart || !main || epoch === 0) return;
    const set = (key: string, data: unknown[]) => {
      const s = series.get(key);
      if (s) (s as ISeriesApi<SeriesType>).setData(data as never);
    };

    if (prefs.chartType === "line" || prefs.chartType === "area") {
      set("main", display.map((c) => ({ time: c.timeSec as Time, value: c.close })));
    } else {
      set("main", display.map((c) => ({ time: c.timeSec as Time, open: c.open, high: c.high, low: c.low, close: c.close })));
    }
    for (const ma of extracted.mas) if (ma.enabled) set(`ma${ma.index}`, toLine(ma.points));
    set("vwap", toLine(extracted.vwapMid));
    set("vwapU1", toLine(extracted.vwapUpper1));
    set("vwapL1", toLine(extracted.vwapLower1));
    set("vwapU2", toLine(extracted.vwapUpper2));
    set("vwapL2", toLine(extracted.vwapLower2));
    set("bbMid", toLine(extracted.bbMid));
    set("bbU", toLine(extracted.bbUpper));
    set("bbL", toLine(extracted.bbLower));
    set(
      "supertrend",
      extracted.supertrend.map((p) => ({
        time: Math.floor(new Date(p.time).getTime() / 1000) as Time,
        value: p.value,
        color: p.direction === "down" ? tokenColor("--loss-solid", "#e11d48") : tokenColor("--profit-solid", "#059669"),
      }))
    );
    set(
      "volume",
      clean.map((c) => ({
        time: c.timeSec as Time,
        value: c.volume,
        color: c.close >= c.open ? "rgba(5,150,105,0.45)" : "rgba(225,29,72,0.45)",
      }))
    );
    set("volumeMa", toLine(extracted.volumeMa));
    set("rsi", toLine(extracted.rsi));
    set("macd", toLine(extracted.macd));
    set("macdSignal", toLine(extracted.macdSignal));
    set(
      "macdHist",
      toLine(extracted.macdHist).map((p) => ({
        ...p,
        color: p.value >= 0 ? "rgba(5,150,105,0.55)" : "rgba(225,29,72,0.55)",
      }))
    );
    set("pcr", toLine(extracted.pcr));

    /* price lines: last price, overlays, positions, highlight, RSI/PCR bands */
    for (const pl of priceLinesRef.current) {
      try {
        // price lines belong to various series; removal via owner tracked below
        (pl as unknown as { __owner?: ISeriesApi<SeriesType> }).__owner?.removePriceLine(pl);
      } catch {
        /* chart recreated */
      }
    }
    priceLinesRef.current = [];
    const addLine = (ownerKey: string, price: number | null, color: string, title: string, style = 2) => {
      const owner = series.get(ownerKey);
      if (!owner || price === null || !Number.isFinite(price) || price <= 0) return;
      const line = owner.createPriceLine({ price, color, lineWidth: 1, lineStyle: style, axisLabelVisible: true, title });
      (line as unknown as { __owner?: ISeriesApi<SeriesType> }).__owner = owner;
      priceLinesRef.current.push(line);
    };
    const last = clean[clean.length - 1];
    const prev = clean[clean.length - 2];
    if (last) {
      addLine("main", last.close, last.close >= (prev?.close ?? last.open) ? tokenColor("--profit-solid", "#059669") : tokenColor("--loss-solid", "#e11d48"), "Last", 0);
    }
    if (prefs.showOverlays && overlays) {
      for (const w of overlays.oi_walls) {
        const isCall = (w.side ?? "").toUpperCase().includes("CE") || (w.side ?? "").toUpperCase().includes("CALL");
        addLine("main", w.strike, isCall ? tokenColor("--loss-solid", "#e11d48") : tokenColor("--profit-solid", "#059669"), `OI wall ${w.side ?? ""} ${formatNumber(w.strike, 0)}`);
      }
      addLine("main", overlays.max_pain, tokenColor("--violet-solid", "#7c3aed"), "Max pain");
      addLine("main", overlays.gamma_flip, tokenColor("--warn-solid", "#d97706"), "Gamma flip");
      for (const pm of overlays.position_markers) {
        const label = pm.label ?? (pm.kind === "proposal" ? "Proposal" : "Position");
        // Backend kind-markers carry a complete label ("X entry", "X SL");
        // field-style markers get the suffix appended here.
        const titled = (suffix: string) =>
          label.toLowerCase().includes(suffix.toLowerCase()) ? label : `${label} ${suffix}`;
        addLine("main", pm.entry ?? null, tokenColor("--info-solid", "#0284c7"), titled("entry"));
        addLine("main", pm.stop_loss ?? null, tokenColor("--loss-solid", "#e11d48"), titled("SL"));
        addLine("main", pm.target ?? null, tokenColor("--profit-solid", "#059669"), titled("target"));
      }
    }
    addLine("main", highlightStrike, tokenColor("--warn-solid", "#d97706"), `Strike ${highlightStrike ?? ""}`, 0);
    addLine("rsi", 70, tokenColor("--loss-solid", "#e11d48"), "70");
    addLine("rsi", 30, tokenColor("--profit-solid", "#059669"), "30");
    addLine("pcr", 1, tokenColor("--terminal-muted", "#64748b"), "PCR 1.0");

    /* markers: past predictions + position entries */
    const timeSet = new Set(timesSec);
    const markers: Array<Record<string, unknown>> = [];
    for (const p of pastPredictions) {
      const t = Math.floor(new Date(p.target_start).getTime() / 1000);
      if (!timeSet.has(t) || p.correct === null) continue;
      markers.push({
        time: t as Time,
        position: p.correct ? "belowBar" : "aboveBar",
        shape: "circle",
        color: p.correct ? tokenColor("--profit-solid", "#059669") : tokenColor("--loss-solid", "#e11d48"),
        text: p.correct ? "pred ✓" : "pred ✗",
      });
    }
    if (prefs.showOverlays && overlays) {
      for (const pm of overlays.position_markers) {
        if (!pm.time) continue;
        const t = Math.floor(new Date(pm.time).getTime() / 1000);
        if (!timeSet.has(t)) continue;
        markers.push({
          time: t as Time,
          position: "belowBar",
          shape: "arrowUp",
          color: tokenColor("--info-solid", "#0284c7"),
          text: pm.label ?? "entry",
        });
      }
    }
    markers.sort((a, b) => Number(a.time) - Number(b.time));
    markersRef.current?.setMarkers(markers as never);

    /* visible range: preserve bar-count across symbol/timeframe switch */
    const key = `${symbol}|${timeframe}`;
    if (clean.length > 0 && prevSymbolTfRef.current !== key) {
      const saved = savedRangeRef.current;
      const bars = saved ? Math.max(30, Math.min(400, saved.to - saved.from)) : 120;
      const to = clean.length - 1 + 8;
      chart.timeScale().setVisibleLogicalRange({ from: Math.max(0, to - bars), to });
      prevSymbolTfRef.current = key;
    }
    setOverlayTick((n) => n + 1);
  }, [clean, display, extracted, overlays, highlightStrike, pastPredictions, prefs, symbol, timeframe, epoch, timesSec]);

  /* ---------- SVG overlay geometry ---------- */
  const overlay = useMemo(() => {
    void overlayTick;
    const chart = chartRef.current;
    const main = mainSeriesRef.current;
    const container = containerRef.current;
    if (!chart || !main || !container || clean.length === 0) return null;
    const width = container.clientWidth;
    const paneHeight = chart.panes()[0]?.getHeight() ?? height;
    const xForTime = (iso: string): number | null => {
      const t = Math.floor(new Date(iso).getTime() / 1000);
      const logical = timeToLogicalIndex(timesSec, t);
      if (logical === null) return null;
      return chart.timeScale().logicalToCoordinate(logical as never);
    };
    const xForLogical = (logical: number): number | null =>
      chart.timeScale().logicalToCoordinate(logical as never);
    const yForPrice = (price: number): number | null => main.priceToCoordinate(price);
    const barWidth = (() => {
      const a = xForLogical(clean.length - 1);
      const b = xForLogical(clean.length - 2);
      return a !== null && b !== null ? Math.max(2, Math.abs(a - b)) : 8;
    })();
    return { width, paneHeight, xForTime, xForLogical, yForPrice, barWidth };
    // epoch forces recompute after chart recreation
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [overlayTick, clean, timesSec, height, epoch]);

  const ghostGeom = showGhost && ghost ? ghostGeometry(ghost) : null;

  const renderDrawing = (d: ChartDrawing, points: DrawingPoint[], selected: boolean) => {
    if (!overlay) return null;
    const color = selected ? tokenColor("--warn-solid", "#d97706") : tokenColor("--info-solid", "#0284c7");
    const xy = points.map((p) => ({ x: overlay.xForTime(p.time), y: overlay.yForPrice(p.price), price: p.price }));
    const key = d.id ?? `${d.kind}-${points[0]?.time}-${points[0]?.price}`;
    if (d.kind === "hline") {
      if (xy[0]?.y === null || xy[0]?.y === undefined) return null;
      return (
        <g key={key}>
          <line x1={0} x2={overlay.width} y1={xy[0].y} y2={xy[0].y} stroke={color} strokeWidth={selected ? 2 : 1.5} />
          <text x={6} y={xy[0].y - 4} fontSize={10} fill={color}>{formatNumber(xy[0].price, 2)}</text>
        </g>
      );
    }
    if (xy.length < 2 || xy.some((p) => p.x === null || p.y === null)) return null;
    const [a, b] = xy as Array<{ x: number; y: number; price: number }>;
    if (d.kind === "trendline") {
      return (
        <g key={key}>
          <line x1={a.x} y1={a.y} x2={b.x} y2={b.y} stroke={color} strokeWidth={selected ? 2.5 : 1.5} />
          <circle cx={a.x} cy={a.y} r={3.5} fill={color} />
          <circle cx={b.x} cy={b.y} r={3.5} fill={color} />
        </g>
      );
    }
    if (d.kind === "rectangle") {
      return (
        <rect
          key={key}
          x={Math.min(a.x, b.x)}
          y={Math.min(a.y, b.y)}
          width={Math.abs(b.x - a.x)}
          height={Math.abs(b.y - a.y)}
          fill="rgba(2,132,199,0.12)"
          stroke={color}
          strokeWidth={selected ? 2.5 : 1.5}
        />
      );
    }
    // fibonacci
    return (
      <g key={key}>
        {fibLevels(a.price, b.price).map(({ level, price }) => {
          const y = overlay.yForPrice(price);
          if (y === null) return null;
          return (
            <g key={level}>
              <line x1={Math.min(a.x, b.x)} x2={overlay.width} y1={y} y2={y} stroke={color} strokeWidth={1} strokeDasharray="4 3" opacity={0.8} />
              <text x={Math.min(a.x, b.x) + 4} y={y - 3} fontSize={10} fill={color}>
                {(level * 100).toFixed(1)}% {formatNumber(price, 1)}
              </text>
            </g>
          );
        })}
      </g>
    );
  };

  /* ---------- drawing interaction ---------- */
  const pointFromEvent = (e: React.PointerEvent): DrawingPoint | null => {
    const chart = chartRef.current;
    const main = mainSeriesRef.current;
    const rect = (e.currentTarget as HTMLElement).getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;
    if (!chart || !main) return null;
    const paneHeight = chart.panes()[0]?.getHeight() ?? height;
    if (y > paneHeight) return null; // drawings live on the price pane
    const logical = chart.timeScale().coordinateToLogical(x);
    const price = main.coordinateToPrice(y);
    if (logical === null || price === null) return null;
    const tSec = logicalIndexToTime(timesSec, logical);
    if (tSec === null) return null;
    return { time: new Date(Math.round(tSec) * 1000).toISOString(), price: Number(price) };
  };

  const handleOverlayClick = (e: React.PointerEvent) => {
    if (drawingsReadOnly || !drawingTool || drawingTool === "select") return;
    const pt = pointFromEvent(e);
    if (!pt) return;
    if (drawingTool === "hline") {
      props.onDrawingCreate("hline", [pt]);
      return;
    }
    const next = [...draftPoints, pt];
    if (next.length >= 2) {
      props.onDrawingCreate(drawingTool, next.slice(0, 2));
      setDraftPoints([]);
    } else {
      setDraftPoints(next);
    }
  };

  const handlePointerDown = (e: React.PointerEvent) => {
    if (drawingsReadOnly || drawingTool !== "select" || !overlay) return;
    const rect = (e.currentTarget as HTMLElement).getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;
    // nearest endpoint within 12px starts a drag (edit); otherwise select nearest drawing
    let best: { id: string; pointIndex: number; dist: number } | null = null;
    for (const d of drawings) {
      if (!d.id) continue;
      d.points.forEach((p, i) => {
        const px = overlay.xForTime(p.time);
        const py = overlay.yForPrice(p.price);
        if (px === null || py === null) return;
        const dist = Math.hypot(px - x, py - y);
        if (dist < 12 && (!best || dist < best.dist)) best = { id: d.id!, pointIndex: i, dist };
      });
    }
    const found = best as { id: string; pointIndex: number; dist: number } | null;
    if (found) {
      const d = drawings.find((dd) => dd.id === found.id);
      if (d?.id) {
        props.onSelectDrawing(d.id);
        setDragState({ id: d.id, pointIndex: found.pointIndex, points: d.points });
      }
    }
  };
  const handlePointerMove = (e: React.PointerEvent) => {
    if (!dragState) return;
    const pt = pointFromEvent(e);
    if (!pt) return;
    const points = dragState.points.map((p, i) => (i === dragState.pointIndex ? pt : p));
    setDragState({ ...dragState, points });
  };
  const handlePointerUp = () => {
    if (!dragState) return;
    const d = drawings.find((dd) => dd.id === dragState.id);
    if (d) props.onDrawingUpdate({ ...d, points: dragState.points });
    setDragState(null);
  };

  /* ---------- legend / summary ---------- */
  const last = clean[clean.length - 1];
  const legendCandle =
    (crosshairTime !== null ? clean.find((c) => c.timeSec === crosshairTime) : undefined) ?? last;
  const legendPrev = legendCandle ? clean[clean.indexOf(legendCandle) - 1] : undefined;
  const changePct =
    legendCandle && legendPrev && legendPrev.close > 0
      ? ((legendCandle.close - legendPrev.close) / legendPrev.close) * 100
      : legendCandle && legendCandle.open > 0
        ? ((legendCandle.close - legendCandle.open) / legendCandle.open) * 100
        : null;
  const countdown = candleCountdownSec(
    last?.timeSec ?? null,
    timeframe,
    nowMs ? Math.floor(nowMs / 1000) : Math.floor(Date.now() / 1000)
  );
  const summary =
    clean.length === 0
      ? `${symbol} chart. No candle data loaded.`
      : `${symbol} ${timeframe} ${prefs.chartType} chart, ${clean.length} candles, last close ${formatInr(last.close)}. ` +
        (ghostGeom && ghost
          ? `Ghost prediction shown for next candle: up ${Math.round(ghost.p_up * 100)}%, flat ${Math.round(ghost.p_flat * 100)}%, down ${Math.round(ghost.p_down * 100)}% — a probability forecast, not a real candle. `
          : "") +
        (overlays?.max_pain ? `Max pain ${formatInr(overlays.max_pain)}. ` : "") +
        `${drawings.length} drawing(s).`;
  const tableRows = clean.slice(-30).reverse();
  const staleOverlay = overlays?.stale_seconds !== null && overlays?.stale_seconds !== undefined && overlays.stale_seconds > 180;

  return (
    <div className="w-full rounded-lg border border-terminal-border bg-terminal-panel overflow-hidden">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2 border-b border-terminal-border text-data font-mono tabular-nums">
        <span className="font-bold text-terminal-text">
          {symbol} · {timeframe}
          {prefs.chartType === "heikin-ashi" && (
            <StatusPill tone="warn" className="ml-2">Heikin-Ashi — display transform only</StatusPill>
          )}
        </span>
        {legendCandle ? (
          <span className="text-terminal-secondary">
            {fmtIst(legendCandle.timeSec, true)} IST · O {formatNumber(legendCandle.open, 2)} H{" "}
            {formatNumber(legendCandle.high, 2)} L {formatNumber(legendCandle.low, 2)} C{" "}
            <span className={legendCandle.close >= legendCandle.open ? "text-profit font-semibold" : "text-loss font-semibold"}>
              {formatNumber(legendCandle.close, 2)}
              {changePct !== null ? ` (${changePct >= 0 ? "+" : ""}${changePct.toFixed(2)}%)` : ""}
            </span>{" "}
            Vol {formatNumber(legendCandle.volume, 0)}
          </span>
        ) : (
          <span className="text-terminal-muted">No candle data</span>
        )}
        {[...legendValues.entries()].map(([label, m]) => {
          const v = legendCandle ? m.get(legendCandle.timeSec) : undefined;
          return (
            <span key={label} className="text-terminal-muted">
              {label}{" "}
              <span className="text-terminal-text font-semibold">
                {v !== undefined ? formatNumber(v, label === "RSI" || label === "PCR" ? 2 : 2) : "—"}
              </span>
            </span>
          );
        })}
        {overlays?.ivp !== null && overlays?.ivp !== undefined && prefs.showOverlays && (
          <span className="text-terminal-muted">
            IVP <span className="text-terminal-text font-semibold">{formatNumber(overlays.ivp, 0)}</span>
          </span>
        )}
        {staleOverlay && (
          <StatusPill tone="warn">Overlays stale {Math.round((overlays!.stale_seconds ?? 0) / 60)}m</StatusPill>
        )}
        {props.loadingOlder && <StatusPill tone="info">Loading older candles…</StatusPill>}
        <span className="ml-auto flex items-center gap-2">
          {countdown !== null && (
            <span className="text-terminal-muted" aria-label={`Candle closes in ${formatCountdown(countdown)}`}>
              closes in <span className="text-terminal-text font-semibold">{formatCountdown(countdown)}</span>
            </span>
          )}
          <Button variant="outline" aria-expanded={showTable} aria-controls={tableId} onClick={() => setShowTable((v) => !v)}>
            {showTable ? "Hide data table" : "Show data table"}
          </Button>
        </span>
      </div>

      <div className="relative w-full" style={{ height }}>
        <div ref={containerRef} role="figure" aria-label={summary} className="w-full" style={{ height }} />
        {overlay && clean.length > 0 && (
          <svg
            className="absolute inset-0"
            width={overlay.width}
            height={height}
            aria-hidden="true"
            style={{ pointerEvents: "none" }}
          >
            {/* expiry expected-move + pin-zone shading */}
            {prefs.showOverlays && overlays?.expiry?.is_expiry_day && overlays.expiry.expected_move_band && (() => {
              const y1 = overlay.yForPrice(overlays.expiry!.expected_move_band![1]);
              const y2 = overlay.yForPrice(overlays.expiry!.expected_move_band![0]);
              if (y1 === null || y2 === null) return null;
              return (
                <g>
                  <rect x={0} y={Math.min(y1, y2)} width={overlay.width} height={Math.abs(y2 - y1)} fill="rgba(217,119,6,0.07)" />
                  <text x={6} y={Math.min(y1, y2) + 12} fontSize={10} fill={tokenColor("--warn-solid", "#d97706")}>
                    Expected move (expiry)
                  </text>
                </g>
              );
            })()}
            {prefs.showOverlays && overlays?.expiry?.is_expiry_day && overlays.expiry.pin_zone && (() => {
              const y1 = overlay.yForPrice(overlays.expiry!.pin_zone![1]);
              const y2 = overlay.yForPrice(overlays.expiry!.pin_zone![0]);
              if (y1 === null || y2 === null) return null;
              return (
                <g>
                  <rect x={0} y={Math.min(y1, y2)} width={overlay.width} height={Math.abs(y2 - y1)} fill="rgba(124,58,237,0.10)" />
                  <text x={6} y={Math.max(y1, y2) - 4} fontSize={10} fill={tokenColor("--violet-solid", "#7c3aed")}>
                    Pin zone
                  </text>
                </g>
              );
            })()}
            {/* event + expiry cutoff vertical markers */}
            {prefs.showEventMarkers &&
              [...(overlays?.event_markers ?? []), ...(overlays?.expiry?.is_expiry_day ? overlays.expiry.cutoff_markers : [])].map(
                (m, i) => {
                  const x = overlay.xForTime(m.time);
                  if (x === null || x < 0 || x > overlay.width) return null;
                  return (
                    <g key={`${m.time}-${i}`}>
                      <line x1={x} x2={x} y1={0} y2={overlay.paneHeight} stroke={tokenColor("--warn-solid", "#d97706")} strokeWidth={1} strokeDasharray="3 4" opacity={0.75} />
                      <text x={x + 3} y={12} fontSize={10} fill={tokenColor("--warn-solid", "#d97706")}>
                        {m.label}
                      </text>
                    </g>
                  );
                }
              )}
            {/* drawings */}
            {drawings.map((d) =>
              renderDrawing(
                d,
                dragState && d.id === dragState.id ? dragState.points : d.points,
                d.id !== undefined && d.id === selectedDrawingId
              )
            )}
            {draftPoints.length === 1 && (() => {
              const x = overlay.xForTime(draftPoints[0].time);
              const y = overlay.yForPrice(draftPoints[0].price);
              return x !== null && y !== null ? <circle cx={x} cy={y} r={4} fill={tokenColor("--warn-solid", "#d97706")} /> : null;
            })()}
            {/* ghost candle — translucent, dashed, labelled; never a real candle */}
            {ghostGeom && ghost && (() => {
              const targetSec = Math.floor(new Date(ghost.target_start).getTime() / 1000);
              const logical = Number.isFinite(targetSec) ? timeToLogicalIndex(timesSec, targetSec) : clean.length;
              const cx = logical !== null ? overlay.xForLogical(logical) : null;
              const yTop = overlay.yForPrice(ghostGeom.bodyTop);
              const yBottom = overlay.yForPrice(ghostGeom.bodyBottom);
              const yWickTop = overlay.yForPrice(ghostGeom.wickTop);
              const yWickBottom = overlay.yForPrice(ghostGeom.wickBottom);
              if (cx === null || yTop === null || yBottom === null || yWickTop === null || yWickBottom === null) return null;
              const colors = ghostColor(ghostGeom);
              const w = Math.max(4, overlay.barWidth * 0.7);
              return (
                <g>
                  <line x1={cx} x2={cx} y1={yWickTop} y2={yWickBottom} stroke={colors.stroke} strokeWidth={1.5} strokeDasharray="3 3" />
                  <rect
                    x={cx - w / 2}
                    y={Math.min(yTop, yBottom)}
                    width={w}
                    height={Math.max(2, Math.abs(yBottom - yTop))}
                    fill={colors.fill}
                    stroke={colors.stroke}
                    strokeWidth={1.5}
                    strokeDasharray="4 3"
                  />
                  <text x={cx} y={Math.min(yWickTop, yTop) - 6} fontSize={10} fontWeight={700} textAnchor="middle" fill={colors.stroke}>
                    PREDICTION
                  </text>
                </g>
              );
            })()}
          </svg>
        )}
        {/* drawing capture layer */}
        {drawingTool && !drawingsReadOnly && (
          <div
            className="absolute inset-0 cursor-crosshair"
            role="application"
            aria-label={
              drawingTool === "select"
                ? "Drawing edit layer. Drag a drawing endpoint to move it."
                : `Drawing layer. Click ${drawingTool === "hline" ? "once" : "two points"} on the price pane to place a ${drawingTool}.`
            }
            onPointerDown={(e) => {
              handlePointerDown(e);
              if (drawingTool !== "select") handleOverlayClick(e);
            }}
            onPointerMove={handlePointerMove}
            onPointerUp={handlePointerUp}
          />
        )}
        {clean.length === 0 && (
          <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center bg-terminal-panel/95 text-xs font-mono text-terminal-muted px-4 text-center">
            {candles.length === 0
              ? "No candle data loaded for the selected symbol and timeframe."
              : `Candle data unavailable — ${dropped} invalid row(s) were filtered out.`}
          </div>
        )}
      </div>

      {drawingsReadOnly && drawings.length > 0 && (
        <div className="px-3 py-1.5 text-data font-mono text-terminal-muted border-t border-terminal-border">
          Drawings are read-only on small screens — open on a larger screen to edit.
        </div>
      )}
      {dropped > 0 && clean.length > 0 && (
        <div className="px-3 py-1.5 text-data font-mono text-warn bg-warn-bg border-t border-warn-border">
          {dropped} invalid candle row(s) filtered (non-finite or duplicate timestamps).
        </div>
      )}

      {showTable && (
        <div id={tableId} className="border-t border-terminal-border overflow-x-auto max-h-72 overflow-y-auto">
          <Table caption={<>Most recent {tableRows.length} candles (IST), newest first. Full series: {clean.length} candles.</>}>
            <TableHead>
              <Tr>
                <Th scope="col" className="">Time (IST)</Th>
                <Th scope="col" className="">Open</Th>
                <Th scope="col" className="">High</Th>
                <Th scope="col" className="">Low</Th>
                <Th scope="col" className="">Close</Th>
                <Th scope="col" className="">Volume</Th>
              </Tr>
            </TableHead>
            <tbody className="divide-y divide-terminal-border">
              {tableRows.map((c) => (
                <Tr key={c.timeSec}>
                  <Th scope="row" className="font-medium text-terminal-secondary">{fmtIst(c.timeSec, true)}</Th>
                  <Td className="">{formatInr(c.open)}</Td>
                  <Td className="">{formatInr(c.high)}</Td>
                  <Td className="">{formatInr(c.low)}</Td>
                  <Td className={`py-1.5 font-semibold ${c.close >= c.open ? "text-profit" : "text-loss"}`}>
                    {formatInr(c.close)} {c.close >= c.open ? "▲" : "▼"}
                  </Td>
                  <Td className="">{formatNumber(c.volume, 0)}</Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        </div>
      )}
    </div>
  );
}
