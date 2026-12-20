"use client";

/**
 * GexProfileChart: hand-rolled SVG dealer gamma-exposure profile.
 *
 * Per strike, call GEX (≥ 0, dealer long calls) bars rise above the zero
 * line and put GEX (≤ 0, dealer short puts) bars fall below it; a marker
 * shows net GEX. Spot, gamma-flip, OI-wall and max-pain levels are
 * vertical reference lines with text labels. Meaning is never
 * colour-only: the page renders the same numbers in a data table and
 * stat cards, and the SVG carries a text summary for assistive tech.
 *
 * Geometry is computed by pure exported functions (gexChartGeometry,
 * cumulativeGeometry) so it can be unit-tested without rendering.
 */
import React, { memo, useEffect, useMemo, useRef, useState } from "react";
import { niceTicks } from "@/components/charts/PayoffChart";
import { formatNumber } from "@/lib/format";
import type { GexStrikeBar } from "@/components/tools/gexData";

export interface GexMarker {
  value: number | null;
  label: string;
  kind: "spot" | "flip" | "wall" | "maxpain";
}

export interface GexBarRect {
  strike: number;
  call: { x: number; y: number; width: number; height: number } | null;
  put: { x: number; y: number; width: number; height: number } | null;
  netY: number | null;
  centerX: number;
}

export interface GexChartGeometry {
  lo: number;
  hi: number;
  yMax: number;
  zeroY: number;
  plotW: number;
  plotH: number;
  padL: number;
  padT: number;
  bars: GexBarRect[];
  markers: Array<{ x: number; label: string; kind: GexMarker["kind"]; value: number }>;
  yTicks: number[];
  xTicks: number[];
}

export interface ChartDims {
  width: number;
  height: number;
  padL?: number;
  padR?: number;
  padT?: number;
  padB?: number;
}

/** X position for a level inside [lo, hi]; null when outside the charted range. */
export function markerX(
  value: number | null,
  lo: number,
  hi: number,
  padL: number,
  plotW: number
): number | null {
  if (value === null || !Number.isFinite(value) || hi <= lo) return null;
  if (value < lo || value > hi) return null;
  return padL + ((value - lo) / (hi - lo)) * plotW;
}

/**
 * Diverging-bar geometry. Returns null when there is nothing honest to
 * draw (no strikes, or every GEX value is zero/missing) so the page can
 * show its empty state instead of a flat fake chart.
 */
export function gexChartGeometry(
  bars: GexStrikeBar[],
  markers: GexMarker[],
  dims: ChartDims
): GexChartGeometry | null {
  const usable = bars.filter((b) => Number.isFinite(b.strike) && b.strike > 0);
  if (usable.length === 0) return null;
  const maxAbs = Math.max(
    0,
    ...usable.flatMap((b) => [Math.abs(b.callGexCr ?? 0), Math.abs(b.putGexCr ?? 0), Math.abs(b.netGexCr ?? 0)])
  );
  if (!(maxAbs > 0)) return null;

  const padL = dims.padL ?? 52;
  const padR = dims.padR ?? 10;
  const padT = dims.padT ?? 26;
  const padB = dims.padB ?? 22;
  const plotW = dims.width - padL - padR;
  const plotH = dims.height - padT - padB;
  if (plotW <= 0 || plotH <= 0) return null;

  const strikes = usable.map((b) => b.strike);
  const minStrike = Math.min(...strikes);
  const maxStrike = Math.max(...strikes);
  const sorted = [...new Set(strikes)].sort((a, b) => a - b);
  const gaps = sorted.slice(1).map((s, i) => s - sorted[i]).filter((g) => g > 0);
  const step = gaps.length > 0 ? Math.min(...gaps) : Math.max(minStrike * 0.01, 1);
  const lo = minStrike - step / 2;
  const hi = maxStrike + step / 2;

  const yMax = maxAbs * 1.15;
  const zeroY = padT + plotH / 2;
  const toX = (s: number) => padL + ((s - lo) / (hi - lo)) * plotW;
  const toY = (v: number) => zeroY - (v / yMax) * (plotH / 2);
  const barWidth = Math.max(1, Math.min(18, (plotW / usable.length) * 0.7));

  const rects: GexBarRect[] = usable.map((b) => {
    const centerX = toX(b.strike);
    const x = centerX - barWidth / 2;
    const call =
      b.callGexCr !== null && b.callGexCr > 0
        ? { x, y: toY(b.callGexCr), width: barWidth, height: zeroY - toY(b.callGexCr) }
        : null;
    const put =
      b.putGexCr !== null && b.putGexCr < 0
        ? { x, y: zeroY, width: barWidth, height: toY(b.putGexCr) - zeroY }
        : null;
    return {
      strike: b.strike,
      call,
      put,
      netY: b.netGexCr !== null ? toY(b.netGexCr) : null,
      centerX,
    };
  });

  const markerGeoms = markers
    .map((m) => {
      const x = markerX(m.value, lo, hi, padL, plotW);
      return x === null || m.value === null ? null : { x, label: m.label, kind: m.kind, value: m.value };
    })
    .filter((m): m is { x: number; label: string; kind: GexMarker["kind"]; value: number } => m !== null);

  return {
    lo,
    hi,
    yMax,
    zeroY,
    plotW,
    plotH,
    padL,
    padT,
    bars: rects,
    markers: markerGeoms,
    yTicks: niceTicks(-yMax, yMax, 5),
    xTicks: niceTicks(lo, hi, 5),
  };
}

