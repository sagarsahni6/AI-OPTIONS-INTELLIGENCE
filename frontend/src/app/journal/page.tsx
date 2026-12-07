"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { NoticeBanner, PageHeader, pnlTone } from "@/components/common/TerminalUI";
import { useTerminal } from "@/components/common/TerminalProvider";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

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
