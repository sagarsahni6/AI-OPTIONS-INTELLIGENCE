"use client";

/**
 * PayoffChart v2 (polish B5): token colours, responsive axis text (effective
 * ≥10px at any card width), sign-split payoff line, spot P&L callout, and a
 * T+0 (today) curve toggle. T+0 is a client-side BSM estimate: IV comes from
 * the payload when present, else is inverted from each leg's entry premium at
 * current spot; the source is always labelled. When IV/expiry cannot be
 * established the chart stays expiry-only and says so — never a silent
 * approximation. Meaning is never colour-only: the text summary and scrubber
 * readout carry the same numbers.
 */
import React, { memo, useEffect, useMemo, useRef, useState } from "react";
import { formatInr, formatNumber } from "@/lib/format";
import { Button } from "@/components/common/ui";

export interface PayoffLegInput {
  option_type: "CE" | "PE" | string;
  side: "BUY" | "SELL" | string;
  strike_price: number | string;
  entry_price: number | string;
  lot_size?: number;
  /** Optional payload IV (percent, e.g. 14.5). */
  iv_pct?: number | string | null;
  /** Optional expiry (ISO date) for the T+0 curve. */
  expiry_date?: string | null;
  /** Optional days-to-expiry override (simulator legs). */
  dte_days?: number | string | null;
}

interface PayoffPoint {
  spot: number;
  pnl: number;
  pnlT0: number | null;
}