export interface CumulativeGeometry {
  pointsAttr: string;
  zeroY: number;
  lo: number;
  hi: number;
  yMin: number;
  yMax: number;
  spotX: number | null;
  flipX: number | null;
  padL: number;
  padT: number;
  plotW: number;
  plotH: number;
  yTicks: number[];
  xTicks: number[];
}

/** Polyline geometry for the spot-swept cumulative gamma profile G(S). */
export function cumulativeGeometry(
  points: Array<{ spot: number; gexCr: number }>,
  spot: number | null,
  flip: number | null,
  dims: ChartDims
): CumulativeGeometry | null {
  const usable = points.filter((p) => Number.isFinite(p.spot) && Number.isFinite(p.gexCr));
  if (usable.length < 2) return null;
  const padL = dims.padL ?? 52;
  const padR = dims.padR ?? 10;
  const padT = dims.padT ?? 14;
  const padB = dims.padB ?? 22;
  const plotW = dims.width - padL - padR;
  const plotH = dims.height - padT - padB;
  if (plotW <= 0 || plotH <= 0) return null;

  const lo = Math.min(...usable.map((p) => p.spot));
  const hi = Math.max(...usable.map((p) => p.spot));
  if (hi <= lo) return null;
  const rawMin = Math.min(0, ...usable.map((p) => p.gexCr));
  const rawMax = Math.max(0, ...usable.map((p) => p.gexCr));
  const pad = Math.max(1e-9, (rawMax - rawMin) * 0.12);
  const yMin = rawMin - pad;
  const yMax = rawMax + pad;
  const toX = (s: number) => padL + ((s - lo) / (hi - lo)) * plotW;
  const toY = (v: number) => padT + (1 - (v - yMin) / (yMax - yMin)) * plotH;

  return {
    pointsAttr: usable.map((p) => `${toX(p.spot).toFixed(1)},${toY(p.gexCr).toFixed(1)}`).join(" "),
    zeroY: toY(0),
    lo,
    hi,
    yMin,
    yMax,
    spotX: markerX(spot, lo, hi, padL, plotW),
    flipX: markerX(flip, lo, hi, padL, plotW),
    padL,
    padT,
    plotW,
    plotH,
    yTicks: niceTicks(yMin, yMax, 4),
    xTicks: niceTicks(lo, hi, 5),
  };
}

const MARKER_STYLES: Record<GexMarker["kind"], { line: string; text: string; dash?: string }> = {
  spot: { line: "stroke-info", text: "fill-info", dash: "2" },
  flip: { line: "stroke-warn", text: "fill-warn", dash: "4 2" },
  wall: { line: "stroke-terminal-muted", text: "fill-terminal-muted", dash: "1 3" },
  maxpain: { line: "stroke-violet", text: "fill-violet", dash: "6 3" },
};

