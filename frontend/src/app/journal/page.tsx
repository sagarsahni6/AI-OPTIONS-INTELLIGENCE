"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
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

export default function JournalPage() {
  const [rows, setRows] = useState<JournalRow[]>([]);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to review Trade Journal entries.");
      return;
    }
    apiRequest<JournalRow[]>("/journal")
      .then(setRows)
      .catch((e) => setNotice(e instanceof Error ? e.message : "Failed to load journal"));
  }, []);

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="border-b border-terminal-border pb-3">
          <div className="flex items-center gap-2">
            <h1 className="text-lg font-semibold text-white">Trade Journal</h1>
            <ProvenanceBadge label="PAPER" />
          </div>
          <p className="text-xs text-terminal-muted">
            Immutable record of closed paper/live executions, rejections, expiries, charges, and slippage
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
                <th className="px-3 py-2">Mode</th>
                <th className="px-3 py-2">Symbol</th>
                <th className="px-3 py-2">Strategy</th>
                <th className="px-3 py-2">Outcome</th>
                <th className="px-3 py-2">Net P&amp;L</th>
                <th className="px-3 py-2">Charges</th>
                <th className="px-3 py-2">Notes</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border/60">
              {rows.length === 0 ? (
                <tr>
                  <td colSpan={7} className="px-3 py-5 text-center text-terminal-muted">
                    No journal entries recorded yet.
                  </td>
                </tr>
              ) : (
                rows.map((r) => (
                  <tr key={r.id}>
                    <td className="px-3 py-2 text-sky-300">{r.execution_mode}</td>
                    <td className="px-3 py-2 text-white">{r.trading_symbol}</td>
                    <td className="px-3 py-2">{r.strategy_code}</td>
                    <td className="px-3 py-2">{r.outcome_status}</td>
                    <td
                      className={`px-3 py-2 ${
                        Number(r.net_pnl_inr) >= 0 ? "text-emerald-300" : "text-rose-300"
                      }`}
                    >
                      ₹{r.net_pnl_inr}
                    </td>
                    <td className="px-3 py-2">₹{r.charges_inr}</td>
                    <td className="px-3 py-2 text-terminal-muted">{r.notes || "-"}</td>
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
