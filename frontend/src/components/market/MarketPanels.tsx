"use client";

/**
 * Live Market panels (Tier C) + watchlist strip + strike ladder.
 * Every panel has an honest UNAVAILABLE state; FII/DII is end-of-day and is
 * never dressed as live.
 */
import React, { useEffect, useRef, useState } from "react";
import { SkeletonRows, StatusPill } from "@/components/common/ui";
import { SectionHeader } from "@/components/common/ui";
import { formatIstDateTime, formatNumber } from "@/lib/format";
import { sparklinePoints } from "@/lib/chart-advance";
import type {
  BreadthData,
  FiiDiiData,
  Mover,
  StrikeLadder as StrikeLadderData,
  UpcomingEvent,
  VixData,
} from "./types";

export function Unavailable({ label, reason }: { label: string; reason?: string | null }) {
  return (
    <div className="rounded-md border border-terminal-border bg-terminal-bg p-3 text-xs font-mono">
      <StatusPill tone="warn">UNAVAILABLE</StatusPill>
      <p className="mt-1.5 text-terminal-muted">
        {label}
        {reason ? ` — ${reason}` : " — the endpoint returned no data."}
      </p>
    </div>
  );
}

export function Sparkline({ values, positive }: { values: number[]; positive: boolean }) {
  const pts = sparklinePoints(values, 64, 20);
  if (!pts) return <span className="text-terminal-muted text-data">no series</span>;
  return (
    <svg width={64} height={20} aria-hidden="true" className="shrink-0">
      <polyline
        points={pts}
        fill="none"
        stroke={positive ? "rgb(var(--profit-solid))" : "rgb(var(--loss-solid))"}
        strokeWidth={1.5}
      />
    </svg>
  );
}

/* ---------------- Watchlist strip + symbol search ---------------- */

export interface WatchlistEntry {
  symbol: string;
  ltp: number | null;
  change_pct: number | null;
  sparkline: number[];
}

