"use client";

import React from "react";

export function PriceLadderBar({
  stopLoss,
  entry,
  ltp,
  target1,
  target2,
}: {
  stopLoss: number;
  entry: number;
  ltp: number;
  target1: number;
  target2: number;
}) {
  const minPx = Math.min(stopLoss, entry, ltp) * 0.995;
  const maxPx = Math.max(target2, target1, ltp, entry) * 1.005;
  const span = Math.max(0.01, maxPx - minPx);
  const pct = (px: number) => Math.max(0, Math.min(100, ((px - minPx) / span) * 100));

  const slPos = pct(stopLoss);
  const entryPos = pct(entry);
  const ltpPos = pct(ltp);
  const t1Pos = pct(target1);
  const inProfit = ltp >= entry;

  return (
    <div className="w-36 space-y-1">
      <div className="relative h-2 rounded-full bg-terminal-border/60 overflow-visible">
        <div
          className="absolute top-0 bottom-0 rounded-l-full bg-rose-500/35"
          style={{ left: `${slPos}%`, width: `${Math.max(2, entryPos - slPos)}%` }}
        />
        <div
          className="absolute top-0 bottom-0 rounded-r-full bg-emerald-500/30"
          style={{ left: `${entryPos}%`, width: `${Math.max(2, 100 - entryPos)}%` }}
        />
        <span
          title={`T1 ₹${target1.toFixed(1)}`}
          className="absolute -top-0.5 w-0.5 h-3 bg-emerald-500/80"
          style={{ left: `${t1Pos}%` }}
        />
        <span
          title={`LTP ₹${ltp.toFixed(1)}`}
          className={`absolute -top-1 w-2.5 h-4 rounded-sm border border-white dark:border-slate-950 shadow ${
            inProfit ? "bg-emerald-500" : "bg-rose-500"
          }`}
          style={{ left: `calc(${ltpPos}% - 5px)` }}
        />
      </div>
      <div className="flex justify-between text-[9px] font-mono text-terminal-muted">
        <span>SL {Math.round(stopLoss)}</span>
        <span>T2 {Math.round(target2)}</span>
      </div>
    </div>
  );
}
