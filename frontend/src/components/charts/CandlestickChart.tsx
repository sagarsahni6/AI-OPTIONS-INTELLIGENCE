"use client";

import React, { useEffect, useRef } from "react";
import {
  CandlestickSeries,
  ColorType,
  HistogramSeries,
  LineSeries,
  createChart,
  type Time,
} from "lightweight-charts";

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

export function CandlestickChart({
  candles,
  ema9 = [],
  ema20 = [],
  vwap = [],
  height = 400,
}: {
  candles: CandlePoint[];
  ema9?: OverlayLinePoint[];
  ema20?: OverlayLinePoint[];
  vwap?: OverlayLinePoint[];
  height?: number;
}) {
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;

    const chart = createChart(container, {
      layout: {
        background: { type: ColorType.Solid, color: "#0d121b" },
        textColor: "#94a3b8",
      },
      grid: {
        vertLines: { color: "#1a2333" },
        horzLines: { color: "#1a2333" },
      },
      width: container.clientWidth,
      height,
      timeScale: {
        timeVisible: true,
        secondsVisible: false,
        borderColor: "#1e293b",
      },
      rightPriceScale: {
        borderColor: "#1e293b",
      },
    });

    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: "#10b981",
      downColor: "#f43f5e",
      borderVisible: false,
      wickUpColor: "#10b981",
      wickDownColor: "#f43f5e",
    });

    const volumeSeries = chart.addSeries(HistogramSeries, {
      color: "#334155",
      priceFormat: { type: "volume" },
      priceScaleId: "",
    });
    volumeSeries.priceScale().applyOptions({
      scaleMargins: { top: 0.82, bottom: 0 },
    });

    const toUnix = (iso: string): Time =>
      Math.floor(new Date(iso).getTime() / 1000) as unknown as Time;

    const sorted = [...candles].sort(
      (a, b) => new Date(a.candle_ts_utc).getTime() - new Date(b.candle_ts_utc).getTime()
    );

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
            ? "rgba(16, 185, 129, 0.3)"
            : "rgba(244, 63, 94, 0.3)",
      }))
    );

    if (ema9.length > 0) {
      const s = chart.addSeries(LineSeries, { color: "#38bdf8", lineWidth: 1, title: "EMA 9" });
      s.setData(ema9.map((p) => ({ time: toUnix(p.time), value: p.value })));
    }
    if (ema20.length > 0) {
      const s = chart.addSeries(LineSeries, { color: "#f59e0b", lineWidth: 1, title: "EMA 20" });
      s.setData(ema20.map((p) => ({ time: toUnix(p.time), value: p.value })));
    }
    if (vwap.length > 0) {
      const s = chart.addSeries(LineSeries, { color: "#c084fc", lineWidth: 1, title: "VWAP" });
      s.setData(vwap.map((p) => ({ time: toUnix(p.time), value: p.value })));
    }

    chart.timeScale().fitContent();

    const onResize = () => {
      if (containerRef.current) {
        chart.applyOptions({ width: containerRef.current.clientWidth });
      }
    };
    window.addEventListener("resize", onResize);

    return () => {
      window.removeEventListener("resize", onResize);
      chart.remove();
    };
  }, [candles, ema9, ema20, vwap, height]);

  return <div ref={containerRef} className="w-full rounded-lg overflow-hidden" />;
}
