"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { Flame, LogIn, RefreshCw } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { EmptyState, PageHeader, pnlTone } from "@/components/common/TerminalUI";
import {
  Button,
  PanelError,
  PayoffRiskStrip,
  SectionHeader,
  SkeletonRows,
  StaleChip,
  StatusPill,
} from "@/components/common/ui";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { isUserPositionsChannel, useUserPositionsChannel } from "@/hooks/useUserPositionsChannel";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatInr, formatIstTime, formatNumber } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import type { PortfolioHeatmapResponse } from "@/types/v2";

function finiteNumber(value: string | number | null | undefined): number | null {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

/** Limit-consumption meter: amber at 60%, rose at 85% (M13). */
function LimitMeter({
  label,
  usedPct,
  detail,
}: {
  label: string;
  usedPct: number | null;
  detail: string;
}) {
  const pct = usedPct === null ? null : Math.min(100, Math.max(0, usedPct));
  const barClass =
    pct === null
      ? "bg-slate-300"
      : pct >= 85
        ? "bg-rose-600"
        : pct >= 60
          ? "bg-amber-500"
          : "bg-emerald-600";
  return (
    <div className="space-y-1">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="text-terminal-muted font-medium">{label}</span>
        <span className="font-mono tabular-nums text-terminal-text">
          {pct === null ? "Unavailable" : `${formatNumber(pct, 1)}%`}
        </span>
      </div>
      <div
        role="progressbar"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={pct === null ? undefined : Math.round(pct)}
        aria-valuetext={pct === null ? "Unavailable" : `${formatNumber(pct, 1)}%. ${detail}`}
        className="h-2.5 w-full rounded-full bg-terminal-surface overflow-hidden"
      >
        <div
          className={`h-full rounded-full ${barClass}`}
          style={{ width: `${pct === null ? 0 : Math.max(2, pct)}%` }}
        />
      </div>
      <div className="text-[11px] text-terminal-muted">{detail}</div>
    </div>
  );
}

export default function PortfolioHeatmapPage() {
  const [data, setData] = useState<PortfolioHeatmapResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const [fetchedAt, setFetchedAt] = useState<number | null>(null);
  const lastFetchedRef = useRef<number>(0);

  const refresh = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setAuthenticated(false);
      setLoading(false);
      return;
    }
    setAuthenticated(true);
    lastFetchedRef.current = Date.now();
    try {
      const res = await apiRequest<PortfolioHeatmapResponse>("/portfolio/heatmap");
      setData(res);
      setFetchedAt(Date.now());
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load portfolio heatmap");
    } finally {
      setLoading(false);
    }
  }, []);

  const posChannel = useUserPositionsChannel();
  const streamChannels = useMemo(() => (posChannel ? [posChannel] : []), [posChannel]);
  useLiveStream(streamChannels, {
    onMessage: useCallback(
      (msg: LiveStreamMessage) => {
        if (isUserPositionsChannel(msg.channel)) {
          const p = msg.payload || {};
          const closed =
            (Array.isArray(p.paper_closed) && p.paper_closed.length > 0) ||
            (Array.isArray(p.live_closed) && p.live_closed.length > 0);
          if (closed || Date.now() - lastFetchedRef.current >= 10000) {
            void refresh();
          }
        }
      },
      [refresh]
    ),
  });

  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
  }, []);

  usePolling(refresh, 15000, { enabled: authenticated !== null, runImmediately: true });

  const maxAbsStress = Math.max(
    1,
    ...(data?.stress_scenarios.map((s) => Math.abs(Number(s.estimated_pnl_inr))) ?? [1])
  );

  const capital = finiteNumber(data?.capital_inr);
  const riskAtSl = finiteNumber(data?.total_risk_at_sl_inr);
  const riskPctOfCapital =
    capital !== null && capital > 0 && riskAtSl !== null ? (riskAtSl / capital) * 100 : null;
  const maxConcentrationPct = useMemo(() => {
    if (!data || capital === null || capital <= 0 || data.by_underlying.length === 0) return null;
    const worst = Math.max(...data.by_underlying.map((u) => Math.abs(Number(u.risk_at_sl_inr)) || 0));
    return (worst / capital) * 100;
  }, [data, capital]);

  const isLive = data?.execution_mode === "LIVE";
  const stale = error !== null && data !== null;

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Portfolio Greeks & Heat Map"
          subtitle="Real-time aggregate Delta, Gamma, Theta, Vega exposure, concentration by underlying, and ±2% spot stress shocks"
          badge={
            <span className="flex flex-wrap items-center gap-2">
              {data ? (
                <StatusPill tone={isLive ? "live" : "paper"}>
                  Mode: {data.execution_mode}
                  {isLive ? " — real money" : ""}
                </StatusPill>
              ) : (
                <StatusPill tone="warn">Mode: unknown</StatusPill>
              )}
              <StaleChip updatedAt={fetchedAt} />
            </span>
          }
          actions={
            <Button variant="outline" busy={loading} onClick={() => void refresh()}>
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} aria-hidden="true" />
              Refresh Heat Map
            </Button>
          }
        />

        <p className="text-[11px] text-terminal-muted">
          Source: portfolio heatmap API
          {fetchedAt ? ` · fetched ${formatIstTime(fetchedAt)}` : " · not fetched yet"}
          {data ? ` · execution mode reported by payload: ${data.execution_mode}` : ""}
        </p>

        {authenticated === false && (
          <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-terminal-secondary max-w-xl">
              Sign in to inspect real-time portfolio Greeks, concentration, and stress scenarios.
            </p>
            <Link
              href="/login?next=/portfolio"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md bg-sky-700 hover:bg-sky-800 px-4 py-2 text-xs font-semibold text-white transition-colors"
            >
              <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
              Sign in to view portfolio
            </Link>
          </div>
        )}

        {error && !data && authenticated && (
          <PanelError message={`Portfolio heatmap unavailable: ${error}`} onRetry={() => void refresh()} />
        )}
        {stale && (
          <div className="flex flex-wrap items-center gap-2 text-xs text-amber-800">
            <span>
              Refresh failed ({error}) — showing last data fetched at {formatIstTime(fetchedAt)}.
            </span>
            <Button variant="outline" onClick={() => void refresh()}>
              Retry
            </Button>
          </div>
        )}

        {loading && !data && authenticated ? (
          <SkeletonRows rows={6} />
        ) : data ? (
          <div className={stale ? "opacity-60 space-y-4" : "space-y-4"}>
            {data.correlation_warnings && data.correlation_warnings.length > 0 && (
              <div
                role="alert"
                className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-2.5 text-xs font-mono text-amber-900"
              >
                Correlation Guard Alert:{" "}
                {data.correlation_warnings
                  .map((w) => `${w.pair} (r=${w.correlation})${w.warning ? ` — ${w.warning}` : ""}`)
                  .join(" · ")}
              </div>
            )}

            {data.market_pulse && (
              <div className="terminal-card px-4 py-2.5 flex flex-wrap items-center justify-between gap-3 text-xs font-mono">
                <div className="flex flex-wrap items-center gap-3">
                  <span className="text-terminal-muted">INDIA VIX:</span>
                  <span className="font-semibold text-terminal-text">
                    {data.market_pulse.vix_level ?? "Unavailable"}
                  </span>
                  <StatusPill tone="info">VIX regime: {data.market_pulse.vix_regime}</StatusPill>
                </div>
                <div className="flex items-center gap-2">
                  <span className="text-terminal-muted">HEAVYWEIGHT BREADTH:</span>
                  <span className="font-semibold text-terminal-text">
                    {data.market_pulse.constituent_breadth_score} ({data.market_pulse.constituent_bias})
                  </span>
                </div>
              </div>
            )}

            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3 text-xs font-mono tabular-nums">
              <div className="terminal-card p-3.5">
                <div className="text-[11px] text-terminal-muted">MODE / LEGS</div>
                <div className="text-sm font-semibold text-terminal-text mt-1 break-words">
                  {data.execution_mode} ({data.open_legs_count})
                </div>
              </div>
              <div className="terminal-card p-3.5">
                <div className="text-[11px] text-terminal-muted">MARGIN UTILIZATION</div>
                <div className="text-sm font-semibold text-terminal-text mt-1 break-words">
                  {formatNumber(data.exposure_utilization_pct, 1)}%
                </div>
                <div className="text-[11px] text-terminal-muted mt-0.5 break-words">
                  {formatInr(data.reserved_margin_inr)} / {formatInr(data.capital_inr)}
                </div>
              </div>
              <div className="terminal-card p-3.5">
                <div className="text-[11px] text-terminal-muted">UNREALIZED P&amp;L</div>
                <div className={`text-sm font-semibold mt-1 break-words ${pnlTone(data.total_unrealized_pnl_inr)}`}>
                  {formatInr(data.total_unrealized_pnl_inr, 2, { signed: true })}
                </div>
              </div>
              <div className="terminal-card p-3.5">
                <div className="text-[11px] text-terminal-muted">TOTAL RISK @ SL</div>
                <div className="text-sm font-semibold text-rose-700 mt-1 break-words">
                  {formatInr(data.total_risk_at_sl_inr)}
                </div>
              </div>
              <div className="terminal-card p-3.5">
                <div className="text-[11px] text-terminal-muted">NET DELTA / GAMMA</div>
                <div className="text-sm font-semibold text-terminal-text mt-1 break-words">
                  Δ {data.net_greeks.delta} · Γ {data.net_greeks.gamma}
                </div>
              </div>
              <div className="terminal-card p-3.5">
                <div className="text-[11px] text-terminal-muted">THETA/DAY / VEGA</div>
                <div className={`text-sm font-semibold mt-1 break-words ${pnlTone(data.net_greeks.theta_per_day)}`}>
                  θ {formatInr(data.net_greeks.theta_per_day, 2, { signed: true })} · ν {data.net_greeks.vega_per_1pct}
                </div>
              </div>
            </div>

            {/* H5: aggregate payoff/risk strip. Max loss uses risk-at-SL from
                the payload; max gain / breakevens are not in this payload and
                render as unavailable inside the strip. */}
            <section aria-label="Aggregate payoff and risk" className="terminal-card p-4 space-y-2">
              <SectionHeader
                title="Aggregate payoff & risk"
                actions={<StaleChip updatedAt={fetchedAt} />}
              />
              <PayoffRiskStrip
                maxLossInr={riskAtSl ?? undefined}
                marginInr={finiteNumber(data.reserved_margin_inr) ?? undefined}
                shocks={data.stress_scenarios.map((s) => ({
                  label: `Spot ${s.spot_shock_pct > 0 ? "+" : ""}${s.spot_shock_pct}%`,
                  pnlInr: Number(s.estimated_pnl_inr),
                }))}
              />
              <p className="text-[11px] text-terminal-muted">
                Max loss shown is total risk at stop-loss from the heatmap payload. Portfolio max
                gain and breakevens are not provided by this payload and are shown as unavailable
                rather than estimated. Net Γ {data.net_greeks.gamma} · Net ν{" "}
                {data.net_greeks.vega_per_1pct} per 1% IV.
              </p>
            </section>

            <section aria-label="Limit consumption" className="terminal-card p-4 space-y-3">
              <SectionHeader title="Limit consumption" actions={<StaleChip updatedAt={fetchedAt} />} />
              <div className="grid sm:grid-cols-3 gap-4 text-xs">
                <LimitMeter
                  label="Margin utilization"
                  usedPct={finiteNumber(data.exposure_utilization_pct)}
                  detail={`${formatInr(data.reserved_margin_inr, 0)} reserved of ${formatInr(data.capital_inr, 0)} capital`}
                />
                <LimitMeter
                  label="Risk at SL vs capital"
                  usedPct={riskPctOfCapital}
                  detail={
                    riskPctOfCapital !== null
                      ? `${formatInr(data.total_risk_at_sl_inr, 0)} at risk if all stops hit`
                      : "Capital or risk-at-SL unavailable"
                  }
                />
                <LimitMeter
                  label="Largest underlying concentration"
                  usedPct={maxConcentrationPct}
                  detail={
                    maxConcentrationPct !== null
                      ? "Largest single-underlying risk-at-SL as % of capital"
                      : "No underlying exposure reported"
                  }
                />
              </div>
            </section>

            <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
              <div className="terminal-card p-4 space-y-3">
                <SectionHeader
                  title="Spot shock stress scenarios"
                  actions={<StaleChip updatedAt={fetchedAt} />}
                />
                <p className="text-[11px] text-terminal-muted">
                  Estimated P&amp;L from Δ + 0.5·Γ·ΔS². Bars diverge from the zero line; axis
                  spans {formatInr(-maxAbsStress, 0)} to {formatInr(maxAbsStress, 0)}.
                </p>
                <div className="space-y-2.5 text-xs font-mono tabular-nums">
                  {data.stress_scenarios.map((sc) => {
                    const val = Number(sc.estimated_pnl_inr);
                    const halfPct = Math.min(50, (Math.abs(val) / maxAbsStress) * 50);
                    return (
                      <div key={sc.spot_shock_pct} className="space-y-1">
                        <div className="flex flex-wrap justify-between gap-2">
                          <span className="text-terminal-secondary">
                            Spot {sc.spot_shock_pct > 0 ? `+${sc.spot_shock_pct}` : sc.spot_shock_pct}%
                          </span>
                          <span className={`font-semibold ${pnlTone(val)}`}>
                            {formatInr(val, 2, { signed: true })}
                          </span>
                        </div>
                        <div
                          role="img"
                          aria-label={`Spot ${sc.spot_shock_pct}% shock: estimated P&L ${formatInr(val, 2, { signed: true })}`}
                          className="relative h-2.5 rounded-full bg-terminal-surface overflow-hidden"
                        >
                          <div className="absolute left-1/2 top-0 h-full w-px bg-terminal-border-strong" aria-hidden="true" />
                          <div
                            className={`absolute top-0 h-full ${val >= 0 ? "bg-emerald-500" : "bg-rose-500"}`}
                            style={
                              val >= 0
                                ? { left: "50%", width: `${Math.max(1, halfPct)}%` }
                                : { right: "50%", width: `${Math.max(1, halfPct)}%` }
                            }
                          />
                        </div>
                      </div>
                    );
                  })}
                  <div className="flex justify-between text-[10px] text-terminal-muted" aria-hidden="true">
                    <span>{formatInr(-maxAbsStress, 0)}</span>
                    <span>0</span>
                    <span>{formatInr(maxAbsStress, 0)}</span>
                  </div>
                </div>
              </div>

              <div className="terminal-card p-4 space-y-3">
                <SectionHeader title="Underlying concentration" actions={<StaleChip updatedAt={fetchedAt} />} />
                {data.by_underlying.length === 0 ? (
                  <p className="text-xs text-terminal-muted">No open underlying exposure.</p>
                ) : (
                  <div className="space-y-2 text-xs font-mono tabular-nums">
                    {data.by_underlying.map((u) => (
                      <div
                        key={u.underlying_name}
                        className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 flex flex-wrap items-center justify-between gap-2"
                      >
                        <div>
                          <div className="font-semibold text-terminal-text">
                            {u.underlying_name} ({u.positions} legs)
                          </div>
                          <div className="text-[11px] text-terminal-muted break-words">
                            Δ {u.net_delta} · θ {formatInr(u.net_theta_per_day, 2, { signed: true })} · ν{" "}
                            {u.net_vega_per_1pct} · Risk @ SL {formatInr(u.risk_at_sl_inr)}
                          </div>
                        </div>
                        <div className={`font-semibold ${pnlTone(u.unrealized_pnl_inr)}`}>
                          {formatInr(u.unrealized_pnl_inr, 2, { signed: true })}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>

              <div className="terminal-card p-4 space-y-3">
                <SectionHeader title="Holding mode mix" actions={<StaleChip updatedAt={fetchedAt} />} />
                {data.by_holding_mode.length === 0 ? (
                  <p className="text-xs text-terminal-muted">No open positions categorized.</p>
                ) : (
                  <div className="space-y-2 text-xs font-mono tabular-nums">
                    {data.by_holding_mode.map((h) => (
                      <div
                        key={h.holding_mode}
                        className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 flex flex-wrap items-center justify-between gap-2"
                      >
                        <div>
                          <StatusPill tone="info">{h.holding_mode}</StatusPill>
                          <span className="ml-2 text-terminal-secondary">{h.count} open legs</span>
                        </div>
                        <span className={`font-semibold ${pnlTone(h.mtm_inr)}`}>
                          {formatInr(h.mtm_inr, 2, { signed: true })}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>

            {data.positions.length === 0 ? (
              <EmptyState
                icon={Flame}
                title="Portfolio Heat Map Clear"
                description="No open paper or live legs are currently held. Stage a multi-leg strategy or place a paper order to visualize aggregate Greeks."
              />
            ) : (
              <div className="terminal-card overflow-x-auto">
                <div className="px-4 py-2.5 border-b border-terminal-border flex flex-wrap items-center justify-between gap-2 bg-terminal-bg/60">
                  <span className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
                    Open Leg Greek Attribution
                  </span>
                  <StaleChip updatedAt={fetchedAt} />
                </div>
                <p className="px-3 pt-2 text-[11px] text-terminal-muted sm:hidden">
                  Scroll horizontally to see all columns →
                </p>
                <table className="w-full min-w-[1080px] text-left text-xs font-mono tabular-nums">
                  <caption className="sr-only">
                    Open legs with entry and current price, mark-to-market, risk at stop-loss,
                    delta, gamma, theta, vega, implied volatility and expiry
                  </caption>
                  <thead className="terminal-table-head">
                    <tr>
                      <th scope="col" className="px-3 py-2.5 sticky left-0 bg-terminal-panel z-10">Contract</th>
                      <th scope="col" className="px-3 py-2.5">Style</th>
                      <th scope="col" className="px-3 py-2.5">Side × Qty</th>
                      <th scope="col" className="px-3 py-2.5">Entry / LTP</th>
                      <th scope="col" className="px-3 py-2.5">MTM</th>
                      <th scope="col" className="px-3 py-2.5">Risk @ SL</th>
                      <th scope="col" className="px-3 py-2.5">Δ</th>
                      <th scope="col" className="px-3 py-2.5">Γ</th>
                      <th scope="col" className="px-3 py-2.5">θ/day</th>
                      <th scope="col" className="px-3 py-2.5">ν/1%</th>
                      <th scope="col" className="px-3 py-2.5">IV</th>
                      <th scope="col" className="px-3 py-2.5">Expiry</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-terminal-border">
                    {data.positions.map((p) => {
                      const withExtras = p as typeof p & {
                        iv_pct?: string | null;
                        iv?: string | null;
                        expiry_date?: string | null;
                        expiry?: string | null;
                      };
                      const iv = withExtras.iv_pct ?? withExtras.iv ?? null;
                      const expiry = withExtras.expiry_date ?? withExtras.expiry ?? null;
                      return (
                        <tr
                          key={p.id}
                          className={`hover:bg-terminal-surface/60 transition-colors ${isLive ? "border-l-4 border-l-rose-500" : ""}`}
                        >
                          <th scope="row" className="px-3 py-2 font-semibold text-terminal-text sticky left-0 bg-terminal-panel">
                            {p.trading_symbol}
                            {isLive && (
                              <span className="ml-2">
                                <StatusPill tone="live">LIVE</StatusPill>
                              </span>
                            )}
                          </th>
                          <td className="px-3 py-2">
                            <StatusPill tone="info">{p.holding_mode}</StatusPill>
                          </td>
                          <td className="px-3 py-2 text-terminal-secondary">
                            {p.side} × {p.quantity}
                          </td>
                          <td className="px-3 py-2 text-terminal-secondary">
                            {formatInr(p.average_entry_price)} / {formatInr(p.current_price)}
                          </td>
                          <td className={`px-3 py-2 font-semibold ${pnlTone(p.unrealized_pnl_inr)}`}>
                            {formatInr(p.unrealized_pnl_inr, 2, { signed: true })}
                          </td>
                          <td className="px-3 py-2 text-rose-700">{formatInr(p.risk_at_sl_inr)}</td>
                          <td className="px-3 py-2 text-terminal-secondary">{p.delta}</td>
                          <td className="px-3 py-2 text-terminal-secondary">{p.gamma}</td>
                          <td className={`px-3 py-2 ${pnlTone(p.theta_per_day)}`}>
                            {formatInr(p.theta_per_day, 2, { signed: true })}
                          </td>
                          <td className="px-3 py-2 text-terminal-secondary">{p.vega_per_1pct}</td>
                          <td className="px-3 py-2">
                            {iv !== null ? (
                              <span className="text-terminal-secondary">{iv}%</span>
                            ) : (
                              <StatusPill tone="warn">Unavailable</StatusPill>
                            )}
                          </td>
                          <td className="px-3 py-2">
                            {expiry ? (
                              <span className="text-terminal-secondary">{expiry}</span>
                            ) : (
                              <StatusPill tone="warn">Unavailable</StatusPill>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        ) : null}
      </div>
    </AppShell>
  );
}
