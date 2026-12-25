"use client";

import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import {
  CandlestickSeries,
  ColorType,
  HistogramSeries,
  LineSeries,
  TickMarkType,
  createChart,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type Time,
} from "lightweight-charts";
import { useTerminal } from "@/components/common/TerminalProvider";

/** Read a semantic token (globals.css) as an rgb() string for canvas charts. */
export function tokenColor(name: string, fallback: string): string {
  if (typeof window === "undefined") return fallback;
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v ? `rgb(${v})` : fallback;
}
import { formatInr, formatNumber } from "@/lib/format";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import { Button } from "@/components/common/ui";

export interface CandlePoint {
  candle_ts_utc: string;
  open_price: string | number;
  high_price: string | number;
  low_price: string | number;
  close_price: string | number;
  volume: number;
}

export interface OverlayLinePoint {
  time: string;
  value: number;
}

export interface ChartPriceLine {
  price: number;
  color: string;
  title: string;
  lineStyle?: number;
}

interface CleanCandle {
  timeSec: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

const toUnixSec = (iso: string): number => Math.floor(new Date(iso).getTime() / 1000);

/**
 * Clean raw candles for lightweight-charts (L2): drop rows with non-finite
 * OHLC or unparseable timestamps, normalise high/low around open/close,
 * dedupe identical timestamps keeping the LAST row, sort ascending.
 * lightweight-charts throws on duplicate or out-of-order times.
 */
function cleanCandles(candles: CandlePoint[]): { clean: CleanCandle[]; dropped: number } {
  const byTime = new Map<number, CleanCandle>();
  let dropped = 0;
  for (const c of candles) {
    const timeSec = toUnixSec(c.candle_ts_utc);
    const open = Number(c.open_price);
    const high = Number(c.high_price);
    const low = Number(c.low_price);
    const close = Number(c.close_price);
    const volume = Number(c.volume);
    if (
      !Number.isFinite(timeSec) ||
      timeSec <= 0 ||
      ![open, high, low, close].every(Number.isFinite)
    ) {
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

function cleanOverlay(points: OverlayLinePoint[]): Array<{ time: Time; value: number }> {
  const byTime = new Map<number, number>();
  for (const p of points) {
    const timeSec = toUnixSec(p.time);
    if (!Number.isFinite(timeSec) || timeSec <= 0 || !Number.isFinite(p.value)) continue;
    byTime.set(timeSec, p.value);
  }
  return [...byTime.entries()]
    .sort((a, b) => a[0] - b[0])
    .map(([timeSec, value]) => ({ time: timeSec as unknown as Time, value }));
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

export function CandlestickChart({
  candles,
  ema9 = [],
  ema20 = [],
  vwap = [],
  priceLines = [],
  height = 400,
}: {
  candles: CandlePoint[];
  ema9?: OverlayLinePoint[];
  ema20?: OverlayLinePoint[];
  vwap?: OverlayLinePoint[];
  priceLines?: ChartPriceLine[];
  height?: number;
}) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const volumeSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);
  const ema9SeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const ema20SeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const vwapSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const priceLineRefs = useRef<IPriceLine[]>([]);
  const baseKeyRef = useRef<string>("");
  const lastCountRef = useRef<number>(0);
  const [chartEpoch, setChartEpoch] = useState(0);
  const [showTable, setShowTable] = useState(false);
  const tableId = useId();


  const { theme } = useTerminal();

  const { clean, dropped } = useMemo(() => cleanCandles(candles), [candles]);
  const cleanEma9 = useMemo(() => cleanOverlay(ema9), [ema9]);
  const cleanEma20 = useMemo(() => cleanOverlay(ema20), [ema20]);
  const cleanVwap = useMemo(() => cleanOverlay(vwap), [vwap]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const isDark = theme === "dark";

    const chart = createChart(container, {
      layout: {
        background: { type: ColorType.Solid, color: tokenColor("--terminal-panel", isDark ? "#0f172a" : "#ffffff") },
        textColor: tokenColor("--terminal-secondary", isDark ? "#cbd5e1" : "#475569"),
      },
      localization: {
        timeFormatter: (time: Time) =>
          typeof time === "number" ? `${fmtIst(time, true)} IST` : String(time),
      },
      grid: {
        vertLines: { color: tokenColor("--terminal-surface", isDark ? "#1e293b" : "#eef2f7") },
        horzLines: { color: tokenColor("--terminal-surface", isDark ? "#1e293b" : "#eef2f7") },
      },
      crosshair: {
        vertLine: {
          color: tokenColor("--terminal-muted", isDark ? "#64748b" : "#94a3b8"),
          labelBackgroundColor: tokenColor("--terminal-text", isDark ? "#1e293b" : "#0f172a"),
        },
        horzLine: {
          color: tokenColor("--terminal-muted", isDark ? "#64748b" : "#94a3b8"),
          labelBackgroundColor: tokenColor("--terminal-text", isDark ? "#1e293b" : "#0f172a"),
        },
      },
      width: container.clientWidth,
      height,
      timeScale: {
        timeVisible: true,
        secondsVisible: false,
        borderColor: tokenColor("--terminal-border", isDark ? "#334155" : "#dce3ec"),
        tickMarkFormatter: (time: Time, tickMarkType: TickMarkType) => {
          if (typeof time !== "number") return String(time);
          const showDate =
            tickMarkType === TickMarkType.DayOfMonth ||
            tickMarkType === TickMarkType.Month ||
            tickMarkType === TickMarkType.Year;
          return fmtIst(time, showDate);
        },
      },
      rightPriceScale: {
        borderColor: tokenColor("--terminal-border", isDark ? "#334155" : "#dce3ec"),
      },
    });

    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: tokenColor("--profit-solid", "#059669"),
      downColor: tokenColor("--loss-solid", "#e11d48"),
      borderVisible: false,
      wickUpColor: tokenColor("--profit-solid", "#059669"),
      wickDownColor: tokenColor("--loss-solid", "#e11d48"),
    });

    const volumeSeries = chart.addSeries(HistogramSeries, {
      color: tokenColor("--terminal-border-strong", "#cbd5e1"),
      priceFormat: { type: "volume" },
      priceScaleId: "",
    });
    volumeSeries.priceScale().applyOptions({
      scaleMargins: { top: 0.82, bottom: 0 },
    });

    const ema9Series = chart.addSeries(LineSeries, { color: tokenColor("--info-solid", "#0284c7"), lineWidth: 2, title: "EMA 9" });
    const ema20Series = chart.addSeries(LineSeries, { color: tokenColor("--warn-solid", "#d97706"), lineWidth: 2, title: "EMA 20" });
    const vwapSeries = chart.addSeries(LineSeries, { color: tokenColor("--violet-solid", "#7c3aed"), lineWidth: 2, title: "VWAP" });

    chartRef.current = chart;
    candleSeriesRef.current = candleSeries;
    volumeSeriesRef.current = volumeSeries;
    ema9SeriesRef.current = ema9Series;
    ema20SeriesRef.current = ema20Series;
    vwapSeriesRef.current = vwapSeries;
    baseKeyRef.current = "";
    lastCountRef.current = 0;
    setChartEpoch((n) => n + 1);

    const resizeObserver = new ResizeObserver((entries) => {
      for (const entry of entries) {
        if (entry.contentRect.width > 0) {
          chart.applyOptions({ width: Math.floor(entry.contentRect.width) });
        }
      }
    });
    resizeObserver.observe(container);

    return () => {
      resizeObserver.disconnect();
      priceLineRefs.current = [];
      chartRef.current = null;
      candleSeriesRef.current = null;
      volumeSeriesRef.current = null;
      ema9SeriesRef.current = null;
      ema20SeriesRef.current = null;
      vwapSeriesRef.current = null;
      chart.remove();
    };
  }, [height, theme]);

