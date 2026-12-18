"use client";

import React, { useMemo, useState } from "react";
import { formatInr, formatNumber } from "@/lib/format";

export interface PayoffLegInput {
  option_type: "CE" | "PE" | string;
  side: "BUY" | "SELL" | string;
  strike_price: number | string;
  entry_price: number | string;
  lot_size?: number;
}

interface PayoffPoint {
  spot: number;
  pnl: number;
}

function payoffAt(legs: PayoffLegInput[], spot: number): number {
  let pnl = 0;
  for (const leg of legs) {
    const k = Number(leg.strike_price);
    const prem = Number(leg.entry_price);
    const qty = leg.lot_size ?? 1;
    if (!Number.isFinite(k) || !Number.isFinite(prem) || !Number.isFinite(qty)) continue;
    const intrinsic =
      leg.option_type.toUpperCase() === "CE" ? Math.max(0, spot - k) : Math.max(0, k - spot);
    pnl += leg.side.toUpperCase() === "BUY" ? (intrinsic - prem) * qty : (prem - intrinsic) * qty;
  }
  return pnl;
}

/** Net payoff slope for spot above every strike (right tail). */
function rightTailSlope(legs: PayoffLegInput[]): number {
  let slope = 0;
  for (const leg of legs) {
    if (leg.option_type.toUpperCase() !== "CE") continue;
    const qty = leg.lot_size ?? 1;
    slope += leg.side.toUpperCase() === "BUY" ? qty : -qty;
  }
  return slope;
}

function niceTicks(min: number, max: number, count: number): number[] {
  if (!Number.isFinite(min) || !Number.isFinite(max) || max <= min) return [min, max];
  const rawStep = (max - min) / Math.max(1, count - 1);
  const magnitude = 10 ** Math.floor(Math.log10(rawStep));
  const normalized = rawStep / magnitude;
  const step =
    (normalized >= 5 ? 5 : normalized >= 2 ? 2 : 1) * magnitude;
  const ticks: number[] = [];
  const start = Math.ceil(min / step) * step;
  for (let v = start; v <= max + step * 0.001 && ticks.length < count + 2; v += step) {
    ticks.push(Math.round(v * 100) / 100);
  }
  return ticks.length > 0 ? ticks : [min, max];
}

