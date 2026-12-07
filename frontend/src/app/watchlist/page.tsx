"use client";

import React, { useCallback, useEffect, useState } from "react";
import { RefreshCw, Search } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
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
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [lastTickIst, setLastTickIst] = useState<string | null>(null);

  const handleQuoteStream = useCallback((msg: LiveStreamMessage) => {
    if (msg.channel !== "market:quotes") return;
    const p = msg.payload;
    const tok = p.token != null ? String(p.token) : null;
    const uName = typeof p.underlying_name === "string" ? p.underlying_name : null;
    if ((!tok && !uName) || p.ltp == null) return;
    const tsIso = String(p.quote_ts_utc ?? msg.ts_utc);
    setLastTickIst(
      new Intl.DateTimeFormat("en-IN", {
        timeZone: "Asia/Kolkata",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      }).format(new Date(tsIso))
    );
    setRows((prev) =>
      prev.map((r) => {
        const matchByToken = tok !== null && r.token === tok;
        const matchByIndex = r.instrument_type === "INDEX" && uName !== null && r.underlying_name === uName;
        if (!matchByToken && !matchByIndex) return r;
        return {
          ...r,
          ltp: String(p.ltp),
          bid_price: p.bid_price !== undefined ? (p.bid_price !== null ? String(p.bid_price) : null) : r.bid_price,
          ask_price: p.ask_price !== undefined ? (p.ask_price !== null ? String(p.ask_price) : null) : r.ask_price,
          spread_pct: p.spread_pct !== undefined ? (p.spread_pct !== null ? String(p.spread_pct) : null) : r.spread_pct,
          volume: p.volume != null ? Number(p.volume) : r.volume,
          quote_ts_utc: tsIso,
          provenance: (p.provenance as DataProvenance) || r.provenance,
        };
      })
    );
  }, []);

  const { connected: wsConnected } = useLiveStream(["market:quotes"], {
    onMessage: handleQuoteStream,
  });

  const refresh = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to load live/simulated F&O watchlist specs.");
      return;
    }
    setLoading(true);
    try {
      const data = await apiRequest<WatchlistRow[]>("/market/watchlist");
      setRows(data);
      if (data.length > 0 && data[0].quote_ts_utc) {
        setLastTickIst(
          new Intl.DateTimeFormat("en-IN", {
            timeZone: "Asia/Kolkata",
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
            hour12: false,
          }).format(new Date(data[0].quote_ts_utc))
        );
      }
      setNotice(null);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Failed to load watchlist");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => {
      if (getStoredAccessToken()) {
        apiRequest<WatchlistRow[]>("/market/watchlist").then(setRows).catch(() => {});
      }
    }, 15000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const filtered = rows.filter((r) => {
    const q = query.trim().toLowerCase();
    if (!q) return true;
    return (
      r.trading_symbol.toLowerCase().includes(q) ||
      r.underlying_name.toLowerCase().includes(q) ||
      r.instrument_type.toLowerCase().includes(q)
    );
  });

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Eligible F&O Watchlist"
          subtitle="Dynamic contract specs, exchange lot sizes, freeze limits, spreads, and freshness"
          badge={
            <>
              <span
                className={`text-[10px] font-mono font-semibold px-2 py-0.5 rounded border ${
                  wsConnected
                    ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                    : "border-slate-200 bg-slate-100 text-slate-700"
                }`}
              >
                {wsConnected ? "WS LIVE" : "REST"}
              </span>
              {lastTickIst && (
                <span className="text-[10px] font-mono text-terminal-muted">
                  Tick {lastTickIst} IST
                </span>
              )}
            </>
          }
          actions={
            <div className="flex items-center gap-2">
              <div className="relative">
                <Search
                  className="w-3.5 h-3.5 text-terminal-muted absolute left-2.5 top-1/2 -translate-y-1/2"
                  aria-hidden="true"
                />
                <input
                  type="search"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="Filter symbol or type..."
                  aria-label="Filter watchlist"
                  className="terminal-input pl-8 text-xs w-52"
                />
              </div>
              <button
                type="button"
                onClick={refresh}
                disabled={loading}
                aria-label="Refresh watchlist"
                className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface text-xs font-medium text-terminal-secondary"
              >
                <RefreshCw
                  className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`}
                  aria-hidden="true"
                />
                <span>Refresh</span>
              </button>
            </div>
          }
        />

        {notice && <NoticeBanner message={notice} tone="warning" />}

        <div className="terminal-card overflow-x-auto">
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="terminal-table-head">
              <tr>
                <th className="px-3 py-2.5">Symbol</th>
                <th className="px-3 py-2.5">Type</th>
                <th className="px-3 py-2.5">Lot</th>
                <th className="px-3 py-2.5">Freeze</th>
                <th className="px-3 py-2.5">LTP</th>
                <th className="px-3 py-2.5">Bid / Ask</th>
                <th className="px-3 py-2.5">Spread %</th>
                <th className="px-3 py-2.5">Volume</th>
                <th className="px-3 py-2.5">Provenance</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border">
              {filtered.length === 0 ? (
                <tr>
                  <td colSpan={9} className="px-3 py-8 text-center text-terminal-muted font-sans">
                    {rows.length === 0
                      ? "No instruments loaded."
                      : "No instruments match the current filter."}
                  </td>
                </tr>
              ) : (
                filtered.map((r) => {
                  const wideSpread = r.spread_pct !== null && Number(r.spread_pct) > 1.5;
                  return (
                    <tr key={r.token} className="hover:bg-terminal-surface/60 transition-colors">
                      <td className="px-3 py-2 font-semibold text-terminal-text">
                        {r.trading_symbol}
                      </td>
                      <td className="px-3 py-2 text-terminal-muted">{r.instrument_type}</td>
                      <td className="px-3 py-2 text-terminal-secondary">{r.lot_size}</td>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {r.freeze_quantity ?? "-"}
                      </td>
                      <td className="px-3 py-2 text-sky-700 font-semibold">{r.ltp}</td>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {r.bid_price ?? "-"} / {r.ask_price ?? "-"}
                      </td>
                      <td
                        className={`px-3 py-2 ${
                          wideSpread ? "text-amber-700 font-semibold" : "text-terminal-secondary"
                        }`}
                      >
                        {r.spread_pct ?? "-"}%
                      </td>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {r.volume.toLocaleString()}
                      </td>
                      <td className="px-3 py-2">
                        <ProvenanceBadge label={r.provenance} />
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>
    </AppShell>
  );
}