export function WatchlistStrip({
  entries,
  activeSymbol,
  onSelect,
  searchQuery,
  onSearchQuery,
  searchResults,
  searching,
  searchError,
}: {
  entries: WatchlistEntry[];
  activeSymbol: string;
  onSelect: (symbol: string) => void;
  searchQuery: string;
  onSearchQuery: (q: string) => void;
  searchResults: string[];
  searching: boolean;
  searchError: string | null;
}) {
  const listRef = useRef<HTMLDivElement | null>(null);
  const [highlight, setHighlight] = useState(0);
  useEffect(() => setHighlight(0), [searchResults]);

  const onSearchKey = (e: React.KeyboardEvent) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setHighlight((h) => Math.min(h + 1, Math.max(0, searchResults.length - 1)));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setHighlight((h) => Math.max(h - 1, 0));
    } else if (e.key === "Enter" && searchResults[highlight]) {
      e.preventDefault();
      onSelect(searchResults[highlight]);
      onSearchQuery("");
    } else if (e.key === "Escape") {
      onSearchQuery("");
    }
  };

  // Keyboard symbol switching: [ / ] cycle the strip (when not typing).
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable)) return;
      if (e.key !== "[" && e.key !== "]") return;
      if (entries.length === 0) return;
      const idx = entries.findIndex((en) => en.symbol === activeSymbol);
      const next =
        e.key === "]"
          ? entries[(idx + 1 + entries.length) % entries.length]
          : entries[(idx - 1 + entries.length) % entries.length];
      if (next) onSelect(next.symbol);
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [entries, activeSymbol, onSelect]);

  return (
    <section aria-label="Watchlist" className="terminal-card p-3 space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-xs font-mono font-bold text-terminal-text">Watchlist</h2>
        <span className="text-data text-terminal-muted">[ ] keys switch symbol</span>
        <div className="relative ml-auto w-full sm:w-64">
          <label htmlFor="symbol-search" className="sr-only">
            Search instruments
          </label>
          <input
            id="symbol-search"
            type="search"
            value={searchQuery}
            onChange={(e) => onSearchQuery(e.target.value)}
            onKeyDown={onSearchKey}
            placeholder="Search symbol…"
            autoComplete="off"
            role="combobox"
            aria-expanded={searchQuery.length > 0}
            aria-controls="symbol-search-results"
            aria-activedescendant={searchResults[highlight] ? `sym-opt-${highlight}` : undefined}
            className="min-h-[40px] w-full rounded-md border border-terminal-border-strong bg-terminal-bg px-3 py-2 text-xs font-mono text-terminal-text"
          />
          {searchQuery.length > 0 && (
            <div
              id="symbol-search-results"
              role="listbox"
              aria-label="Instrument search results"
              className="absolute right-0 z-30 mt-1 max-h-56 w-full overflow-y-auto rounded-md border border-terminal-border bg-terminal-panel shadow-lg"
            >
              {searching ? (
                <p className="p-2 text-xs font-mono text-terminal-muted" role="status">Searching…</p>
              ) : searchError ? (
                <p className="p-2 text-xs font-mono text-warn">Search unavailable: {searchError}</p>
              ) : searchResults.length === 0 ? (
                <p className="p-2 text-xs font-mono text-terminal-muted">No instruments match “{searchQuery}”.</p>
              ) : (
                searchResults.map((s, i) => (
                  <button
                    key={s}
                    id={`sym-opt-${i}`}
                    role="option"
                    aria-selected={i === highlight}
                    type="button"
                    className={`block min-h-[40px] w-full px-3 py-2 text-left text-xs font-mono ${
                      i === highlight ? "bg-info-bg text-info" : "text-terminal-text hover:bg-terminal-surface"
                    }`}
                    onClick={() => {
                      onSelect(s);
                      onSearchQuery("");
                    }}
                  >
                    {s}
                  </button>
                ))
              )}
            </div>
          )}
        </div>
      </div>
      {entries.length === 0 ? (
        <p className="text-xs font-mono text-terminal-muted">
          Watchlist unavailable — sign in or check the watchlist feed. Index symbols above still work.
        </p>
      ) : (
        <div ref={listRef} className="flex gap-2 overflow-x-auto pb-1" aria-label="Watchlist symbols">
          {entries.map((en) => {
            const positive = (en.change_pct ?? 0) >= 0;
            return (
              <button
                key={en.symbol}
                type="button"
                aria-pressed={en.symbol === activeSymbol}
                onClick={() => onSelect(en.symbol)}
                className={`min-h-[44px] shrink-0 rounded-md border px-2.5 py-1.5 text-left font-mono ${
                  en.symbol === activeSymbol
                    ? "border-info-border bg-info-bg"
                    : "border-terminal-border bg-terminal-bg hover:bg-terminal-surface"
                }`}
              >
                <span className="flex items-center gap-2">
                  <span className="text-xs font-bold text-terminal-text">{en.symbol}</span>
                  <Sparkline values={en.sparkline} positive={positive} />
                </span>
                <span className="mt-0.5 flex items-center gap-2 text-data tabular-nums">
                  <span className="text-terminal-secondary">
                    {en.ltp !== null ? formatNumber(en.ltp, 2) : "—"}
                  </span>
                  <span className={en.change_pct === null ? "text-terminal-muted" : positive ? "text-profit" : "text-loss"}>
                    {en.change_pct === null ? "—" : `${positive ? "+" : ""}${en.change_pct.toFixed(2)}%`}
                  </span>
                </span>
              </button>
            );
          })}
        </div>
      )}
    </section>
  );
}

/* ---------------- Breadth heatmap ---------------- */

function tileClass(changePct: number | null): string {
  if (changePct === null) return "bg-terminal-surface text-terminal-muted";
  if (changePct >= 2) return "bg-profit-solid text-white";
  if (changePct >= 0.5) return "bg-profit-bg text-profit";
  if (changePct > -0.5) return "bg-terminal-surface text-terminal-secondary";
  if (changePct > -2) return "bg-loss-bg text-loss";
  return "bg-loss-solid text-white";
}

