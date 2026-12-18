"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Flame, RefreshCw } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { EmptyState, NoticeBanner, PageHeader, pnlTone } from "@/components/common/TerminalUI";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { isUserPositionsChannel, useUserPositionsChannel } from "@/hooks/useUserPositionsChannel";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import type { PortfolioHeatmapResponse } from "@/types/v2";

export default function PortfolioHeatmapPage() {
  const [data, setData] = useState<PortfolioHeatmapResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const lastFetchedRef = useRef<number>(0);
  const refresh = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to inspect real-time portfolio Greeks, concentration, and stress scenarios.");
      return;
    }
    lastFetchedRef.current = Date.now();
    setLoading(true);
    try {
      const res = await apiRequest<PortfolioHeatmapResponse>("/portfolio/heatmap");
      setData(res);
      setNotice(null);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Failed to load portfolio heatmap");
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
    void refresh();
    const timer = window.setInterval(() => {
      void refresh();
    }, 15000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const maxAbsStress = Math.max(
    1,
    ...(data?.stress_scenarios.map((s) => Math.abs(Number(s.estimated_pnl_inr))) ?? [1])
  );

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Portfolio Greeks & Heat Map"
          subtitle="Real-time aggregate Delta, Gamma, Theta, Vega exposure, concentration by underlying, and ±2% spot stress shocks"
          badge={<ProvenanceBadge label={data?.execution_mode === "LIVE" ? "LIVE" : "PAPER"} />}
          actions={
            <button
              type="button"
              onClick={refresh}
              disabled={loading}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface text-xs font-medium text-terminal-secondary shadow-panel transition-colors"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} aria-hidden="true" />
              <span>Refresh Heat Map</span>
            </button>
          }
        />

        {notice && <NoticeBanner message={notice} tone="info" showSignIn={!getStoredAccessToken()} />}

        {data?.correlation_warnings && data.correlation_warnings.length > 0 && (
          <div className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-2.5 text-xs font-mono text-amber-900">
            Correlation Guard Alert:{" "}
            {data.correlation_warnings.map((w) => `${w.pair} (r=${w.correlation})`).join(" · ")}
          </div>
        )}

        {data && (
          <>
            {data.market_pulse && (
              <div className="terminal-card px-4 py-2.5 flex flex-wrap items-center justify-between gap-3 text-xs font-mono">
                <div className="flex items-center gap-3">
                  <span className="text-terminal-muted">INDIA VIX:</span>
                  <span className="font-semibold text-terminal-text">
                    {data.market_pulse.vix_level ?? "-"}
                  </span>
                  <span className="px-2 py-0.5 rounded bg-sky-50 border border-sky-200 text-sky-800 text-[10px] font-semibold">
                    {data.market_pulse.vix_regime}
                  </span>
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
                <div className="text-sm font-semibold text-terminal-text mt-1">
                  {data.execution_mode} ({data.open_legs_count})
                </div>
              </div>
              <div className="terminal-card p-3.5">
                <div className="text-[11px] text-terminal-muted">MARGIN UTILIZATION</div>
                <div className="text-sm font-semibold text-sky-700 mt-1">
                  {data.exposure_utilization_pct}%
                </div>
                <div className="text-[10px] text-terminal-muted mt-0.5">
                  ₹{data.reserved_margin_inr} / ₹{data.capital_inr}
                </div>
              </div>
              <div className="terminal-card p-3.5">
                <div className="text-[11px] text-terminal-muted">UNREALIZED P&amp;L</div>
                <div className={`text-sm font-semibold mt-1 ${pnlTone(data.total_unrealized_pnl_inr)}`}>
                  ₹{data.total_unrealized_pnl_inr}
                </div>
              </div>
              <div className="terminal-card p-3.5">
                <div className="text-[11px] text-terminal-muted">TOTAL RISK @ SL</div>
                <div className="text-sm font-semibold text-rose-700 mt-1">
                  ₹{data.total_risk_at_sl_inr}
                </div>
              </div>
              <div className="terminal-card p-3.5">
                <div className="text-[11px] text-terminal-muted">NET DELTA / GAMMA</div>
                <div className="text-sm font-semibold text-terminal-text mt-1">
                  Δ {data.net_greeks.delta} · Γ {data.net_greeks.gamma}
                </div>
              </div>
              <div className="terminal-card p-3.5">
                <div className="text-[11px] text-terminal-muted">THETA/DAY / VEGA</div>
                <div className={`text-sm font-semibold mt-1 ${pnlTone(data.net_greeks.theta_per_day)}`}>
                  θ ₹{data.net_greeks.theta_per_day} · ν {data.net_greeks.vega_per_1pct}
                </div>
              </div>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
              <div className="terminal-card p-4 space-y-3">
                <div className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
                  Spot Shock Stress Scenarios (Δ + 0.5·Γ·ΔS²)
                </div>
                <div className="space-y-2.5 text-xs font-mono tabular-nums">
                  {data.stress_scenarios.map((sc) => {
                    const val = Number(sc.estimated_pnl_inr);
                    const widthPct = Math.min(100, Math.round((Math.abs(val) / maxAbsStress) * 100));
                    return (
                      <div key={sc.spot_shock_pct} className="space-y-1">
                        <div className="flex justify-between">
                          <span className="text-terminal-secondary">
                            Spot {sc.spot_shock_pct > 0 ? `+${sc.spot_shock_pct}` : sc.spot_shock_pct}%
                          </span>
                          <span className={`font-semibold ${pnlTone(val)}`}>
                            {val >= 0 ? "+" : ""}₹{sc.estimated_pnl_inr}
                          </span>
                        </div>
                        <div className="h-2 rounded-full bg-terminal-surface overflow-hidden">
                          <div
                            className={`h-full rounded-full ${val >= 0 ? "bg-emerald-500" : "bg-rose-500"}`}
                            style={{ width: `${Math.max(4, widthPct)}%` }}
                          />
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>

              <div className="terminal-card p-4 space-y-3">
                <div className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
                  Underlying Concentration
                </div>
                {data.by_underlying.length === 0 ? (
                  <p className="text-xs text-terminal-muted">No open underlying exposure.</p>
                ) : (
                  <div className="space-y-2 text-xs font-mono tabular-nums">
                    {data.by_underlying.map((u) => (
                      <div
                        key={u.underlying_name}
                        className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 flex items-center justify-between gap-2"
                      >
                        <div>
                          <div className="font-semibold text-terminal-text">
                            {u.underlying_name} ({u.positions} legs)
                          </div>
                          <div className="text-[11px] text-terminal-muted">
                            Δ {u.net_delta} · θ ₹{u.net_theta_per_day} · Risk @ SL ₹{u.risk_at_sl_inr}
                          </div>
                        </div>
                        <div className={`font-semibold ${pnlTone(u.unrealized_pnl_inr)}`}>
                          ₹{u.unrealized_pnl_inr}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>

              <div className="terminal-card p-4 space-y-3">
                <div className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
                  Holding Mode Mix (Intraday vs Swing)
                </div>
                {data.by_holding_mode.length === 0 ? (
                  <p className="text-xs text-terminal-muted">No open positions categorized.</p>
                ) : (
                  <div className="space-y-2 text-xs font-mono tabular-nums">
                    {data.by_holding_mode.map((h) => (
                      <div
                        key={h.holding_mode}
                        className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 flex items-center justify-between"
                      >
                        <div>
                          <span className="px-2 py-0.5 rounded border border-sky-200 bg-sky-50 text-sky-800 text-[10px] font-semibold">
                            {h.holding_mode}
                          </span>
                          <span className="ml-2 text-terminal-secondary">{h.count} open legs</span>
                        </div>
                        <span className={`font-semibold ${pnlTone(h.mtm_inr)}`}>₹{h.mtm_inr}</span>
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
                <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
                  Open Leg Greek Attribution
                </div>
                <table className="w-full text-left text-xs font-mono tabular-nums">
                  <thead className="terminal-table-head">
                    <tr>
                      <th className="px-3 py-2.5">Contract</th>
                      <th className="px-3 py-2.5">Style</th>
                      <th className="px-3 py-2.5">Side × Qty</th>
                      <th className="px-3 py-2.5">Entry / LTP</th>
                      <th className="px-3 py-2.5">MTM</th>
                      <th className="px-3 py-2.5">Risk @ SL</th>
                      <th className="px-3 py-2.5">Δ</th>
                      <th className="px-3 py-2.5">θ/day</th>
                      <th className="px-3 py-2.5">ν/1%</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-terminal-border">
                    {data.positions.map((p) => (
                      <tr key={p.id} className="hover:bg-terminal-surface/60 transition-colors">
                        <td className="px-3 py-2 font-semibold text-terminal-text">{p.trading_symbol}</td>
                        <td className="px-3 py-2">
                          <span className="px-1.5 py-0.5 rounded border border-terminal-border bg-terminal-bg text-[10px] text-sky-700">
                            {p.holding_mode}
                          </span>
                        </td>
                        <td className="px-3 py-2 text-terminal-secondary">
                          {p.side} × {p.quantity}
                        </td>
                        <td className="px-3 py-2 text-terminal-secondary">
                          ₹{p.average_entry_price} / ₹{p.current_price}
                        </td>
                        <td className={`px-3 py-2 font-semibold ${pnlTone(p.unrealized_pnl_inr)}`}>
                          ₹{p.unrealized_pnl_inr}
                        </td>
                        <td className="px-3 py-2 text-rose-700">₹{p.risk_at_sl_inr}</td>
                        <td className="px-3 py-2 text-terminal-secondary">{p.delta}</td>
                        <td className={`px-3 py-2 ${pnlTone(p.theta_per_day)}`}>₹{p.theta_per_day}</td>
                        <td className="px-3 py-2 text-terminal-secondary">{p.vega_per_1pct}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </>
        )}
      </div>
    </AppShell>
  );
}
