"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import type { DataProvenance } from "@/types/trading";

interface WatchlistRow {
  exchange: string;
  token: string;
  trading_symbol: string;
  underlying_name: string;
  instrument_type: string;
  lot_size: number;
  tick_size: string;
  freeze_quantity: number | null;
  ltp: string;
  bid_price: string | null;
  ask_price: string | null;
  spread_pct: string | null;
  volume: number;
  quote_ts_utc: string;
  provenance: DataProvenance;
}

export default function WatchlistPage() {
  const [rows, setRows] = useState<WatchlistRow[]>([]);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to load live/simulated F&O watchlist specs.");
      return;
    }
    apiRequest<WatchlistRow[]>("/market/watchlist")
      .then(setRows)
      .catch((e) => setNotice(e instanceof Error ? e.message : "Failed to load watchlist"));
  }, []);

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="border-b border-terminal-border pb-3">
          <h1 className="text-lg font-semibold text-white">Eligible F&amp;O Watchlist</h1>
          <p className="text-xs text-terminal-muted">
            Dynamic contract specs, exchange lot sizes, freeze limits, spreads, and freshness
          </p>
        </div>

        {notice && (
          <div className="rounded border border-amber-500/40 bg-amber-500/10 text-amber-200 px-3 py-2 text-xs">
            {notice}
          </div>
        )}

        <div className="rounded-lg border border-terminal-border bg-terminal-panel overflow-x-auto">
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="bg-terminal-bg/60 text-terminal-muted border-b border-terminal-border">
              <tr>
                <th className="px-3 py-2">Symbol</th>
                <th className="px-3 py-2">Type</th>
                <th className="px-3 py-2">Lot</th>
                <th className="px-3 py-2">Freeze</th>
                <th className="px-3 py-2">LTP</th>
                <th className="px-3 py-2">Bid / Ask</th>
                <th className="px-3 py-2">Spread %</th>
                <th className="px-3 py-2">Volume</th>
                <th className="px-3 py-2">Provenance</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border/60">
              {rows.length === 0 ? (
                <tr>
                  <td colSpan={9} className="px-3 py-6 text-center text-terminal-muted">
                    No instruments loaded.
                  </td>
                </tr>
              ) : (
                rows.map((r) => (
                  <tr key={r.token} className="hover:bg-terminal-surface/50">
                    <td className="px-3 py-2 font-semibold text-white">{r.trading_symbol}</td>
                    <td className="px-3 py-2 text-terminal-muted">{r.instrument_type}</td>
                    <td className="px-3 py-2">{r.lot_size}</td>
                    <td className="px-3 py-2">{r.freeze_quantity ?? "-"}</td>
                    <td className="px-3 py-2 text-sky-300">{r.ltp}</td>
                    <td className="px-3 py-2">
                      {r.bid_price ?? "-"} / {r.ask_price ?? "-"}
                    </td>
                    <td className="px-3 py-2">{r.spread_pct ?? "-"}%</td>
                    <td className="px-3 py-2">{r.volume.toLocaleString()}</td>
                    <td className="px-3 py-2">
                      <ProvenanceBadge label={r.provenance} />
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>
    </AppShell>
  );
}