export function BreadthPanel({
  data,
  error,
  loading,
  onSelect,
}: {
  data: BreadthData | null;
  error: string | null;
  loading: boolean;
  onSelect: (symbol: string) => void;
}) {
  return (
    <section aria-label="Market breadth" className="terminal-card p-4 space-y-2.5">
      <SectionHeader title="Breadth (NIFTY constituents)" />
      {loading && !data ? (
        <SkeletonRows rows={3} />
      ) : !data || data.tiles.length === 0 ? (
        <Unavailable label="Breadth heatmap" reason={error} />
      ) : (
        <>
          <p className="text-xs font-mono tabular-nums text-terminal-secondary">
            <span className="text-profit font-semibold">Advances {data.advances ?? "—"}</span>
            {" · "}
            <span className="text-loss font-semibold">Declines {data.declines ?? "—"}</span>
            {" · "}Unchanged {data.unchanged ?? "—"}
            {data.as_of && <span className="text-terminal-muted"> · as of {formatIstDateTime(data.as_of)}</span>}
            {data.stale_seconds !== null && data.stale_seconds > 180 && (
              <StatusPill tone="warn" className="ml-2">stale {Math.round(data.stale_seconds / 60)}m</StatusPill>
            )}
          </p>
          <div className="grid grid-cols-4 sm:grid-cols-5 gap-1">
            {data.tiles.map((t) => (
              <button
                key={t.symbol}
                type="button"
                onClick={() => onSelect(t.symbol)}
                aria-label={`${t.symbol} ${t.change_pct === null ? "change unavailable" : `${t.change_pct.toFixed(2)} percent`}. Chart it.`}
                className={`min-h-[44px] rounded px-1 py-1 text-center font-mono ${tileClass(t.change_pct)}`}
              >
                <span className="block truncate text-data font-bold">{t.symbol}</span>
                <span className="block text-data tabular-nums">
                  {t.change_pct === null ? "—" : `${t.change_pct >= 0 ? "+" : ""}${t.change_pct.toFixed(2)}%`}
                </span>
              </button>
            ))}
          </div>
        </>
      )}
    </section>
  );
}

/* ---------------- Movers ---------------- */

