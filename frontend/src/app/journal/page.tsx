"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { NoticeBanner, PageHeader, pnlTone } from "@/components/common/TerminalUI";
import { useTerminal } from "@/components/common/TerminalProvider";
import { apiRequest, getApiBase, getStoredAccessToken } from "@/lib/api";
import type { FnoTaxExportResponse, JournalAnalyticsResponse } from "@/types/v2";

interface JournalRow {
  id: string;
  execution_mode: string;
  trading_symbol: string;
  strategy_code: string;
  market_regime: string;
  outcome_status: string;
  net_pnl_inr: string;
  charges_inr: string;
  exit_ts: string | null;
  notes: string | null;
}

interface PerformanceReview {
  run_id: string;
  metrics: {
    closed_trades: number;
    win_rate_pct: number;
    net_pnl_inr: string;
    expectancy_per_trade_inr: string;
    total_charges_inr: string;
    total_slippage_inr: string;
    strategy_attribution: Record<string, { trades: number; win_rate_pct: number; net_pnl_inr: string }>;
  };
  agent_output: {
    summary: string;
    observations?: string[];
    warnings?: string[];
  };
}

export default function JournalPage() {
  const { activeProvenance } = useTerminal();
  const [rows, setRows] = useState<JournalRow[]>([]);
  const [modeFilter, setModeFilter] = useState<string>("ALL");
  const [analytics, setAnalytics] = useState<JournalAnalyticsResponse | null>(null);
  const [taxPack, setTaxPack] = useState<FnoTaxExportResponse | null>(null);
  const [fy, setFy] = useState("2026-27");
  const [review, setReview] = useState<PerformanceReview | null>(null);
  const [reviewing, setReviewing] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  async function runAgent9Review() {
    setReviewing(true);
    setNotice(null);
    try {
      const res = await apiRequest<PerformanceReview>("/ai/performance-review", { method: "POST" });
      setReview(res);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Performance review failed");
    } finally {
      setReviewing(false);
    }
  }

  useEffect(() => {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to review Trade Journal entries.");
      return;
    }
    apiRequest<JournalRow[]>("/journal")
      .then(setRows)
      .catch((e) => setNotice(e instanceof Error ? e.message : "Failed to load journal"));
  }, []);

  useEffect(() => {
    if (!getStoredAccessToken()) return;
    const modeQs = modeFilter !== "ALL" ? `&execution_mode=${encodeURIComponent(modeFilter)}` : "";
    void apiRequest<JournalAnalyticsResponse>(`/reports/journal-analytics?days=90${modeQs}`)
      .then(setAnalytics)
      .catch(() => null);
    void apiRequest<FnoTaxExportResponse>(
      `/reports/tax-export?financial_year=${encodeURIComponent(fy)}&reconcile_broker=true${modeQs}`
    )
      .then(setTaxPack)
      .catch(() => null);
  }, [modeFilter, fy]);

  async function downloadTaxCsv() {
    setNotice(null);
    const token = getStoredAccessToken();
    if (!token) return;
    try {
      const modeQs = modeFilter !== "ALL" ? `&execution_mode=${encodeURIComponent(modeFilter)}` : "";
      const res = await fetch(
        `${getApiBase()}/reports/tax-export?financial_year=${encodeURIComponent(fy)}&reconcile_broker=true&format=csv${modeQs}`,
        { headers: { Authorization: `Bearer ${token}` } }
      );
      if (!res.ok) throw new Error(`Export failed (${res.status})`);
      const csvText = await res.text();
      const blob = new Blob([csvText], { type: "text/csv;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `fno_tax_sec43_5_fy_${fy}.csv`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Tax CSV download failed");
    }
  }

  const filtered =
    modeFilter === "ALL" ? rows : rows.filter((r) => r.execution_mode === modeFilter);

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Trade Journal"
          subtitle="Immutable record of closed paper/live executions, rejections, expiries, charges, and slippage"
          badge={
            <ProvenanceBadge
              label={
                modeFilter === "LIVE"
                  ? "LIVE"
                  : modeFilter === "PAPER"
                    ? "PAPER"
                    : activeProvenance
              }
            />
          }
          actions={
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={runAgent9Review}
                disabled={reviewing}
                className="px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 disabled:opacity-60 text-white text-xs font-semibold"
              >
                {reviewing ? "Analyzing..." : "Run Agent 9 Attribution"}
              </button>
              <select
                aria-label="Filter by execution mode"
                value={modeFilter}
                onChange={(e) => setModeFilter(e.target.value)}
                className="terminal-input text-xs font-mono"
              >
                <option value="ALL">ALL MODES</option>
                <option value="PAPER">PAPER</option>
                <option value="LIVE">LIVE</option>
              </select>
            </div>
          }
        />

        {notice && <NoticeBanner message={notice} tone="warning" />}

        {(analytics || taxPack) && (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 text-xs">
            {analytics && (
              <div className="terminal-card p-3.5 space-y-2.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-mono font-semibold text-terminal-text">
                    Expectancy Analytics (90d · {analytics.total_trades} trades)
                  </span>
                  <span
                    className={`px-2 py-0.5 rounded border font-mono text-[10px] font-semibold ${
                      analytics.within_cost_target
                        ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                        : "border-rose-200 bg-rose-50 text-rose-800"
                    }`}
                  >
                    COST RATIO: {analytics.cost_ratio_pct}% (Target &lt;{analytics.cost_ratio_target_pct}%)
                  </span>
                </div>
                <div className="grid grid-cols-3 gap-2 font-mono text-[11px] tabular-nums">
                  <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                    <div className="text-[10px] text-terminal-muted">EXPECTANCY / TRADE</div>
                    <div className={`font-semibold ${pnlTone(analytics.expectancy_inr)}`}>
                      ₹{analytics.expectancy_inr}
                    </div>
                  </div>
                  <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                    <div className="text-[10px] text-terminal-muted">WIN RATE</div>
                    <div className="font-semibold text-sky-700">{analytics.win_rate_pct}%</div>
                  </div>
                  <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                    <div className="text-[10px] text-terminal-muted">TOTAL COSTS</div>
                    <div className="font-semibold text-terminal-text">₹{analytics.total_costs_inr}</div>
                  </div>
                </div>
                {analytics.by_ist_hour.length > 0 && (
                  <div className="space-y-1 font-mono text-[10px]">
                    <div className="text-terminal-muted">IST HOUR-OF-DAY EXPECTANCY</div>
                    <div className="grid grid-cols-2 sm:grid-cols-4 gap-1.5">
                      {analytics.by_ist_hour.map((h) => (
                        <div
                          key={h.ist_hour}
                          className="rounded border border-terminal-border bg-terminal-bg px-2 py-1"
                        >
                          <div className="text-terminal-muted">{h.window_label}</div>
                          <div className={`font-semibold ${pnlTone(h.expectancy_inr)}`}>
                            ₹{h.expectancy_inr}/t ({h.trades})
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}

            {taxPack && (
              <div className="terminal-card p-3.5 space-y-2.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-mono font-semibold text-terminal-text">
                    India Sec 43(5) F&amp;O Tax Export (FY {taxPack.financial_year})
                  </span>
                  <div className="flex items-center gap-1.5 font-mono">
                    <select
                      aria-label="Financial Year"
                      value={fy}
                      onChange={(e) => setFy(e.target.value)}
                      className="terminal-input text-[11px]"
                    >
                      <option value="2026-27">FY 2026-27</option>
                      <option value="2025-26">FY 2025-26</option>
                    </select>
                    <button
                      type="button"
                      onClick={downloadTaxCsv}
                      className="px-2.5 py-1 rounded bg-emerald-700 hover:bg-emerald-800 text-white text-[11px] font-semibold"
                    >
                      Download CSV
                    </button>
                  </div>
                </div>
                <div className="grid grid-cols-3 gap-2 font-mono text-[11px] tabular-nums">
                  <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                    <div className="text-[10px] text-terminal-muted">ICAI F&amp;O TURNOVER</div>
                    <div className="font-semibold text-terminal-text">₹{taxPack.icai_fno_turnover_inr}</div>
                  </div>
                  <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                    <div className="text-[10px] text-terminal-muted">NET SEC 43(5) P&amp;L</div>
                    <div className={`font-semibold ${pnlTone(taxPack.net_non_speculative_business_income_inr)}`}>
                      ₹{taxPack.net_non_speculative_business_income_inr}
                    </div>
                  </div>
                  <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                    <div className="text-[10px] text-terminal-muted">CHARGES + SLIPPAGE</div>
                    <div className="font-semibold text-terminal-text">
                      ₹{taxPack.total_charges_inr} + ₹{taxPack.total_slippage_inr}
                    </div>
                  </div>
                </div>
                {taxPack.broker_reconciliation && (
                  <div
                    className={`rounded border px-2.5 py-1.5 text-[11px] font-mono ${
                      taxPack.broker_reconciliation.reconciled
                        ? "border-emerald-200 bg-emerald-50 text-emerald-900"
                        : "border-amber-300 bg-amber-50 text-amber-900"
                    }`}
                  >
                    Broker Reconciliation ({taxPack.broker_reconciliation.status}): Live Fills{" "}
                    {taxPack.broker_reconciliation.broker_executions_count} · Journal Live{" "}
                    {taxPack.broker_reconciliation.journal_live_trades} · Charges Δ ₹
                    {taxPack.broker_reconciliation.charges_delta_inr}
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        {review && (
          <div className="terminal-card p-4 space-y-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2 font-mono">
              <span className="font-semibold text-sky-800">
                Agent 9 Performance Attribution ({review.metrics.closed_trades} closed trades)
              </span>
              <span className="text-terminal-secondary">
                Win Rate {review.metrics.win_rate_pct}% · Expectancy ₹
                {review.metrics.expectancy_per_trade_inr} · Charges ₹
                {review.metrics.total_charges_inr} · Slippage ₹{review.metrics.total_slippage_inr}
              </span>
            </div>
            <p className="text-terminal-secondary">{review.agent_output.summary}</p>
            {Object.keys(review.metrics.strategy_attribution || {}).length > 0 && (
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 pt-2 border-t border-terminal-border font-mono">
                {Object.entries(review.metrics.strategy_attribution).map(([strat, st]) => (
                  <div
                    key={strat}
                    className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 flex items-center justify-between"
                  >
                    <div>
                      <div className="font-semibold text-terminal-text">{strat}</div>
                      <div className="text-[10px] text-terminal-muted">
                        {st.trades} trades · Win {st.win_rate_pct}%
                      </div>
                    </div>
                    <div className={`font-semibold ${pnlTone(st.net_pnl_inr)}`}>
                      ₹{st.net_pnl_inr}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        <div className="terminal-card overflow-x-auto">
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="terminal-table-head">
              <tr>
                <th className="px-3 py-2.5">Mode</th>
                <th className="px-3 py-2.5">Symbol</th>
                <th className="px-3 py-2.5">Strategy</th>
                <th className="px-3 py-2.5">Outcome</th>
                <th className="px-3 py-2.5">Net P&amp;L</th>
                <th className="px-3 py-2.5">Charges</th>
                <th className="px-3 py-2.5">Notes</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border">
              {filtered.length === 0 ? (
                <tr>
                  <td colSpan={7} className="px-3 py-8 text-center text-terminal-muted font-sans">
                    No journal entries recorded yet.
                  </td>
                </tr>
              ) : (
                filtered.map((r) => (
                  <tr key={r.id} className="hover:bg-terminal-surface/60 transition-colors">
                    <td className="px-3 py-2 text-sky-700 font-semibold">{r.execution_mode}</td>
                    <td className="px-3 py-2 font-semibold text-terminal-text">
                      {r.trading_symbol}
                    </td>
                    <td className="px-3 py-2 text-terminal-secondary">{r.strategy_code}</td>
                    <td className="px-3 py-2 text-terminal-secondary">{r.outcome_status}</td>
                    <td className={`px-3 py-2 font-semibold ${pnlTone(r.net_pnl_inr)}`}>
                      ₹{r.net_pnl_inr}
                    </td>
                    <td className="px-3 py-2 text-terminal-secondary">₹{r.charges_inr}</td>
                    <td className="px-3 py-2 text-terminal-muted font-sans">{r.notes || "-"}</td>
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
