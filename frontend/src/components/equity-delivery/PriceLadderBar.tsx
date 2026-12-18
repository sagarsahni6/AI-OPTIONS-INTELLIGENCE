"use client";

import React from "react";
import { formatInr } from "@/lib/format";

/**
 * SL → Entry → T1 → T2 price ladder with LTP marker.
 *
 * Every level is also rendered as a visible text chip (M11): the bar is
 * never hover-only information, and the whole figure carries a text
 * summary for assistive technology.
 */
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
  const ltpVsEntryPct = entry > 0 ? ((ltp - entry) / entry) * 100 : 0;
  const slDistPct = ltp > 0 ? ((ltp - stopLoss) / ltp) * 100 : 0;

  const summary = `Price ladder: stop-loss ${formatInr(stopLoss)}, entry ${formatInr(entry)}, last traded price ${formatInr(ltp)} (${ltpVsEntryPct >= 0 ? "+" : ""}${ltpVsEntryPct.toFixed(2)}% vs entry, ${slDistPct.toFixed(2)}% above stop-loss), target 1 ${formatInr(target1)}, target 2 ${formatInr(target2)}.`;

  return (
    <div className="w-44 space-y-1.5" role="img" aria-label={summary}>
      <div className="relative h-2 rounded-full bg-terminal-border/60 overflow-visible" aria-hidden="true">
        <div
          className="absolute top-0 bottom-0 rounded-l-full bg-rose-500/35"
          style={{ left: `${slPos}%`, width: `${Math.max(2, entryPos - slPos)}%` }}
        />
        <div
          className="absolute top-0 bottom-0 rounded-r-full bg-emerald-500/30"
          style={{ left: `${entryPos}%`, width: `${Math.max(2, 100 - entryPos)}%` }}
        />
        <span
          title={`T1 ${formatInr(target1)}`}
          className="absolute -top-0.5 w-0.5 h-3 bg-emerald-500/80"
          style={{ left: `${t1Pos}%` }}
        />
        <span
          title={`Entry ${formatInr(entry)}`}
          className="absolute -top-0.5 w-0.5 h-3 bg-sky-500/90"
          style={{ left: `${entryPos}%` }}
        />
        <span
          title={`LTP ${formatInr(ltp)}`}
          className={`absolute -top-1 w-2.5 h-4 rounded-sm border border-white dark:border-slate-950 shadow ${
            inProfit ? "bg-emerald-500" : "bg-rose-500"
          }`}
          style={{ left: `calc(${ltpPos}% - 5px)` }}
        />
      </div>
      {/* Labelled level chips: readable without hover or pointer (M11). */}
      <div className="flex flex-wrap gap-1 text-[10px] font-mono tabular-nums" aria-hidden="true">
        <span className="rounded border border-rose-500/40 bg-rose-500/10 px-1 py-0.5 text-rose-700 dark:text-rose-300">
          SL {formatInr(stopLoss, 0)}
        </span>
        <span className="rounded border border-sky-500/40 bg-sky-500/10 px-1 py-0.5 text-sky-700 dark:text-sky-300">
          Entry {formatInr(entry, 0)}
        </span>
        <span
          className={`rounded border px-1 py-0.5 font-semibold ${
            inProfit
              ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
              : "border-rose-500/40 bg-rose-500/10 text-rose-700 dark:text-rose-300"
          }`}
        >
          LTP {formatInr(ltp, 0)} ({ltpVsEntryPct >= 0 ? "+" : ""}
          {ltpVsEntryPct.toFixed(1)}%)
        </span>
        <span className="rounded border border-emerald-500/40 bg-emerald-500/10 px-1 py-0.5 text-emerald-700 dark:text-emerald-300">
          T1 {formatInr(target1, 0)}
        </span>
        <span className="rounded border border-emerald-500/40 bg-emerald-500/10 px-1 py-0.5 text-emerald-700 dark:text-emerald-300">
          T2 {formatInr(target2, 0)}
        </span>
      </div>
      <div className="text-[10px] font-mono text-terminal-muted" aria-hidden="true">
        SL distance {slDistPct.toFixed(2)}% below LTP
      </div>
    </div>
  );
}