export function MoversPanel({
  movers,
  asOf,
  error,
  loading,
  onSelect,
}: {
  movers: Mover[];
  asOf: string | null;
  error: string | null;
  loading: boolean;
  onSelect: (symbol: string) => void;
}) {
  return (
    <section aria-label="Top movers" className="terminal-card p-4 space-y-2.5">
      <SectionHeader title="Top movers" />
      {loading && movers.length === 0 ? (
        <SkeletonRows rows={3} />
      ) : movers.length === 0 ? (
        <Unavailable label="Movers" reason={error} />
      ) : (
        <>
          {asOf && <p className="text-data font-mono text-terminal-muted">as of {formatIstDateTime(asOf)}</p>}
          <ul className="divide-y divide-terminal-border">
            {movers.slice(0, 12).map((m, i) => {
              const positive = (m.change_pct ?? 0) >= 0;
              return (
                <li key={`${m.symbol}-${m.kind}-${i}`}>
                  <button
                    type="button"
                    onClick={() => onSelect(m.symbol)}
                    className="flex min-h-[44px] w-full items-center gap-2 py-1.5 text-left font-mono hover:bg-terminal-surface rounded px-1"
                  >
                    <span className="w-24 truncate text-xs font-bold text-terminal-text">{m.symbol}</span>
                    {m.kind && <StatusPill tone="neutral">{m.kind}</StatusPill>}
                    <Sparkline values={m.sparkline} positive={positive} />
                    <span className="ml-auto text-xs tabular-nums text-terminal-secondary">
                      {m.ltp !== null ? formatNumber(m.ltp, 2) : "—"}
                    </span>
                    <span className={`w-16 text-right text-xs font-semibold tabular-nums ${m.change_pct === null ? "text-terminal-muted" : positive ? "text-profit" : "text-loss"}`}>
                      {m.change_pct === null ? "—" : `${positive ? "+" : ""}${m.change_pct.toFixed(2)}%`}
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
        </>
      )}
    </section>
  );
}

/* ---------------- VIX gauge ---------------- */

export function VixPanel({ data, error, loading }: { data: VixData | null; error: string | null; loading: boolean }) {
  const level = data?.level ?? null;
  // Gauge scale 8–40 (India VIX practical range); clamp, label honestly.
  const pct = level === null ? 0 : Math.min(100, Math.max(0, ((level - 8) / 32) * 100));
  return (
    <section aria-label="India VIX" className="terminal-card p-4 space-y-2.5">
      <SectionHeader title="India VIX" />
      {loading && !data ? (
        <SkeletonRows rows={2} />
      ) : level === null ? (
        <Unavailable label="VIX" reason={error} />
      ) : (
        <div className="space-y-2 font-mono">
          <p className="text-2xl font-bold tabular-nums text-terminal-text">
            {formatNumber(level, 2)}
            {data?.change_pct !== null && data?.change_pct !== undefined && (
              <span className={`ml-2 text-xs font-semibold ${data.change_pct >= 0 ? "text-loss" : "text-profit"}`}>
                {data.change_pct >= 0 ? "+" : ""}
                {data.change_pct.toFixed(2)}% today
              </span>
            )}
          </p>
          <div
            className="h-2.5 w-full rounded bg-terminal-surface"
            role="meter"
            aria-label="India VIX level"
            aria-valuemin={8}
            aria-valuemax={40}
            aria-valuenow={Math.round(level * 100) / 100}
            aria-valuetext={`${formatNumber(level, 2)} on an 8 to 40 scale`}
          >
            <div
              className={`h-2.5 rounded ${level >= 20 ? "bg-loss-solid" : level >= 15 ? "bg-warn-solid" : "bg-profit-solid"}`}
              style={{ width: `${pct}%` }}
            />
          </div>
          <p className="text-data text-terminal-muted">
            {data?.ivp !== null && data?.ivp !== undefined ? `IV percentile ${formatNumber(data.ivp, 0)} · ` : ""}
            {data?.regime ?? (level >= 20 ? "High volatility regime — option premium is rich, moves are fast." : level >= 15 ? "Elevated volatility." : "Calm volatility regime.")}
            {data?.as_of ? ` · as of ${formatIstDateTime(data.as_of)}` : ""}
          </p>
        </div>
      )}
    </section>
  );
}

/* ---------------- FII / DII (end-of-day) ---------------- */

export function FiiDiiPanel({ data, error, loading }: { data: FiiDiiData | null; error: string | null; loading: boolean }) {
  return (
    <section aria-label="FII DII flows" className="terminal-card p-4 space-y-2.5">
      <SectionHeader title="FII / DII" />
      <p className="text-data font-mono text-terminal-muted">
        <StatusPill tone="warn">END-OF-DAY</StatusPill>{" "}
        Participant flow data is published after the close — there is no live FII ticker.
      </p>
      {loading && !data ? (
        <SkeletonRows rows={2} />
      ) : !data || data.rows.length === 0 ? (
        <Unavailable label="FII/DII flows" reason={error} />
      ) : (
        <div className="space-y-1.5 font-mono text-xs">
          {data.as_of && <p className="text-terminal-muted">As of {data.as_of}</p>}
          {data.rows.map((r) => (
            <p key={r.label} className="flex items-center justify-between gap-2 tabular-nums">
              <span className="text-terminal-secondary">{r.label}</span>
              <span className={`font-semibold ${r.value === null ? "text-terminal-muted" : r.value >= 0 ? "text-profit" : "text-loss"}`}>
                {r.value === null ? "—" : `${r.value >= 0 ? "+" : ""}${formatNumber(r.value, 0)}`}
              </span>
            </p>
          ))}
        </div>
      )}
    </section>
  );
}

/* ---------------- Events countdown ---------------- */

export function EventsPanel({
  events,
  error,
  loading,
  nowMs,
}: {
  events: UpcomingEvent[];
  error: string | null;
  loading: boolean;
  nowMs: number | null;
}) {
  const upcoming = events
    .map((e) => ({ ...e, atMs: Date.parse(e.at) }))
    .filter((e) => Number.isFinite(e.atMs))
    .sort((a, b) => a.atMs - b.atMs)
    .slice(0, 6);
  const countdown = (atMs: number) => {
    if (nowMs === null) return "";
    const diff = atMs - nowMs;
    if (diff <= 0) return "now / passed";
    const mins = Math.floor(diff / 60000);
    if (mins < 60) return `in ${mins}m`;
    const hrs = Math.floor(mins / 60);
    if (hrs < 48) return `in ${hrs}h ${mins % 60}m`;
    return `in ${Math.floor(hrs / 24)}d ${hrs % 24}h`;
  };
  return (
    <section aria-label="Upcoming events" className="terminal-card p-4 space-y-2.5">
      <SectionHeader title="Event countdown" />
      {loading && upcoming.length === 0 ? (
        <SkeletonRows rows={2} />
      ) : upcoming.length === 0 ? (
        <Unavailable label="Upcoming events" reason={error} />
      ) : (
        <ul className="space-y-1.5 font-mono text-xs">
          {upcoming.map((e, i) => (
            <li key={`${e.at}-${i}`} className="flex flex-wrap items-center gap-2">
              {e.kind && <StatusPill tone="info">{e.kind}</StatusPill>}
              <span className="font-semibold text-terminal-text">{e.label}</span>
              <span className="text-terminal-muted">{formatIstDateTime(e.at)}</span>
              <span className="ml-auto font-semibold text-terminal-secondary tabular-nums">{countdown(e.atMs)}</span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

/* ---------------- Strike ladder ---------------- */

export function StrikeLadderPanel({
  ladder,
  error,
  loading,
  underlying,
  onHoverStrike,
  onSelectStrike,
  selected,
}: {
  ladder: StrikeLadderData | null;
  error: string | null;
  loading: boolean;
  underlying: string;
  onHoverStrike: (strike: number | null) => void;
  onSelectStrike: (strike: number, optionType: "CE" | "PE") => void;
  selected: { strike: number; optionType: "CE" | "PE" } | null;
}) {
  const rows = ladder?.rows ?? [];
  const spot = ladder?.spot ?? null;
  const near =
    spot !== null && rows.length > 0
      ? [...rows].sort((a, b) => Math.abs(a.strike - spot) - Math.abs(b.strike - spot)).slice(0, 15).sort((a, b) => a.strike - b.strike)
      : rows.slice(0, 15);
  const fmtOi = (v: number | null) => (v === null ? "—" : formatNumber(v, 0));
  return (
    <section aria-label="Strike ladder" className="terminal-card p-3 space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-xs font-mono font-bold text-terminal-text">
          Strike ladder · {underlying}
          {ladder?.expiry ? ` · ${ladder.expiry}` : ""}
        </h2>
        {spot !== null && (
          <span className="text-data font-mono text-terminal-secondary tabular-nums">spot {formatNumber(spot, 1)}</span>
        )}
        {ladder?.stale_seconds !== null && ladder?.stale_seconds !== undefined && ladder.stale_seconds > 180 && (
          <StatusPill tone="warn">stale {Math.round(ladder.stale_seconds / 60)}m</StatusPill>
        )}
      </div>
      <p className="text-data font-mono text-terminal-muted">
        Hover highlights the strike on the chart. Click CE/PE LTP to open its premium chart.
      </p>
      {loading && rows.length === 0 ? (
        <SkeletonRows rows={4} />
      ) : rows.length === 0 ? (
        <Unavailable label="Strike ladder" reason={error} />
      ) : (
        <div className="max-h-[420px] overflow-y-auto">
          <table className="w-full text-data font-mono tabular-nums">
            <caption className="sr-only">Strikes near spot with call and put open interest, change in OI and last traded price</caption>
            <thead>
              <tr className="text-terminal-muted">
                <th scope="col" className="py-1 text-right font-medium">CE LTP</th>
                <th scope="col" className="py-1 text-right font-medium">CE ΔOI</th>
                <th scope="col" className="py-1 text-right font-medium">CE OI</th>
                <th scope="col" className="py-1 text-center font-medium">Strike</th>
                <th scope="col" className="py-1 text-right font-medium">PE OI</th>
                <th scope="col" className="py-1 text-right font-medium">PE ΔOI</th>
                <th scope="col" className="py-1 text-right font-medium">PE LTP</th>
              </tr>
            </thead>
            <tbody>
              {near.map((r) => {
                const isAtm = spot !== null && Math.abs(r.strike - spot) === Math.min(...near.map((n) => Math.abs(n.strike - spot)));
                return (
                  <tr
                    key={r.strike}
                    className={`border-t border-terminal-border ${isAtm ? "bg-info-bg" : ""}`}
                    onMouseEnter={() => onHoverStrike(r.strike)}
                    onMouseLeave={() => onHoverStrike(null)}
                  >
                    <td className="py-0.5 text-right">
                      <button
                        type="button"
                        aria-pressed={selected?.strike === r.strike && selected?.optionType === "CE"}
                        onClick={() => onSelectStrike(r.strike, "CE")}
                        onFocus={() => onHoverStrike(r.strike)}
                        onBlur={() => onHoverStrike(null)}
                        className="min-h-[32px] rounded px-1 font-semibold text-terminal-text hover:bg-terminal-surface"
                        aria-label={`Chart ${underlying} ${r.strike} CE premium, LTP ${r.ce.ltp !== null ? formatNumber(r.ce.ltp, 2) : "—"}`}
                      >
                        {r.ce.ltp !== null ? formatNumber(r.ce.ltp, 2) : "—"}
                      </button>
                    </td>
                    <td className={`py-0.5 text-right ${r.ce.oi_change !== null && r.ce.oi_change < 0 ? "text-loss" : "text-terminal-secondary"}`}>{fmtOi(r.ce.oi_change)}</td>
                    <td className="py-0.5 text-right text-terminal-secondary">{fmtOi(r.ce.oi)}</td>
                    <th scope="row" className="py-0.5 text-center font-bold text-terminal-text">
                      {formatNumber(r.strike, 0)}
                      {isAtm ? " ATM" : ""}
                    </th>
                    <td className="py-0.5 text-right text-terminal-secondary">{fmtOi(r.pe.oi)}</td>
                    <td className={`py-0.5 text-right ${r.pe.oi_change !== null && r.pe.oi_change < 0 ? "text-loss" : "text-terminal-secondary"}`}>{fmtOi(r.pe.oi_change)}</td>
                    <td className="py-0.5 text-right">
                      <button
                        type="button"
                        aria-pressed={selected?.strike === r.strike && selected?.optionType === "PE"}
                        onClick={() => onSelectStrike(r.strike, "PE")}
                        onFocus={() => onHoverStrike(r.strike)}
                        onBlur={() => onHoverStrike(null)}
                        className="min-h-[32px] rounded px-1 font-semibold text-terminal-text hover:bg-terminal-surface"
                        aria-label={`Chart ${underlying} ${r.strike} PE premium, LTP ${r.pe.ltp !== null ? formatNumber(r.pe.ltp, 2) : "—"}`}
                      >
                        {r.pe.ltp !== null ? formatNumber(r.pe.ltp, 2) : "—"}
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