/** Expiry payoff (INR) of a leg set at a spot price. Exported for unit tests (D5). */
export function payoffAt(legs: PayoffLegInput[], spot: number): number {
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
export function rightTailSlope(legs: PayoffLegInput[]): number {
  let slope = 0;
  for (const leg of legs) {
    if (leg.option_type.toUpperCase() !== "CE") continue;
    const qty = leg.lot_size ?? 1;
    slope += leg.side.toUpperCase() === "BUY" ? qty : -qty;
  }
  return slope;
}

// --- BSM (European, r=0 for a T+0 shape estimate; labelled as such) --------
function normCdf(x: number): number {
  const t = 1 / (1 + 0.2316419 * Math.abs(x));
  const poly = t * (0.319381530 + t * (-0.356563782 + t * (1.781477937 + t * (-1.821255978 + t * 1.330274429))));
  const approx = 1 - Math.exp(-x * x / 2) / Math.sqrt(2 * Math.PI) * poly;
  return x >= 0 ? approx : 1 - approx;
}

function bsmPrice(spot: number, strike: number, years: number, iv: number, isCall: boolean): number {
  if (spot <= 0 || strike <= 0) return 0;
  if (years <= 0 || iv <= 0) return isCall ? Math.max(0, spot - strike) : Math.max(0, strike - spot);
  const vol = iv * Math.sqrt(years);
  const d1 = (Math.log(spot / strike) + 0.5 * iv * iv * years) / vol;
  const d2 = d1 - vol;
  return isCall
    ? spot * normCdf(d1) - strike * normCdf(d2)
    : strike * normCdf(-d2) - spot * normCdf(-d1);
}

function impliedVol(price: number, spot: number, strike: number, years: number, isCall: boolean): number | null {
  if (!(price > 0) || spot <= 0 || years <= 0) return null;
  const intrinsic = isCall ? Math.max(0, spot - strike) : Math.max(0, strike - spot);
  if (price <= intrinsic + 1e-9) return null; // no time value to invert
  let lo = 0.01, hi = 3.0;
  for (let i = 0; i < 60; i++) {
    const mid = (lo + hi) / 2;
    if (bsmPrice(spot, strike, years, mid, isCall) < price) lo = mid; else hi = mid;
  }
  const iv = (lo + hi) / 2;
  return iv > 0.02 && iv < 2.5 ? iv : null;
}

function yearsToExpiry(leg: PayoffLegInput): number | null {
  const dte = leg.dte_days != null ? Number(leg.dte_days) : NaN;
  if (Number.isFinite(dte) && dte > 0) return dte / 365;
  if (leg.expiry_date) {
    const exp = new Date(`${leg.expiry_date}T15:30:00+05:30`).getTime();
    if (Number.isFinite(exp)) {
      const years = (exp - Date.now()) / (365 * 24 * 3600 * 1000);
      return years > 0 ? years : null;
    }
  }
  return null;
}

interface T0Leg { leg: PayoffLegInput; iv: number; years: number; source: "payload" | "inverted" }

function resolveT0Legs(legs: PayoffLegInput[], spotPrice?: number): { t0Legs: T0Leg[]; label: string } | null {
  if (!spotPrice || spotPrice <= 0) return null;
  const out: T0Leg[] = [];
  let inverted = 0;
  for (const leg of legs) {
    const years = yearsToExpiry(leg);
    if (years === null) return null;
    const isCall = leg.option_type.toUpperCase() === "CE";
    const payloadIv = leg.iv_pct != null ? Number(leg.iv_pct) / 100 : NaN;
    if (Number.isFinite(payloadIv) && payloadIv > 0) {
      out.push({ leg, iv: payloadIv, years, source: "payload" });
    } else {
      const iv = impliedVol(Number(leg.entry_price), spotPrice, Number(leg.strike_price), years, isCall);
      if (iv === null) return null;
      inverted++;
      out.push({ leg, iv, years, source: "inverted" });
    }
  }
  if (out.length === 0) return null;
  const ivs = out.map((t) => t.iv * 100);
  const ivText = Math.min(...ivs) === Math.max(...ivs)
    ? `IV ${formatNumber(ivs[0], 1)}%`
    : `IV ${formatNumber(Math.min(...ivs), 1)}–${formatNumber(Math.max(...ivs), 1)}%`;
  const dte = Math.max(...out.map((t) => t.years * 365));
  const label = `T+0 BSM estimate · ${ivText} (${inverted > 0 ? "implied from entry premium" : "from payload"}) · ${formatNumber(dte, 1)}d to expiry`;
  return { t0Legs: out, label };
}

function t0PayoffAt(t0Legs: T0Leg[], spot: number): number {
  let pnl = 0;
  for (const { leg, iv, years } of t0Legs) {
    const k = Number(leg.strike_price);
    const prem = Number(leg.entry_price);
    const qty = leg.lot_size ?? 1;
    const value = bsmPrice(spot, k, years, iv, leg.option_type.toUpperCase() === "CE");
    pnl += leg.side.toUpperCase() === "BUY" ? (value - prem) * qty : (prem - value) * qty;
  }
  return pnl;
}

export function niceTicks(min: number, max: number, count: number): number[] {
  if (!Number.isFinite(min) || !Number.isFinite(max) || max <= min) return [min, max];
  const rawStep = (max - min) / Math.max(1, count - 1);
  const magnitude = 10 ** Math.floor(Math.log10(rawStep));
  const normalized = rawStep / magnitude;
  const step = (normalized >= 5 ? 5 : normalized >= 2 ? 2 : 1) * magnitude;
  const ticks: number[] = [];
  const start = Math.ceil(min / step) * step;
  for (let v = start; v <= max + step * 0.001 && ticks.length < count + 2; v += step) {
    ticks.push(Math.round(v * 100) / 100);
  }
  return ticks.length > 0 ? ticks : [min, max];
}

interface PayoffChartProps {
  legs: PayoffLegInput[];
  spotPrice?: number;
  breakevens?: Array<string | number>;
  height?: number;
}

/**
 * Memoized (A3): parent cards re-render on LTP ticks; the payoff model only
 * depends on legs/breakevens/spot/height, so compare those by value.
 */
export const PayoffChart = memo(function PayoffChart({
  legs,
  spotPrice,
  breakevens = [],
  height = 140,
}: PayoffChartProps) {
  const [scrubIdx, setScrubIdx] = useState<number | null>(null);
  const [showT0, setShowT0] = useState(true);
  const wrapRef = useRef<HTMLDivElement>(null);
  const [wrapWidth, setWrapWidth] = useState(420);

  useEffect(() => {
    const el = wrapRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver((entries) => {
      const wdt = entries[0]?.contentRect.width;
      if (wdt && wdt > 0) setWrapWidth(wdt);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const model = useMemo(() => {
    const validLegs = legs.filter(
      (l) => Number.isFinite(Number(l.strike_price)) && Number.isFinite(Number(l.entry_price))
    );
    if (validLegs.length === 0) return null;

    const strikes = validLegs.map((l) => Number(l.strike_price));
    const minStrike = Math.min(...strikes);
    const maxStrike = Math.max(...strikes);
    const midpoint = (minStrike + maxStrike) / 2;
    const center = spotPrice && spotPrice > 0 ? spotPrice : midpoint;
    const sortedStrikes = [...new Set(strikes)].sort((a, b) => a - b);
    const gaps = sortedStrikes.slice(1).map((s, i) => s - sortedStrikes[i]).filter((g) => g > 0);
    const strikeStep = gaps.length > 0 ? Math.min(...gaps) : Math.max(center * 0.005, 1);
    const halfSpan = Math.max((maxStrike - minStrike) / 2 + strikeStep * 2, center * 0.03, strikeStep * 2);
    const lo = Math.max(0, center - halfSpan);
    const hi = center + halfSpan;

    const beNums = breakevens.map((b) => Number(b)).filter((b) => Number.isFinite(b) && b >= lo && b <= hi);
    const xs = new Set<number>();
    const gridSteps = 72;
    for (let i = 0; i <= gridSteps; i++) xs.add(lo + ((hi - lo) * i) / gridSteps);
    for (const s of strikes) if (s >= lo && s <= hi) xs.add(s);
    for (const b of beNums) xs.add(b);
    if (spotPrice && spotPrice >= lo && spotPrice <= hi) xs.add(spotPrice);
    xs.add(0);

    const t0 = resolveT0Legs(validLegs, spotPrice);
    const points: PayoffPoint[] = [...xs]
      .sort((a, b) => a - b)
      .map((spot) => ({
        spot,
        pnl: payoffAt(validLegs, spot),
        pnlT0: t0 ? t0PayoffAt(t0.t0Legs, spot) : null,
      }));

    const slope = rightTailSlope(validLegs);
    const sampledMin = Math.min(...points.map((p) => p.pnl));
    const sampledMax = Math.max(...points.map((p) => p.pnl));
    const pnlAtZeroSpot = payoffAt(validLegs, 0);
    const maxLoss: number | null = slope < 0 ? null : Math.min(sampledMin, pnlAtZeroSpot);
    const maxGain: number | null = slope > 0 ? null : sampledMax;
    const minPoint = points.reduce((a, b) => (b.pnl < a.pnl ? b : a), points[0]);
    const maxPoint = points.reduce((a, b) => (b.pnl > a.pnl ? b : a), points[0]);

    const allVals = points.flatMap((p) => (p.pnlT0 === null ? [p.pnl] : [p.pnl, p.pnlT0]));
    const pad = Math.max(1, (sampledMax - sampledMin) * 0.12);
    return {
      points, lo, hi, beNums, strikes, maxLoss, maxGain, minPoint, maxPoint,
      yMin: Math.min(...allVals) - pad,
      yMax: Math.max(...allVals) + pad,
      t0Label: t0?.label ?? null,
      spotPnl: spotPrice && spotPrice > 0 ? payoffAt(validLegs, spotPrice) : null,
      spotPnlT0: t0 && spotPrice ? t0PayoffAt(t0.t0Legs, spotPrice) : null,
    };
  }, [legs, spotPrice, breakevens]);

  if (!model) return null;

  const { points, lo, hi, beNums, strikes, maxLoss, maxGain, minPoint, maxPoint, yMin, yMax, t0Label, spotPnl, spotPnlT0 } = model;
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

  // Responsive axis text: keep effective size ≥10px at the rendered width.
  const scale = wrapWidth / w;
  const axisFont = Math.min(15, Math.max(8.5, 10 / Math.max(scale, 0.2)));
  const narrow = wrapWidth < 340;

  const linePath = (pick: (p: PayoffPoint) => number | null) =>
    points
      .map((pt, i) => {
        const v = pick(pt);
        return v === null ? "" : `${i === 0 ? "M" : "L"} ${toX(pt.spot).toFixed(1)} ${toY(v).toFixed(1)}`;
      })
      .join(" ");

  // Sign-split expiry line: profit segments in profit token, loss in loss token.
  const segmentPath = (positive: boolean): string => {
    const runs: string[] = [];
    let current: string[] = [];
    const flush = () => { if (current.length > 1) runs.push(current.join(" ")); current = []; };
    for (let i = 0; i < points.length; i++) {
      const pt = points[i];
      const inside = positive ? pt.pnl >= 0 : pt.pnl <= 0;
      if (i > 0) {
        const prev = points[i - 1];
        const prevInside = positive ? prev.pnl >= 0 : prev.pnl <= 0;
        if (inside !== prevInside && pt.pnl !== prev.pnl) {
          const t = (0 - prev.pnl) / (pt.pnl - prev.pnl);
          const crossSpot = prev.spot + t * (pt.spot - prev.spot);
          const cross = `${prevInside ? "L" : "M"} ${toX(crossSpot).toFixed(1)} ${zeroY.toFixed(1)}`;
          if (prevInside) { current.push(cross); flush(); } else { current = [cross]; }
        }
      }
      if (inside) current.push(`${current.length === 0 ? "M" : "L"} ${toX(pt.spot).toFixed(1)} ${toY(pt.pnl).toFixed(1)}`);
      else if (current.length > 0) flush();
    }
    flush();
    return runs.join(" ");
  };

  const areaPath = (positive: boolean): string => {
    const runs: Array<Array<{ x: number; y: number }>> = [];
    let current: Array<{ x: number; y: number }> = [];
    const flush = () => { if (current.length > 1) runs.push(current); current = []; };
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
          if (prevInside) { current.push(cross); flush(); } else { current = [cross]; }
        }
      }
      if (inside) current.push({ x: toX(pt.spot), y: toY(pt.pnl) });
      else if (current.length > 0) flush();
    }
    flush();
    return runs
      .map((run) => {
        const head = run.map((p, i) => `${i === 0 ? "M" : "L"} ${p.x.toFixed(1)} ${p.y.toFixed(1)}`).join(" ");
        const last = run[run.length - 1];
        const first = run[0];
        return `${head} L ${last.x.toFixed(1)} ${zeroY.toFixed(1)} L ${first.x.toFixed(1)} ${zeroY.toFixed(1)} Z`;
      })
      .join(" ");
  };

  const yTicks = niceTicks(yMin, yMax, narrow ? 3 : 4);
  const xTicks = niceTicks(lo, hi, narrow ? 3 : 5);
  const defaultIdx = spotPrice
    ? points.reduce((best, pt, i) => (Math.abs(pt.spot - spotPrice) < Math.abs(points[best].spot - spotPrice) ? i : best), 0)
    : Math.floor(points.length / 2);
  const activeIdx = scrubIdx ?? defaultIdx;
  const active = points[activeIdx];
  const t0Visible = showT0 && t0Label !== null;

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
    beNums.length > 0 ? `Breakevens at ${beNums.map((b) => formatNumber(b, 0)).join(" and ")}.` : "No breakeven inside the charted range.",
    maxLoss === null ? "Maximum loss is unlimited (payoff keeps falling as spot rises)." : `Maximum loss ${formatInr(maxLoss, 0, { signed: true })}.`,
    maxGain === null ? "Maximum gain is unlimited (payoff keeps rising as spot rises)." : `Maximum gain ${formatInr(maxGain, 0, { signed: true })}.`,
    spotPrice && spotPnl !== null ? `Current spot ${formatNumber(spotPrice, 0)}; expiry P&L if spot stays here ${formatInr(spotPnl, 0, { signed: true })}.` : "",
    t0Label ? `A T+0 curve is available: ${t0Label}.` : "Expiry curve only; IV or expiry was not available for a T+0 estimate.",
  ].filter(Boolean);

  return (
    <div ref={wrapRef} className="rounded-md border border-terminal-border bg-terminal-bg p-2 space-y-1">
      <div className="flex flex-wrap items-center justify-between gap-2 text-data font-mono text-terminal-muted tabular-nums">
        <span>{t0Visible ? "EXPIRY + T+0 PAYOFF" : "EXPIRY PAYOFF"}</span>
        <span aria-live="polite">
          Spot {formatNumber(active.spot, 0)} →{" "}
          <span className={active.pnl >= 0 ? "text-profit font-semibold" : "text-loss font-semibold"}>
            {formatInr(active.pnl, 0, { signed: true })}
          </span>
          {t0Visible && active.pnlT0 !== null && (
            <span className="text-terminal-muted"> · T+0 {formatInr(active.pnlT0, 0, { signed: true })}</span>
          )}
        </span>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {t0Label ? (
          <>
            <Button variant="tab" size="sm" pressed={showT0} onClick={() => setShowT0((v) => !v)}>
              T+0 curve
            </Button>
            <span className="text-meta font-mono text-terminal-muted">{t0Label}</span>
          </>
        ) : (
          <span className="text-meta font-mono text-terminal-muted">Expiry only — IV/expiry not in payload for a T+0 estimate</span>
        )}
      </div>
      <div
        role="slider"
        tabIndex={0}
        aria-label="Payoff scrubber. Use left and right arrow keys to move the spot price."
        aria-valuemin={Math.round(lo)}
        aria-valuemax={Math.round(hi)}
        aria-valuenow={Math.round(active.spot)}
        aria-valuetext={`Spot ${formatNumber(active.spot, 0)}, expiry P&L ${formatInr(active.pnl, 0, { signed: true })}${t0Visible && active.pnlT0 !== null ? `, T+0 P&L ${formatInr(active.pnlT0, 0, { signed: true })}` : ""}`}
        className="rounded focus-visible:outline focus-visible:outline-2 focus-visible:outline-info-solid"
        onKeyDown={(e) => {
          if (e.key === "ArrowRight") { e.preventDefault(); setScrubIdx(Math.min(points.length - 1, activeIdx + 1)); }
          else if (e.key === "ArrowLeft") { e.preventDefault(); setScrubIdx(Math.max(0, activeIdx - 1)); }
          else if (e.key === "Home") { e.preventDefault(); setScrubIdx(0); }
          else if (e.key === "End") { e.preventDefault(); setScrubIdx(points.length - 1); }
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
          {yTicks.map((t) => (
            <g key={`y-${t}`}>
              <line x1={padL} y1={toY(t)} x2={w - padR} y2={toY(t)} className="stroke-terminal-border" strokeWidth={0.75} />
              <text x={padL - 4} y={toY(t) + 3} textAnchor="end" fontSize={axisFont} className="fill-terminal-muted font-mono">
                {formatInr(t, 0)}
              </text>
            </g>
          ))}
          {xTicks.map((t) => (
            <text key={`x-${t}`} x={toX(t)} y={h - 6} textAnchor="middle" fontSize={axisFont} className="fill-terminal-muted font-mono">
              {formatNumber(t, 0)}
            </text>
          ))}
          {strikes.map((s) => (
            <line key={`k-${s}`} x1={toX(s)} y1={padT + plotH} x2={toX(s)} y2={padT + plotH + 4} className="stroke-terminal-muted" strokeWidth={1} />
          ))}
          <path d={areaPath(true)} className="fill-profit/15" stroke="none" />
          <path d={areaPath(false)} className="fill-loss/15" stroke="none" />
          <line x1={padL} y1={zeroY} x2={w - padR} y2={zeroY} className="stroke-terminal-muted" strokeWidth={1.25} />
          <text x={w - padR} y={zeroY - 3} textAnchor="end" fontSize={axisFont} className="fill-terminal-muted font-mono">₹0</text>
          {beNums.map((b) => (
            <g key={`be-${b}`}>
              <line x1={toX(b)} y1={padT} x2={toX(b)} y2={padT + plotH} className="stroke-warn" strokeDasharray="3 2" strokeWidth={1} />
              <circle cx={toX(b)} cy={zeroY} r={2.5} className="fill-warn" />
              <text x={toX(b)} y={padT - 4} textAnchor="middle" fontSize={axisFont} className="fill-warn font-mono font-semibold">
                BE {formatNumber(b, 0)}
              </text>
            </g>
          ))}
          {spotPrice && spotPrice >= lo && spotPrice <= hi && spotPnl !== null && (
            <g>
              <line x1={toX(spotPrice)} y1={padT} x2={toX(spotPrice)} y2={padT + plotH} className="stroke-info" strokeDasharray="2" strokeWidth={1.25} />
              <circle cx={toX(spotPrice)} cy={toY(spotPnl)} r={3} className="fill-info" />
              <text x={toX(spotPrice)} y={padT + plotH + 14} textAnchor="middle" fontSize={axisFont} className="fill-info font-mono font-semibold">
                Spot {formatInr(spotPnl, 0, { signed: true })}
              </text>
            </g>
          )}
          {t0Visible && (
            <path d={linePath((p) => p.pnlT0)} fill="none" className="stroke-violet" strokeWidth={1.75} strokeDasharray="5 3" />
          )}
          <path d={segmentPath(true)} fill="none" className="stroke-profit" strokeWidth={2} />
          <path d={segmentPath(false)} fill="none" className="stroke-loss" strokeWidth={2} />
          <g>
            <circle cx={toX(minPoint.spot)} cy={toY(minPoint.pnl)} r={3} className="fill-loss" />
            <text x={toX(minPoint.spot)} y={Math.min(h - padB - 2, toY(minPoint.pnl) + 12)} textAnchor="middle" fontSize={axisFont} className="fill-loss font-mono font-semibold">
              {maxLoss === null ? "Loss unlimited →" : `Max loss ${formatInr(minPoint.pnl, 0)}`}
            </text>
          </g>
          <g>
            <circle cx={toX(maxPoint.spot)} cy={toY(maxPoint.pnl)} r={3} className="fill-profit" />
            <text x={toX(maxPoint.spot)} y={Math.max(9, toY(maxPoint.pnl) - 5)} textAnchor="middle" fontSize={axisFont} className="fill-profit font-mono font-semibold">
              {maxGain === null ? "Gain unlimited →" : `Max gain ${formatInr(maxPoint.pnl, 0, { signed: true })}`}
            </text>
          </g>
          <circle
            cx={toX(active.spot)}
            cy={toY(active.pnl)}
            r={3.5}
            className={active.pnl >= 0 ? "fill-profit stroke-terminal-panel" : "fill-loss stroke-terminal-panel"}
            strokeWidth={1}
          />
          {t0Visible && active.pnlT0 !== null && (
            <circle cx={toX(active.spot)} cy={toY(active.pnlT0)} r={3} className="fill-violet stroke-terminal-panel" strokeWidth={1} />
          )}
        </svg>
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-0.5 text-data font-mono tabular-nums">
        <span className="text-loss">Max loss: {maxLoss === null ? "Unlimited" : formatInr(maxLoss, 0, { signed: true })}</span>
        <span className="text-profit">Max gain: {maxGain === null ? "Unlimited" : formatInr(maxGain, 0, { signed: true })}</span>
        <span className="text-terminal-muted">Breakeven: {beNums.length > 0 ? beNums.map((b) => formatNumber(b, 0)).join(" · ") : "None in range"}</span>
        {spotPrice && spotPnl !== null && (
          <span className="text-terminal-muted">
            If spot stays at {formatNumber(spotPrice, 0)}: expiry {formatInr(spotPnl, 0, { signed: true })}
            {t0Visible && spotPnlT0 !== null ? ` · T+0 ${formatInr(spotPnlT0, 0, { signed: true })}` : ""}
          </span>
        )}
        <span className="text-terminal-muted">Drag or use ← → keys to scrub spot</span>
      </div>
    </div>
  );
}, (prev: PayoffChartProps, next: PayoffChartProps) =>
  prev.height === next.height &&
  prev.spotPrice === next.spotPrice &&
  JSON.stringify(prev.legs) === JSON.stringify(next.legs) &&
  JSON.stringify(prev.breakevens ?? []) === JSON.stringify(next.breakevens ?? [])
);