function useWrapWidth(initial = 640): [React.RefObject<HTMLDivElement | null>, number] {
  const ref = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(initial);
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver((entries) => {
      const wdt = entries[0]?.contentRect.width;
      if (wdt && wdt > 0) setWidth(wdt);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, width];
}

export const GexProfileChart = memo(function GexProfileChart({
  bars,
  markers,
  height = 260,
}: {
  bars: GexStrikeBar[];
  markers: GexMarker[];
  height?: number;
}) {
  const [wrapRef, wrapWidth] = useWrapWidth();
  const w = 640;
  const geometry = useMemo(
    () => gexChartGeometry(bars, markers, { width: w, height }),
    [bars, markers, height]
  );

  if (!geometry) return null;

  const { zeroY, padL, padT, plotW, plotH } = geometry;
  const scale = wrapWidth / w;
  const axisFont = Math.min(15, Math.max(8.5, 10 / Math.max(scale, 0.2)));
  const toY = (v: number) => zeroY - (v / geometry.yMax) * (plotH / 2);
  const toX = (s: number) => padL + ((s - geometry.lo) / (geometry.hi - geometry.lo)) * plotW;

  const summary = [
    `Dealer gamma exposure by strike from ${formatNumber(geometry.lo, 0)} to ${formatNumber(geometry.hi, 0)}, in crore rupees per one percent move.`,
    "Call GEX bars above the zero line, put GEX bars below it, diamonds mark net GEX.",
    ...geometry.markers.map((m) => `${m.label} at ${formatNumber(m.value, 0)}.`),
  ].join(" ");

  return (
    <div ref={wrapRef} className="rounded-md border border-terminal-border bg-terminal-bg p-2 space-y-1">
      <div className="flex flex-wrap items-center justify-between gap-2 text-data font-mono text-terminal-muted tabular-nums">
        <span>GEX BY STRIKE (₹ CR / 1% MOVE)</span>
        <span>
          <span className="text-profit">■ CE GEX (above zero)</span>{" "}
          <span className="text-loss">■ PE GEX (below zero)</span>{" "}
          <span className="text-violet">◆ Net GEX</span>
        </span>
      </div>
      <svg
        role="img"
        aria-label={summary}
        viewBox={`0 0 ${w} ${height}`}
        className="w-full select-none"
        style={{ height }}
      >
        <desc>{summary}</desc>
        {geometry.yTicks.map((t) => (
          <g key={`y-${t}`}>
            <line
              x1={padL}
              y1={toY(t)}
              x2={padL + plotW}
              y2={toY(t)}
              className="stroke-terminal-border"
              strokeWidth={0.75}
            />
            <text
              x={padL - 4}
              y={toY(t) + 3}
              textAnchor="end"
              fontSize={axisFont}
              className="fill-terminal-muted font-mono"
            >
              {formatNumber(t, 0)}
            </text>
          </g>
        ))}
        {geometry.xTicks.map((t) => (
          <text
            key={`x-${t}`}
            x={toX(t)}
            y={height - 6}
            textAnchor="middle"
            fontSize={axisFont}
            className="fill-terminal-muted font-mono"
          >
            {formatNumber(t, 0)}
          </text>
        ))}
        {geometry.bars.map((b) => (
          <g key={b.strike}>
            {b.call && (
              <rect
                x={b.call.x}
                y={b.call.y}
                width={b.call.width}
                height={b.call.height}
                className="fill-profit/70"
              />
            )}
            {b.put && (
              <rect
                x={b.put.x}
                y={b.put.y}
                width={b.put.width}
                height={b.put.height}
                className="fill-loss/70"
              />
            )}
            {b.netY !== null && (
              <path
                d={`M ${b.centerX} ${b.netY - 3.5} L ${b.centerX + 3.5} ${b.netY} L ${b.centerX} ${b.netY + 3.5} L ${b.centerX - 3.5} ${b.netY} Z`}
                className="fill-violet stroke-terminal-panel"
                strokeWidth={0.75}
              />
            )}
          </g>
        ))}
        <line x1={padL} y1={zeroY} x2={padL + plotW} y2={zeroY} className="stroke-terminal-muted" strokeWidth={1.25} />
        <text x={padL + plotW} y={zeroY - 3} textAnchor="end" fontSize={axisFont} className="fill-terminal-muted font-mono">
          0
        </text>
        {geometry.markers.map((m, i) => {
          const style = MARKER_STYLES[m.kind];
          return (
            <g key={`${m.kind}-${m.label}`}>
              <line
                x1={m.x}
                y1={padT}
                x2={m.x}
                y2={padT + plotH}
                className={style.line}
                strokeDasharray={style.dash}
                strokeWidth={1.25}
              />
              <text
                x={m.x}
                y={padT - 6 - (i % 2) * 9}
                textAnchor="middle"
                fontSize={axisFont}
                className={`${style.text} font-mono font-semibold`}
              >
                {m.label} {formatNumber(m.value, 0)}
              </text>
            </g>
          );
        })}
      </svg>
    </div>
  );
});

export const CumulativeGammaChart = memo(function CumulativeGammaChart({
  points,
  spot,
  flip,
  height = 150,
}: {
  points: Array<{ spot: number; gexCr: number }>;
  spot: number | null;
  flip: number | null;
  height?: number;
}) {
  const [wrapRef, wrapWidth] = useWrapWidth();
  const w = 640;
  const geometry = useMemo(
    () => cumulativeGeometry(points, spot, flip, { width: w, height }),
    [points, spot, flip, height]
  );

  if (!geometry) return null;

  const { padL, padT, plotW, plotH, zeroY } = geometry;
  const scale = wrapWidth / w;
  const axisFont = Math.min(15, Math.max(8.5, 10 / Math.max(scale, 0.2)));
  const toX = (s: number) => padL + ((s - geometry.lo) / (geometry.hi - geometry.lo)) * plotW;
  const toY = (v: number) => padT + (1 - (v - geometry.yMin) / (geometry.yMax - geometry.yMin)) * plotH;

  const summary = [
    `Cumulative dealer gamma G(S) if spot were at each level from ${formatNumber(geometry.lo, 0)} to ${formatNumber(geometry.hi, 0)}, in crore rupees per one percent move.`,
    flip !== null
      ? `Gamma flip (zero crossing) at ${formatNumber(flip, 0)}.`
      : "No gamma-flip zero crossing inside the charted range.",
    spot !== null ? `Current spot ${formatNumber(spot, 0)}.` : "",
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <div ref={wrapRef} className="rounded-md border border-terminal-border bg-terminal-bg p-2 space-y-1">
      <div className="text-data font-mono text-terminal-muted tabular-nums">
        CUMULATIVE GAMMA G(S) — SPOT-SWEPT (₹ CR / 1% MOVE)
      </div>
      <svg
        role="img"
        aria-label={summary}
        viewBox={`0 0 ${w} ${height}`}
        className="w-full select-none"
        style={{ height }}
      >
        <desc>{summary}</desc>
        {geometry.yTicks.map((t) => (
          <g key={`y-${t}`}>
            <line
              x1={padL}
              y1={toY(t)}
              x2={padL + plotW}
              y2={toY(t)}
              className="stroke-terminal-border"
              strokeWidth={0.75}
            />
            <text
              x={padL - 4}
              y={toY(t) + 3}
              textAnchor="end"
              fontSize={axisFont}
              className="fill-terminal-muted font-mono"
            >
              {formatNumber(t, 0)}
            </text>
          </g>
        ))}
        {geometry.xTicks.map((t) => (
          <text
            key={`x-${t}`}
            x={toX(t)}
            y={height - 6}
            textAnchor="middle"
            fontSize={axisFont}
            className="fill-terminal-muted font-mono"
          >
            {formatNumber(t, 0)}
          </text>
        ))}
        <line x1={padL} y1={zeroY} x2={padL + plotW} y2={zeroY} className="stroke-terminal-muted" strokeWidth={1.25} />
        <polyline points={geometry.pointsAttr} fill="none" className="stroke-info" strokeWidth={2} />
        {geometry.flipX !== null && flip !== null && (
          <g>
            <line
              x1={geometry.flipX}
              y1={padT}
              x2={geometry.flipX}
              y2={padT + plotH}
              className="stroke-warn"
              strokeDasharray="4 2"
              strokeWidth={1.25}
            />
            <circle cx={geometry.flipX} cy={zeroY} r={3} className="fill-warn" />
            <text
              x={geometry.flipX}
              y={padT + 10}
              textAnchor="middle"
              fontSize={axisFont}
              className="fill-warn font-mono font-semibold"
            >
              Flip {formatNumber(flip, 0)}
            </text>
          </g>
        )}
        {geometry.spotX !== null && spot !== null && (
          <g>
            <line
              x1={geometry.spotX}
              y1={padT}
              x2={geometry.spotX}
              y2={padT + plotH}
              className="stroke-info"
              strokeDasharray="2"
              strokeWidth={1.25}
            />
            <text
              x={geometry.spotX}
              y={padT + plotH + 14}
              textAnchor="middle"
              fontSize={axisFont}
              className="fill-info font-mono font-semibold"
            >
              Spot {formatNumber(spot, 0)}
            </text>
          </g>
        )}
      </svg>
    </div>
  );
});
