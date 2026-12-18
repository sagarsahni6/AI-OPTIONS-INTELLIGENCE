"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { LogIn, RefreshCw, Search } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { EmptyState, PageHeader } from "@/components/common/TerminalUI";
import { Button, PanelError, SkeletonRows, StaleChip, StatusPill } from "@/components/common/ui";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatInr, formatIstTime, formatNumber } from "@/lib/format";
import { usePolling } from "@/lib/polling";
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
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const [lastFetchAt, setLastFetchAt] = useState<number | null>(null);

  const handleQuoteStream = useCallback((msg: LiveStreamMessage) => {
    if (msg.channel !== "market:quotes") return;
    const p = msg.payload;
    const tok = p.token != null ? String(p.token) : null;
    const uName = typeof p.underlying_name === "string" ? p.underlying_name : null;
    if ((!tok && !uName) || p.ltp == null) return;
    const tsIso = String(p.quote_ts_utc ?? msg.ts_utc);
    setRows((prev) =>
      prev.map((r) => {
        const matchByToken = tok !== null && r.token === tok;
        const matchByIndex =
          r.instrument_type === "INDEX" && uName !== null && r.underlying_name === uName;
        if (!matchByToken && !matchByIndex) return r;
        return {
          ...r,
          ltp: String(p.ltp),
          bid_price:
            p.bid_price !== undefined
              ? p.bid_price !== null
                ? String(p.bid_price)
                : null
              : r.bid_price,
          ask_price:
            p.ask_price !== undefined
              ? p.ask_price !== null
                ? String(p.ask_price)
                : null
              : r.ask_price,
          spread_pct:
            p.spread_pct !== undefined
              ? p.spread_pct !== null
                ? String(p.spread_pct)
                : null
              : r.spread_pct,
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
      setAuthenticated(false);
      setLoading(false);
      return;
    }
    setAuthenticated(true);
    try {
      const data = await apiRequest<WatchlistRow[]>("/market/watchlist");
      setRows(data);
      setLastFetchAt(Date.now());
      setError(null);
    } catch (e) {
      // Keep last rows (dimmed below); never present a failure as "no data".
      setError(e instanceof Error ? e.message : "Failed to load watchlist");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
  }, []);

  usePolling(refresh, 15000, { enabled: authenticated !== null, runImmediately: true });

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return rows;
    return rows.filter(
      (r) =>
        r.trading_symbol.toLowerCase().includes(q) ||
        r.underlying_name.toLowerCase().includes(q) ||
        r.instrument_type.toLowerCase().includes(q)
    );
  }, [rows, query]);

  // H22: header freshness uses the newest row timestamp, never data[0].
  const newestTickMs = useMemo(() => {
    let newest: number | null = null;
    for (const r of rows) {
      const t = Date.parse(r.quote_ts_utc);
      if (Number.isFinite(t) && (newest === null || t > newest)) newest = t;
    }
    return newest;
  }, [rows]);

  const stale = error !== null && rows.length > 0;

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Eligible F&O Watchlist"
          subtitle="Dynamic contract specs, exchange lot sizes, freeze limits, spreads, and freshness"
          badge={
            <>
              <StatusPill tone={wsConnected ? "profit" : "neutral"}>
                {wsConnected ? "WS LIVE" : "REST"}
              </StatusPill>
              <StaleChip updatedAt={newestTickMs} />
              {newestTickMs && (
                <span className="text-[11px] font-mono text-terminal-muted">
                  Newest tick {formatIstTime(newestTickMs)}
                </span>
              )}
            </>
          }
          actions={
            <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
              <div className="relative flex-1 min-w-[160px] sm:flex-none">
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
                  className="terminal-input pl-8 text-xs w-full sm:w-64 min-h-[40px]"
                />
              </div>
              <Button variant="outline" busy={loading} onClick={() => void refresh()}>
                <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} aria-hidden="true" />
                Refresh
              </Button>
            </div>
          }
        />

        {authenticated === false && (
          <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-terminal-secondary max-w-xl">
              Sign in to load live/simulated F&amp;O watchlist specs. No placeholder instruments
              are shown while signed out.
            </p>
            <Link
              href="/login?next=/watchlist"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md bg-sky-700 hover:bg-sky-800 px-4 py-2 text-xs font-semibold text-white transition-colors"
            >
              <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
              Sign in to view watchlist
            </Link>
          </div>
        )}

        {error && rows.length === 0 && authenticated && (
          <PanelError message={`Watchlist unavailable: ${error}`} onRetry={() => void refresh()} />
        )}
        {stale && (
          <div className="flex flex-wrap items-center gap-2 text-xs text-amber-800">
            <span>
              Refresh failed ({error}) — showing last data fetched at {formatIstTime(lastFetchAt)}.
              Per-row ages below show how old each quote is.
            </span>
            <Button variant="outline" onClick={() => void refresh()}>
              Retry
            </Button>
          </div>
        )}

        {loading && rows.length === 0 && authenticated ? (
          <SkeletonRows rows={8} />
        ) : authenticated && rows.length === 0 && !error ? (
          <EmptyState
            title="No instruments loaded"
            description="The watchlist feed returned no eligible F&O instruments."
            action={
              <Button variant="outline" onClick={() => void refresh()}>
                Retry
              </Button>
            }
          />
        ) : authenticated && filtered.length === 0 && rows.length > 0 ? (
          <EmptyState
            title="No instruments match the current filter"
            description={`Nothing matches “${query}”. Clear the filter to see all ${rows.length} instruments.`}
            action={
              <Button variant="outline" onClick={() => setQuery("")}>
                Clear filter
              </Button>
            }
          />
        ) : authenticated ? (
          <div className={`terminal-card overflow-x-auto ${stale ? "opacity-60" : ""}`}>
            <p className="px-3 pt-2 text-[11px] text-terminal-muted sm:hidden">
              Scroll horizontally to see all columns →
            </p>
            <table className="w-full min-w-[980px] text-left text-xs font-mono tabular-nums">
              <caption className="sr-only">
                Eligible F&amp;O instruments with lot sizes, freeze limits, last traded price,
                bid/ask, spread, volume and per-row quote age
              </caption>
              <thead className="terminal-table-head">
                <tr>
                  <th scope="col" className="px-3 py-2.5 sticky left-0 bg-terminal-panel z-10">
                    Symbol
                  </th>
                  <th scope="col" className="px-3 py-2.5">Type</th>
                  <th scope="col" className="px-3 py-2.5">Lot</th>
                  <th scope="col" className="px-3 py-2.5">Freeze</th>
                  <th scope="col" className="px-3 py-2.5">LTP</th>
                  <th scope="col" className="px-3 py-2.5">Bid / Ask</th>
                  <th scope="col" className="px-3 py-2.5">Spread %</th>
                  <th scope="col" className="px-3 py-2.5">Volume</th>
                  <th scope="col" className="px-3 py-2.5">Quote age</th>
                  <th scope="col" className="px-3 py-2.5">Provenance</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-terminal-border">
                {filtered.map((r) => {
                  const wideSpread = r.spread_pct !== null && Number(r.spread_pct) > 1.5;
                  const rowTs = Date.parse(r.quote_ts_utc);
                  return (
                    <tr key={r.token} className="hover:bg-terminal-surface/60 transition-colors">
                      <th
                        scope="row"
                        className="px-3 py-2 font-semibold text-terminal-text sticky left-0 bg-terminal-panel"
                      >
                        {r.trading_symbol}
                      </th>
                      <td className="px-3 py-2 text-terminal-muted">{r.instrument_type}</td>
                      <td className="px-3 py-2 text-terminal-secondary">{r.lot_size}</td>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {r.freeze_quantity ?? "—"}
                      </td>
                      <td className="px-3 py-2 text-terminal-text font-semibold">
                        {formatInr(r.ltp)}
                      </td>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {formatInr(r.bid_price, 2, { fallback: "—" })} /{" "}
                        {formatInr(r.ask_price, 2, { fallback: "—" })}
                      </td>
                      <td className="px-3 py-2">
                        <span className="inline-flex flex-wrap items-center gap-1.5">
                          <span className={wideSpread ? "text-amber-700 font-semibold" : "text-terminal-secondary"}>
                            {r.spread_pct !== null ? `${formatNumber(r.spread_pct, 2)}%` : "—"}
                          </span>
                          {wideSpread && <StatusPill tone="warn">Wide spread</StatusPill>}
                        </span>
                      </td>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {formatNumber(r.volume, 0)}
                      </td>
                      <td className="px-3 py-2">
                        <span className="inline-flex flex-col gap-0.5">
                          <StaleChip updatedAt={Number.isFinite(rowTs) ? rowTs : null} />
                          <span className="text-[10px] text-terminal-muted">
                            {Number.isFinite(rowTs) ? formatIstTime(rowTs) : "timestamp unavailable"}
                          </span>
                        </span>
                      </td>
                      <td className="px-3 py-2">
                        <ProvenanceBadge label={r.provenance} />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : null}
      </div>
    </AppShell>
  );
}