export function PayoffChart({
  legs,
  spotPrice,
  breakevens = [],
  height = 140,
}: {
  legs: PayoffLegInput[];
  spotPrice?: number;
  breakevens?: Array<string | number>;
  height?: number;
}) {
  const [scrubIdx, setScrubIdx] = useState<number | null>(null);

  const model = useMemo(() => {
    const validLegs = legs.filter(
      (l) => Number.isFinite(Number(l.strike_price)) && Number.isFinite(Number(l.entry_price))
    );
    if (validLegs.length === 0) return null;

    const strikes = validLegs.map((l) => Number(l.strike_price));
    const minStrike = Math.min(...strikes);
    const maxStrike = Math.max(...strikes);
    const midpoint = (minStrike + maxStrike) / 2;
    // Centre on spot when known, else the strike midpoint (M18) — never on
    // strikes[0], which skewed the window for multi-leg structures.
    const center = spotPrice && spotPrice > 0 ? spotPrice : midpoint;
    const sortedStrikes = [...new Set(strikes)].sort((a, b) => a - b);
    const gaps = sortedStrikes
      .slice(1)
      .map((s, i) => s - sortedStrikes[i])
      .filter((g) => g > 0);
    const strikeStep = gaps.length > 0 ? Math.min(...gaps) : Math.max(center * 0.005, 1);
    const halfSpan = Math.max(
      (maxStrike - minStrike) / 2 + strikeStep * 2,
      center * 0.03,
      strikeStep * 2
    );
    const lo = Math.max(0, center - halfSpan);
    const hi = center + halfSpan;

    // Sample grid + exact strike / breakeven / spot points so kinks and
    // markers land on true values instead of interpolated approximations.
    const beNums = breakevens
      .map((b) => Number(b))
      .filter((b) => Number.isFinite(b) && b >= lo && b <= hi);
    const xs = new Set<number>();
    const gridSteps = 72;
    for (let i = 0; i <= gridSteps; i++) xs.add(lo + ((hi - lo) * i) / gridSteps);
    for (const s of strikes) if (s >= lo && s <= hi) xs.add(s);
    for (const b of beNums) xs.add(b);
    if (spotPrice && spotPrice >= lo && spotPrice <= hi) xs.add(spotPrice);
    xs.add(0);
    const points: PayoffPoint[] = [...xs]
      .sort((a, b) => a - b)
      .map((spot) => ({ spot, pnl: payoffAt(validLegs, spot) }));

    const slope = rightTailSlope(validLegs);
    const sampledMin = Math.min(...points.map((p) => p.pnl));
    const sampledMax = Math.max(...points.map((p) => p.pnl));
    const pnlAtZeroSpot = payoffAt(validLegs, 0);
    const maxLoss: number | null = slope < 0 ? null : Math.min(sampledMin, pnlAtZeroSpot);
    const maxGain: number | null = slope > 0 ? null : sampledMax;
    const minPoint = points.reduce((a, b) => (b.pnl < a.pnl ? b : a), points[0]);
    const maxPoint = points.reduce((a, b) => (b.pnl > a.pnl ? b : a), points[0]);

    const pad = Math.max(1, (sampledMax - sampledMin) * 0.12);
    return {
      points,
      lo,
      hi,
      beNums,
      strikes,
      maxLoss,
      maxGain,
      minPoint,
      maxPoint,
      yMin: sampledMin - pad,
      yMax: sampledMax + pad,
    };
  }, [legs, spotPrice, breakevens]);

  if (!model) return null;

  const { points, lo, hi, beNums, strikes, maxLoss, maxGain, minPoint, maxPoint, yMin, yMax } = model;
  const w = 420;
  const h = height;
  const padL = 52;
  const padR = 10;
  const padT = 16;
  const padB = 22;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;
  const toX = (s: number) => padL + ((s - lo) / Math.max(1e-9, hi - lo)) * plotW;
  const toY = (p: number) => padT + (1 - (p - yMin) / Math.max(1e-9, yMax - yMin)) * plotH;
  const zeroY = toY(0);

  const linePath = points
    .map((pt, i) => `${i === 0 ? "M" : "L"} ${toX(pt.spot).toFixed(1)} ${toY(pt.pnl).toFixed(1)}`)
    .join(" ");

  // Profit/loss area fills split at the zero line, with exact zero crossings
  // interpolated so shading never bleeds across breakevens.
  const areaPath = (positive: boolean): string => {
    const runs: Array<Array<{ x: number; y: number }>> = [];
    let current: Array<{ x: number; y: number }> = [];
    const flush = () => {
      if (current.length > 1) runs.push(current);
      current = [];
    };
    for (let i = 0; i < points.length; i++) {
      const pt = points[i];
      const inside = positive ? pt.pnl >= 0 : pt.pnl <= 0;
      if (i > 0) {
        const prev = points[i - 1];
        const prevInside = positive ? prev.pnl >= 0 : prev.pnl <= 0;
        if (inside !== prevInside && pt.pnl !== prev.pnl) {
          const t = (0 - prev.pnl) / (pt.pnl - prev.pnl);
          const crossSpot = prev.spot + t * (pt.spot - prev.spot);
          const cross = { x: toX(crossSpot), y: zeroY };
          if (prevInside) {
            current.push(cross);
            flush();
          } else {
            current = [cross];
          }
        }
      }
      if (inside) {
        current.push({ x: toX(pt.spot), y: toY(pt.pnl) });
      } else if (current.length > 0) {
        flush();
      }
    }
    flush();
    return runs
      .map((run) => {
        const head = run
          .map((p, i) => `${i === 0 ? "M" : "L"} ${p.x.toFixed(1)} ${p.y.toFixed(1)}`)
          .join(" ");
        const last = run[run.length - 1];
        const first = run[0];
        return `${head} L ${last.x.toFixed(1)} ${zeroY.toFixed(1)} L ${first.x.toFixed(1)} ${zeroY.toFixed(1)} Z`;
      })
      .join(" ");
  };

  const yTicks = niceTicks(yMin, yMax, 4);
  const xTicks = niceTicks(lo, hi, 5);
  const defaultIdx = spotPrice
    ? points.reduce(
        (best, pt, i) => (Math.abs(pt.spot - spotPrice) < Math.abs(points[best].spot - spotPrice) ? i : best),
        0
      )
    : Math.floor(points.length / 2);
  const activeIdx = scrubIdx ?? defaultIdx;
  const active = points[activeIdx];

  const setScrubFromClientX = (clientX: number, rect: DOMRect) => {
    const relX = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    const spot = lo + relX * (hi - lo);
    let best = 0;
    for (let i = 1; i < points.length; i++) {
      if (Math.abs(points[i].spot - spot) < Math.abs(points[best].spot - spot)) best = i;
    }
    setScrubIdx(best);
  };

  const summaryParts = [
    `Expiry payoff from spot ${formatNumber(lo, 0)} to ${formatNumber(hi, 0)}.`,
    beNums.length > 0
      ? `Breakevens at ${beNums.map((b) => formatNumber(b, 0)).join(" and ")}.`
      : "No breakeven inside the charted range.",
    maxLoss === null
      ? "Maximum loss is unlimited (payoff keeps falling as spot rises)."
      : `Maximum loss ${formatInr(maxLoss, 0, { signed: true })}.`,
    maxGain === null
      ? "Maximum gain is unlimited (payoff keeps rising as spot rises)."
      : `Maximum gain ${formatInr(maxGain, 0, { signed: true })}.`,
    spotPrice ? `Current spot ${formatNumber(spotPrice, 0)}.` : "",
  ].filter(Boolean);

  return (
    <div className="rounded-md border border-terminal-border bg-terminal-bg p-2 space-y-1">
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono text-terminal-muted tabular-nums">
        <span>EXPIRY PAYOFF</span>
        <span aria-live="polite">
          Spot {formatNumber(active.spot, 0)} →{" "}
          <span className={active.pnl >= 0 ? "text-profit font-semibold" : "text-loss font-semibold"}>
            {formatInr(active.pnl, 0, { signed: true })}
          </span>
        </span>
      </div>
      <div
        role="slider"
        tabIndex={0}
        aria-label="Payoff scrubber. Use left and right arrow keys to move the spot price."
        aria-valuemin={Math.round(lo)}
        aria-valuemax={Math.round(hi)}
        aria-valuenow={Math.round(active.spot)}
        aria-valuetext={`Spot ${formatNumber(active.spot, 0)}, expiry P&L ${formatInr(active.pnl, 0, { signed: true })}`}
        className="rounded focus-visible:outline focus-visible:outline-2 focus-visible:outline-sky-600"
        onKeyDown={(e) => {
          if (e.key === "ArrowRight") {
            e.preventDefault();
            setScrubIdx(Math.min(points.length - 1, activeIdx + 1));
          } else if (e.key === "ArrowLeft") {
            e.preventDefault();
            setScrubIdx(Math.max(0, activeIdx - 1));
          } else if (e.key === "Home") {
            e.preventDefault();
            setScrubIdx(0);
          } else if (e.key === "End") {
            e.preventDefault();
            setScrubIdx(points.length - 1);
          }
        }}
      >
        <svg
          role="img"
          aria-label={summaryParts.join(" ")}
          viewBox={`0 0 ${w} ${h}`}
          className="w-full touch-none select-none"
          style={{ height }}
          onPointerMove={(e) => setScrubFromClientX(e.clientX, e.currentTarget.getBoundingClientRect())}
          onPointerDown={(e) => setScrubFromClientX(e.clientX, e.currentTarget.getBoundingClientRect())}
          onPointerLeave={() => setScrubIdx(null)}
        >
          <desc>{summaryParts.join(" ")}</desc>
          {/* Y gridlines with ₹ labels */}
          {yTicks.map((t) => (
            <g key={`y-${t}`}>
              <line
                x1={padL}
                y1={toY(t)}
                x2={w - padR}
                y2={toY(t)}
                className="stroke-terminal-border"
                strokeWidth={0.75}
              />
              <text
                x={padL - 4}
                y={toY(t) + 3}
                textAnchor="end"
                fontSize={8.5}
                className="fill-terminal-muted font-mono"
              >
                {formatInr(t, 0)}
              </text>
            </g>
          ))}
          {/* X ticks */}
          {xTicks.map((t) => (
            <text
              key={`x-${t}`}
              x={toX(t)}
              y={h - 6}
              textAnchor="middle"
              fontSize={8.5}
              className="fill-terminal-muted font-mono"
            >
              {formatNumber(t, 0)}
            </text>
          ))}
          {/* Strike ticks */}
          {strikes.map((s) => (
            <line
              key={`k-${s}`}
              x1={toX(s)}
              y1={padT + plotH}
              x2={toX(s)}
              y2={padT + plotH + 4}
              className="stroke-terminal-muted"
              strokeWidth={1}
            />
          ))}
          {/* Profit / loss shading */}
          <path d={areaPath(true)} className="fill-emerald-500/15 dark:fill-emerald-400/15" stroke="none" />
          <path d={areaPath(false)} className="fill-rose-500/15 dark:fill-rose-400/15" stroke="none" />
          {/* Zero line */}
          <line
            x1={padL}
            y1={zeroY}
            x2={w - padR}
            y2={zeroY}
            className="stroke-slate-500 dark:stroke-slate-400"
            strokeWidth={1.25}
          />
          <text x={w - padR} y={zeroY - 3} textAnchor="end" fontSize={8} className="fill-terminal-muted font-mono">
            ₹0
          </text>
          {/* Breakeven markers */}
          {beNums.map((b) => (
            <g key={`be-${b}`}>
              <line
                x1={toX(b)}
                y1={padT}
                x2={toX(b)}
                y2={padT + plotH}
                className="stroke-amber-600 dark:stroke-amber-400"
                strokeDasharray="3 2"
                strokeWidth={1}
              />
              <circle cx={toX(b)} cy={zeroY} r={2.5} className="fill-amber-600 dark:fill-amber-400" />
              <text
                x={toX(b)}
                y={padT - 4}
                textAnchor="middle"
                fontSize={8.5}
                className="fill-amber-700 dark:fill-amber-300 font-mono font-semibold"
              >
                BE {formatNumber(b, 0)}
              </text>
            </g>
          ))}
          {/* Spot marker */}
          {spotPrice && spotPrice >= lo && spotPrice <= hi && (
            <g>
              <line
                x1={toX(spotPrice)}
                y1={padT}
                x2={toX(spotPrice)}
                y2={padT + plotH}
                className="stroke-sky-600 dark:stroke-sky-400"
                strokeDasharray="2 2"
                strokeWidth={1.25}
              />
              <text
                x={toX(spotPrice)}
                y={padT + plotH + 14}
                textAnchor="middle"
                fontSize={8.5}
                className="fill-sky-700 dark:fill-sky-300 font-mono font-semibold"
              >
                Spot
              </text>
            </g>
          )}
          {/* Payoff line */}
          <path d={linePath} fill="none" className="stroke-teal-700 dark:stroke-teal-400" strokeWidth={2} />
          {/* Max loss / gain callouts */}
          <g>
            <circle cx={toX(minPoint.spot)} cy={toY(minPoint.pnl)} r={3} className="fill-rose-600" />
            <text
              x={toX(minPoint.spot)}
              y={Math.min(h - padB - 2, toY(minPoint.pnl) + 12)}
              textAnchor="middle"
              fontSize={8.5}
              className="fill-rose-700 dark:fill-rose-300 font-mono font-semibold"
            >
              {maxLoss === null ? "Loss unlimited →" : `Max loss ${formatInr(minPoint.pnl, 0)}`}
            </text>
          </g>
          <g>
            <circle cx={toX(maxPoint.spot)} cy={toY(maxPoint.pnl)} r={3} className="fill-emerald-600" />
            <text
              x={toX(maxPoint.spot)}
              y={Math.max(9, toY(maxPoint.pnl) - 5)}
              textAnchor="middle"
              fontSize={8.5}
              className="fill-emerald-700 dark:fill-emerald-300 font-mono font-semibold"
            >
              {maxGain === null ? "Gain unlimited →" : `Max gain ${formatInr(maxPoint.pnl, 0, { signed: true })}`}
            </text>
          </g>
          {/* Scrub marker */}
          <circle
            cx={toX(active.spot)}
            cy={toY(active.pnl)}
            r={3.5}
            className={active.pnl >= 0 ? "fill-emerald-600" : "fill-rose-600"}
            stroke="#ffffff"
            strokeWidth={1}
          />
        </svg>
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-0.5 text-[11px] font-mono tabular-nums">
        <span className="text-loss">
          Max loss: {maxLoss === null ? "Unlimited" : formatInr(maxLoss, 0, { signed: true })}
        </span>
        <span className="text-profit">
          Max gain: {maxGain === null ? "Unlimited" : formatInr(maxGain, 0, { signed: true })}
        </span>
        <span className="text-terminal-muted">
          Breakeven: {beNums.length > 0 ? beNums.map((b) => formatNumber(b, 0)).join(" · ") : "None in range"}
        </span>
        <span className="text-terminal-muted">Drag or use ← → keys to scrub spot</span>
      </div>
    </div>
  );
}