  useEffect(() => {
    const chart = chartRef.current;
    const candleSeries = candleSeriesRef.current;
    const volumeSeries = volumeSeriesRef.current;
    if (!chart || !candleSeries || !volumeSeries) return;

    const nextBaseKey = `${clean[0]?.timeSec ?? ""}|${clean[1]?.timeSec ?? ""}`;

    if (clean.length === 0) {
      candleSeries.setData([]);
      volumeSeries.setData([]);
      baseKeyRef.current = "";
      lastCountRef.current = 0;
      return;
    }

    const canIncrementalUpdate =
      baseKeyRef.current === nextBaseKey &&
      lastCountRef.current > 0 &&
      (clean.length === lastCountRef.current || clean.length === lastCountRef.current + 1);

    if (canIncrementalUpdate) {
      const latest = clean[clean.length - 1];
      candleSeries.update({
        time: latest.timeSec as unknown as Time,
        open: latest.open,
        high: latest.high,
        low: latest.low,
        close: latest.close,
      });
      volumeSeries.update({
        time: latest.timeSec as unknown as Time,
        value: latest.volume,
        color: latest.close >= latest.open ? "rgba(5, 150, 105, 0.22)" : "rgba(225, 29, 72, 0.22)",
      });
      lastCountRef.current = clean.length;
    } else {
      candleSeries.setData(
        clean.map((c) => ({
          time: c.timeSec as unknown as Time,
          open: c.open,
          high: c.high,
          low: c.low,
          close: c.close,
        }))
      );
      volumeSeries.setData(
        clean.map((c) => ({
          time: c.timeSec as unknown as Time,
          value: c.volume,
          color: c.close >= c.open ? "rgba(5, 150, 105, 0.22)" : "rgba(225, 29, 72, 0.22)",
        }))
      );
      baseKeyRef.current = nextBaseKey;
      lastCountRef.current = clean.length;
      chart.timeScale().fitContent();
    }
  }, [clean, chartEpoch]);

  useEffect(() => {
    ema9SeriesRef.current?.setData(cleanEma9);
    ema20SeriesRef.current?.setData(cleanEma20);
    vwapSeriesRef.current?.setData(cleanVwap);
  }, [cleanEma9, cleanEma20, cleanVwap, chartEpoch]);

