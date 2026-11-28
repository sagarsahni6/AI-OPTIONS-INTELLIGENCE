"use client";

import React, { useEffect, useState } from "react";
import { CheckCircle2, XCircle } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

interface ProposalRow {
  id: string;
  execution_mode: string;
  underlying_name: string;
  trading_symbol: string;
  expiry_date: string;
  strike_price: string;
  option_type: string;
  side: string;
  quantity: number;
  order_type: string;
  proposed_entry_price: string;
  stop_loss_price: string;
  target_price: string;
  max_loss_inr: string;
  estimated_margin_inr: string;
  margin_is_estimated: boolean;
  estimated_charges_inr: string;
  reward_to_risk: string;
  expires_at: string;
  binding_hash: string;
  status: string;
  analysis_snapshot: Record<string, unknown>;
}

export default function ApprovalsPage() {
  const [proposals, setProposals] = useState<ProposalRow[]>([]);
  const [notice, setNotice] = useState<string | null>(null);

  async function refresh() {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to review and approve trade proposals.");
      return;
    }
    try {
      const list = await apiRequest<ProposalRow[]>("/approvals");
      setProposals(list);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Failed to load proposals");
    }
  }

  useEffect(() => {
    refresh();
  }, []);

  async function createSampleProposal() {
    setNotice(null);
    try {
      const chain = await apiRequest<{
        strikes: Array<{
          is_atm: boolean;
          CE?: { trading_symbol: string; ltp: string; ask_price: string | null };
        }>;
      }>("/market/options/chain?underlying=NIFTY");
      const atm = chain.strikes.find((s) => s.is_atm);
      const sym = atm?.CE?.trading_symbol;
      const entry = Number(atm?.CE?.ask_price || atm?.CE?.ltp || 140);
      if (!sym) throw new Error("No option contract found");
      await apiRequest("/approvals/proposals", {
        method: "POST",
        body: JSON.stringify({
          trading_symbol: sym,
          strategy_code: "LONG_CALL_MOMENTUM",
          side: "BUY",
          order_type: "LIMIT",
          stop_loss_price: (Math.round((entry - 2.0) * 20) / 20).toFixed(2),
          target_price: (Math.round((entry + 5.0) * 20) / 20).toFixed(2),
          ttl_seconds: 120,
        }),
      });
      await refresh();
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Could not generate proposal");
    }
  }

  async function handleDecision(id: string, action: "approve" | "reject") {
    setNotice(null);
    try {
      await apiRequest(`/approvals/${id}/${action}`, {
        method: "POST",
        body: JSON.stringify({ reason: `User ${action}d via Terminal UI` }),
      });
      setNotice(`Proposal ${action}d.`);
      await refresh();
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Action failed");
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border pb-3">
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-lg font-semibold text-white">Trade Approvals</h1>
              <ProvenanceBadge label="PAPER" />
            </div>
            <p className="text-xs text-terminal-muted">
              Every live/semi-automated trade requires explicit hash-bound confirmation before expiry
            </p>
          </div>
          <button
            type="button"
            onClick={createSampleProposal}
            className="px-3 py-1.5 rounded bg-sky-600 hover:bg-sky-500 text-xs font-medium text-white"
          >
            Generate Risk-Checked Proposal
          </button>
        </div>

        {notice && (
          <div className="rounded border border-sky-500/40 bg-sky-500/10 text-sky-200 px-3 py-2 text-xs">
            {notice}
          </div>
        )}

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          {proposals.length === 0 ? (
            <div className="col-span-full rounded-lg border border-terminal-border bg-terminal-panel p-6 text-center text-xs text-terminal-muted">
              No trade proposals awaiting confirmation.
            </div>
          ) : (
            proposals.map((p) => (
              <div
                key={p.id}
                className="rounded-lg border border-terminal-border bg-terminal-panel p-4 space-y-3"
              >
                <div className="flex items-center justify-between">
                  <div>
                    <div className="text-sm font-mono font-semibold text-white">
                      {p.side} {p.quantity} × {p.trading_symbol}
                    </div>
                    <div className="text-[11px] font-mono text-terminal-muted">
                      Exp {p.expiry_date} · {p.order_type} · Mode {p.execution_mode}
                    </div>
                  </div>
                  <span className="text-[11px] font-mono px-2 py-0.5 rounded border border-terminal-border bg-terminal-bg text-sky-300">
                    {p.status}
                  </span>
                </div>

                <div className="grid grid-cols-3 gap-2 text-xs font-mono tabular-nums">
                  <div>Entry: ₹{p.proposed_entry_price}</div>
                  <div>SL: ₹{p.stop_loss_price}</div>
                  <div>Target: ₹{p.target_price}</div>
                  <div>Max Loss: ₹{p.max_loss_inr}</div>
                  <div>
                    Margin: ₹{p.estimated_margin_inr}{" "}
                    {p.margin_is_estimated && <span className="text-amber-300">(EST)</span>}
                  </div>
                  <div>R:R: {p.reward_to_risk}</div>
                </div>

                <div className="text-[11px] font-mono text-terminal-muted truncate">
                  Hash: {p.binding_hash} · Expires: {p.expires_at}
                </div>

                {p.status === "PROPOSED" && (
                  <div className="flex gap-2 pt-1">
                    <button
                      type="button"
                      onClick={() => handleDecision(p.id, "approve")}
                      className="flex-1 inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded bg-emerald-600 hover:bg-emerald-500 text-xs font-semibold text-white"
                    >
                      <CheckCircle2 className="w-3.5 h-3.5" />
                      <span>Approve Proposal</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => handleDecision(p.id, "reject")}
                      className="flex-1 inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded bg-rose-600 hover:bg-rose-500 text-xs font-semibold text-white"
                    >
                      <XCircle className="w-3.5 h-3.5" />
                      <span>Reject</span>
                    </button>
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      </div>
    </AppShell>
  );
}
