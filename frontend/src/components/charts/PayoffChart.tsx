"use client";

import React, { useMemo, useState } from "react";

export interface PayoffLegInput {
  option_type: "CE" | "PE" | string;
  side: "BUY" | "SELL" | string;
  strike_price: number | string;
  entry_price: number | string;
  lot_size?: number;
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
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);

  const { points, minPnl, maxPnl, minSpot, maxSpot } = useMemo(() => {
    if (legs.length === 0) {
      return { points: [], minPnl: -100, maxPnl: 100, minSpot: 0, maxSpot: 100 };
    }
    const strikes = legs.map((l) => Number(l.strike_price));
    const center = spotPrice && spotPrice > 0 ? spotPrice : strikes[0];
    const span = Math.max(400, Math.max(...strikes) - Math.min(...strikes) + 300);
    const lo = Math.max(1, Math.round(center - span * 0.75));
    const hi = Math.round(center + span * 0.75);
    const steps = 60;
    const pts: Array<{ spot: number; pnl: number }> = [];

    for (let i = 0; i <= steps; i++) {
      const s = lo + ((hi - lo) * i) / steps;
      let pnl = 0;
      for (const leg of legs) {
        const k = Number(leg.strike_price);
        const prem = Number(leg.entry_price);
        const qty = leg.lot_size ?? 1;
        const intrinsic =
          leg.option_type.toUpperCase() === "CE" ? Math.max(0, s - k) : Math.max(0, k - s);
        if (leg.side.toUpperCase() === "BUY") {
          pnl += (intrinsic - prem) * qty;
        } else {
          pnl += (prem - intrinsic) * qty;
        }
      }
      pts.push({ spot: Math.round(s), pnl: Math.round(pnl) });
    }
    const pnls = pts.map((p) => p.pnl);
    return {
      points: pts,
      minPnl: Math.min(...pnls, -1),
      maxPnl: Math.max(...pnls, 1),
      minSpot: lo,
      maxSpot: hi,
    };
  }, [legs, spotPrice]);

  if (points.length === 0) return null;

  const w = 420;
  const h = height;
  const padX = 12;
  const padY = 14;
  const pnlRange = Math.max(1, maxPnl - minPnl);
  const toX = (s: number) => padX + ((s - minSpot) / Math.max(1, maxSpot - minSpot)) * (w - padX * 2);
  const toY = (p: number) => h - padY - ((p - minPnl) / pnlRange) * (h - padY * 2);
  const zeroY = Math.min(h - padY, Math.max(padY, toY(0)));

  const pathD = points
    .map((pt, i) => `${i === 0 ? "M" : "L"} ${toX(pt.spot).toFixed(1)} ${toY(pt.pnl).toFixed(1)}`)
    .join(" ");

  const hovered = hoverIdx !== null ? points[hoverIdx] : null;

  return (
    <div className="rounded-md border border-terminal-border bg-terminal-bg p-2 space-y-1">
      <div className="flex items-center justify-between text-[10px] font-mono text-terminal-muted tabular-nums">
        <span>EXPIRY PAYOFF CURVE</span>
        <span>
          {hovered
            ? `Spot ${hovered.spot.toLocaleString("en-IN")} → ₹${hovered.pnl.toLocaleString("en-IN")}`
            : breakevens.length > 0
              ? `BE: ${breakevens.join(", ")}`
              : `Range ${minSpot.toLocaleString("en-IN")}–${maxSpot.toLocaleString("en-IN")}`}
        </span>
      </div>
      <svg
        role="img"
        aria-label={`Expiry payoff curve from ${minSpot} to ${maxSpot}`}
        viewBox={`0 0 ${w} ${h}`}
        className="w-full overflow-visible"
        style={{ height }}
        onMouseLeave={() => setHoverIdx(null)}
        onMouseMove={(e) => {
          const rect = e.currentTarget.getBoundingClientRect();
          const relX = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
          setHoverIdx(Math.min(points.length - 1, Math.round(relX * (points.length - 1))));
        }}
      >
        <line
          x1={padX}
          y1={zeroY}
          x2={w - padX}
          y2={zeroY}
          stroke="#94a3b8"
          strokeDasharray="3 3"
          strokeWidth={1}
        />
        {spotPrice && spotPrice >= minSpot && spotPrice <= maxSpot && (
          <line
            x1={toX(spotPrice)}
            y1={padY}
            x2={toX(spotPrice)}
            y2={h - padY}
            className="stroke-sky-600 dark:stroke-sky-400"
            strokeDasharray="2 2"
            strokeWidth={1.25}
          />
        )}
        <path
          d={pathD}
          fill="none"
          className="stroke-teal-700 dark:stroke-teal-400"
          strokeWidth={2}
        />
        {hovered && (
          <circle
            cx={toX(hovered.spot)}
            cy={toY(hovered.pnl)}
            r={3.5}
            fill={hovered.pnl >= 0 ? "#059669" : "#e11d48"}
          />
        )}
      </svg>
    </div>
  );
}