  // Price lines depend only on the priceLines prop (and chart recreation),
  // never on candle ticks (L2).
  useEffect(() => {
    const series = candleSeriesRef.current;
    if (!series) return;
    for (const existing of priceLineRefs.current) {
      try {
        series.removePriceLine(existing);
      } catch {
        // Chart was recreated; stale refs are expected here.
      }
    }
    priceLineRefs.current = [];
    for (const pl of priceLines) {
      if (!Number.isFinite(pl.price) || pl.price <= 0) continue;
      const line = series.createPriceLine({
        price: pl.price,
        color: pl.color,
        lineWidth: 1,
        lineStyle: pl.lineStyle ?? 2,
        axisLabelVisible: true,
        title: pl.title,
      });
      priceLineRefs.current.push(line);
    }
  }, [priceLines, chartEpoch]);

  const last = clean[clean.length - 1];
  const first = clean[0];
  const periodHigh = clean.length > 0 ? Math.max(...clean.map((c) => c.high)) : null;
  const periodLow = clean.length > 0 ? Math.min(...clean.map((c) => c.low)) : null;
  const summary =
    clean.length === 0
      ? "Candlestick chart. No candle data loaded."
      : `Candlestick chart with ${clean.length} candles from ${fmtIst(first.timeSec, true)} to ${fmtIst(last.timeSec, true)} IST. ` +
        `Last close ${formatInr(last.close)} (${last.close >= last.open ? "up" : "down"} versus its open). ` +
        `Period high ${formatInr(periodHigh)}, period low ${formatInr(periodLow)}. ` +
        `Overlays: EMA 9, EMA 20, VWAP, volume.` +
        (priceLines.length > 0
          ? ` Price lines: ${priceLines.map((p) => `${p.title} at ${formatInr(p.price)}`).join(", ")}.`
          : "");

  const legend: Array<{ label: string; color: string; value: string | null }> = [
    { label: "EMA 9", color: tokenColor("--info-solid", "#0284c7"), value: cleanEma9.length ? formatInr(cleanEma9[cleanEma9.length - 1].value) : null },
    { label: "EMA 20", color: tokenColor("--warn-solid", "#d97706"), value: cleanEma20.length ? formatInr(cleanEma20[cleanEma20.length - 1].value) : null },
    { label: "VWAP", color: tokenColor("--violet-solid", "#7c3aed"), value: cleanVwap.length ? formatInr(cleanVwap[cleanVwap.length - 1].value) : null },
    { label: "Volume", color: tokenColor("--terminal-muted", "#94a3b8"), value: last ? formatNumber(last.volume, 0) : null },
  ];

  const tableRows = clean.slice(-30).reverse();

  return (
    <div className="w-full rounded-lg border border-terminal-border bg-terminal-panel overflow-hidden">
      <div className="flex flex-wrap items-center gap-1.5 px-3 py-2 border-b border-terminal-border">
        <span className="text-data font-mono font-semibold text-terminal-muted mr-1">LEGEND</span>
        {legend.map((item) => (
          <span
            key={item.label}
            className="inline-flex items-center gap-1.5 rounded border border-terminal-border bg-terminal-bg px-2 py-0.5 text-data font-mono text-terminal-secondary tabular-nums"
          >
            <span
              aria-hidden="true"
              className="inline-block w-2.5 h-2.5 rounded-sm"
              style={{ backgroundColor: item.color }}
            />
            {item.label}
            {item.value !== null && <span className="text-terminal-text font-semibold">{item.value}</span>}
          </span>
        ))}
        {priceLines
          .filter((p) => Number.isFinite(p.price) && p.price > 0)
          .map((p) => (
            <span
              key={`${p.title}-${p.price}`}
              className="inline-flex items-center gap-1.5 rounded border border-terminal-border bg-terminal-bg px-2 py-0.5 text-data font-mono text-terminal-secondary tabular-nums"
            >
              <span
                aria-hidden="true"
                className="inline-block w-3 border-t-2 border-dashed"
                style={{ borderColor: p.color }}
              />
              {p.title} {formatInr(p.price)}
            </span>
          ))}
        <Button variant="outline" className="ml-auto" aria-expanded={showTable} aria-controls={tableId} onClick={() => setShowTable((v) => !v)}>
          {showTable ? "Hide data table" : "Show data table"}
        </Button>
      </div>

      <div className="relative w-full">
        <div
          ref={containerRef}
          role="figure"
          aria-label={summary}
          className="w-full"
          style={{ minHeight: height }}
        />
        {clean.length === 0 && (
          <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center bg-terminal-panel/95 text-xs font-mono text-terminal-muted px-4 text-center">
            {candles.length === 0
              ? "No candle data loaded for the selected symbol and timeframe."
              : `Candle data unavailable — ${dropped} invalid row(s) were filtered out.`}
          </div>
        )}
      </div>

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
                  <Th scope="row" className="font-medium text-terminal-secondary">
                    {fmtIst(c.timeSec, true)}
                  </Th>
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
