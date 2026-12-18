"use client";

import React, { useEffect, useRef } from "react";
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

const toUnix = (iso: string): Time =>
  Math.floor(new Date(iso).getTime() / 1000) as unknown as Time;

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
  const lastOverlayKeyRef = useRef<string>("");
  const { theme } = useTerminal();

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const isDark = theme === "dark";

    const fmtIstTime = (unixSec: number, withDate: boolean) => {
      const d = new Date(unixSec * 1000);
      if (Number.isNaN(d.getTime())) return "";
      return new Intl.DateTimeFormat("en-IN", {
        timeZone: "Asia/Kolkata",
        hour12: false,
        ...(withDate ? { day: "2-digit", month: "short" } : {}),
        hour: "2-digit",
        minute: "2-digit",
      }).format(d);
    };

    const chart = createChart(container, {
      layout: {
        background: { type: ColorType.Solid, color: isDark ? "#0f172a" : "#ffffff" },
        textColor: isDark ? "#cbd5e1" : "#475569",
      },
      localization: {
        timeFormatter: (time: Time) =>
          typeof time === "number" ? `${fmtIstTime(time, true)} IST` : String(time),
      },
      grid: {
        vertLines: { color: isDark ? "#1e293b" : "#eef2f7" },
        horzLines: { color: isDark ? "#1e293b" : "#eef2f7" },
      },
      crosshair: {
        vertLine: {
          color: isDark ? "#64748b" : "#94a3b8",
          labelBackgroundColor: isDark ? "#1e293b" : "#0f172a",
        },
        horzLine: {
          color: isDark ? "#64748b" : "#94a3b8",
          labelBackgroundColor: isDark ? "#1e293b" : "#0f172a",
        },
      },
      width: container.clientWidth,
      height,
      timeScale: {
        timeVisible: true,
        secondsVisible: false,
        borderColor: isDark ? "#334155" : "#dce3ec",
        tickMarkFormatter: (time: Time, tickMarkType: TickMarkType) => {
          if (typeof time !== "number") return String(time);
          const showDate =
            tickMarkType === TickMarkType.DayOfMonth ||
            tickMarkType === TickMarkType.Month ||
            tickMarkType === TickMarkType.Year;
          return fmtIstTime(time, showDate);
        },
      },
      rightPriceScale: {
        borderColor: isDark ? "#334155" : "#dce3ec",
      },
    });

    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: "#059669",
      downColor: "#e11d48",
      borderVisible: false,
      wickUpColor: "#059669",
      wickDownColor: "#e11d48",
    });

    const volumeSeries = chart.addSeries(HistogramSeries, {
      color: "#cbd5e1",
      priceFormat: { type: "volume" },
      priceScaleId: "",
    });
    volumeSeries.priceScale().applyOptions({
      scaleMargins: { top: 0.82, bottom: 0 },
    });

    const ema9Series = chart.addSeries(LineSeries, { color: "#0284c7", lineWidth: 2, title: "EMA 9" });
    const ema20Series = chart.addSeries(LineSeries, { color: "#d97706", lineWidth: 2, title: "EMA 20" });
    const vwapSeries = chart.addSeries(LineSeries, { color: "#7c3aed", lineWidth: 2, title: "VWAP" });

    chartRef.current = chart;
    candleSeriesRef.current = candleSeries;
    volumeSeriesRef.current = volumeSeries;
    ema9SeriesRef.current = ema9Series;
    ema20SeriesRef.current = ema20Series;
    vwapSeriesRef.current = vwapSeries;
    baseKeyRef.current = "";
    lastCountRef.current = 0;
    lastOverlayKeyRef.current = "";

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

    const sorted = [...candles].sort(
      (a, b) => new Date(a.candle_ts_utc).getTime() - new Date(b.candle_ts_utc).getTime()
    );
    const firstTs = sorted[0]?.candle_ts_utc ?? "";
    const secondTs = sorted[1]?.candle_ts_utc ?? "";
    const nextBaseKey = `${firstTs}|${secondTs}`;

    if (sorted.length === 0) {
      candleSeries.setData([]);
      volumeSeries.setData([]);
      baseKeyRef.current = "";
      lastCountRef.current = 0;
      return;
    }

    const canIncrementalUpdate =
      baseKeyRef.current === nextBaseKey &&
      lastCountRef.current > 0 &&
      (sorted.length === lastCountRef.current || sorted.length === lastCountRef.current + 1);

    if (canIncrementalUpdate) {
      const latest = sorted[sorted.length - 1];
      const latestTime = toUnix(latest.candle_ts_utc);
      candleSeries.update({
        time: latestTime,
        open: Number(latest.open_price),
        high: Number(latest.high_price),
        low: Number(latest.low_price),
        close: Number(latest.close_price),
      });
      volumeSeries.update({
        time: latestTime,
        value: latest.volume,
        color:
          Number(latest.close_price) >= Number(latest.open_price)
            ? "rgba(5, 150, 105, 0.22)"
            : "rgba(225, 29, 72, 0.22)",
      });
      lastCountRef.current = sorted.length;
    } else {
      candleSeries.setData(
        sorted.map((c) => ({
          time: toUnix(c.candle_ts_utc),
          open: Number(c.open_price),
          high: Number(c.high_price),
          low: Number(c.low_price),
          close: Number(c.close_price),
        }))
      );
      volumeSeries.setData(
        sorted.map((c) => ({
          time: toUnix(c.candle_ts_utc),
          value: c.volume,
          color:
            Number(c.close_price) >= Number(c.open_price)
              ? "rgba(5, 150, 105, 0.22)"
              : "rgba(225, 29, 72, 0.22)",
        }))
      );
      baseKeyRef.current = nextBaseKey;
      lastCountRef.current = sorted.length;
      chart.timeScale().fitContent();
    }
  }, [candles]);

  useEffect(() => {
    const overlayKey = `${ema9.length}:${ema9[ema9.length - 1]?.time ?? ""}:${ema9[ema9.length - 1]?.value ?? ""}|${ema20.length}:${vwap.length}`;
    if (overlayKey === lastOverlayKeyRef.current) return;
    lastOverlayKeyRef.current = overlayKey;

    ema9SeriesRef.current?.setData(ema9.map((p) => ({ time: toUnix(p.time), value: p.value })));
    ema20SeriesRef.current?.setData(ema20.map((p) => ({ time: toUnix(p.time), value: p.value })));
    vwapSeriesRef.current?.setData(vwap.map((p) => ({ time: toUnix(p.time), value: p.value })));
  }, [ema9, ema20, vwap]);

  useEffect(() => {
    const series = candleSeriesRef.current;
    if (!series) return;
    for (const existing of priceLineRefs.current) {
      try {
        series.removePriceLine(existing);
      } catch {
        // Ignore stale line refs if chart recreated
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
  }, [priceLines, candles]);

  return (
    <div className="relative w-full rounded-lg border border-terminal-border bg-terminal-panel overflow-hidden">
      <div ref={containerRef} className="w-full" style={{ minHeight: height }} />
      {candles.length === 0 && (
        <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center bg-terminal-panel/95 text-xs font-mono text-terminal-muted">
          No candle data loaded for the selected symbol and timeframe.
        </div>
      )}
    </div>
  );
}
