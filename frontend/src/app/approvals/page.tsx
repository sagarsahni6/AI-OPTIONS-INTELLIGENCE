"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { CheckCircle2, CheckSquare, XCircle } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { useTerminal } from "@/components/common/TerminalProvider";
import { apiRequest, getStoredAccessToken, setStoredTokens } from "@/lib/api";

interface ProposalLeg {
  trading_symbol: string;
  side: string;
  quantity: number;
  price: string;
}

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
  legs_payload?: ProposalLeg[];
  is_multi_leg?: boolean;
  expires_at: string;
  binding_hash: string;
  status: string;
  mobile_review?: {
    max_loss_inr: string;
    max_profit_inr: string | null;
    net_expectancy_inr: string;
    expectancy_to_max_loss_ratio: number;
    breakevens: string[];
    payoff_preview: Array<{ spot: number; pnl_inr: number }>;
    requires_mfa_step_up: boolean;
  };
  analysis_snapshot: {
    strategy_code?: string;
    holding_mode?: string;
    product_type?: string;
    explanation?: string;
    contradictory_evidence?: string[];
    validation_status?: string;
  };
}

const STATUS_BADGE: Record<string, string> = {
  PROPOSED: "bg-sky-50 border-sky-200 text-sky-800",
  APPROVED: "bg-emerald-50 border-emerald-200 text-emerald-800",
  REJECTED: "bg-rose-50 border-rose-200 text-rose-800",
  EXPIRED: "bg-slate-100 border-slate-300 text-slate-700",
};

interface RiskStatusSummary {
  kill_switch_active: boolean;
  daily_lockout_triggered: boolean;
  weekly_lockout_triggered: boolean;
}

export default function ApprovalsPage() {
  const { activeProvenance } = useTerminal();
  const [proposals, setProposals] = useState<ProposalRow[]>([]);
  const [riskStatus, setRiskStatus] = useState<RiskStatusSummary | null>(null);
  const [totpCode, setTotpCode] = useState("");
  const [mfaValidUntil, setMfaValidUntil] = useState<string | null>(null);
  const [focusProposalId, setFocusProposalId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  async function refresh() {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to review and approve trade proposals.");
      return;
    }
    try {
      const [list, rStatus] = await Promise.all([
        apiRequest<ProposalRow[]>("/approvals"),
        apiRequest<RiskStatusSummary>("/risk/status").catch(() => null),
      ]);
      setProposals(list);
      if (rStatus) setRiskStatus(rStatus);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Failed to load proposals");
    }
  }

  useEffect(() => {
    if (typeof window !== "undefined") {
      const pid = new URLSearchParams(window.location.search).get("proposal_id");
      if (pid) setFocusProposalId(pid);
    }
    refresh();
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  async function submitMfaStepUp(e: React.FormEvent) {
    e.preventDefault();
    setNotice(null);
    try {
      const res = await apiRequest<{
        verified?: boolean;
        access_token?: string;
        mfa_verified_at?: string;
        expires_in_seconds?: number;
      }>("/auth/mfa/step-up", {
        method: "POST",
        body: JSON.stringify({ code: totpCode.trim() }),
      });
      if (res.access_token && typeof window !== "undefined") {
        const refTok = window.localStorage.getItem("aioi_refresh_token") || "";
        setStoredTokens(res.access_token, refTok, false);
      }
      setMfaValidUntil(res.mfa_verified_at || "5m window active");
      setTotpCode("");
      setNotice("MFA step-up verified for 5 minutes. You may approve or reject proposals below.");
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "MFA step-up failed — verify 6-digit TOTP");
    }
  }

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
      const stopOffset = entry > 3 ? 2.0 : Math.max(0.15, entry * 0.4);
      const slPrice = Math.max(0.05, Math.round((entry - stopOffset) * 20) / 20);
      const tgtPrice = Math.round((entry + Math.max(5.0, stopOffset * 2.5)) * 20) / 20;
      await apiRequest("/approvals/proposals", {
        method: "POST",
        body: JSON.stringify({
          trading_symbol: sym,
          strategy_code: "LONG_CALL_MOMENTUM",
          side: "BUY",
          order_type: "LIMIT",
          stop_loss_price: slPrice.toFixed(2),
          target_price: tgtPrice.toFixed(2),
          ttl_seconds: 120,
        }),
      });
      await refresh();
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Could not generate proposal");
      void refresh();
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

  async function approveAndExecuteLive(proposalId: string) {
    setNotice(null);
    try {
      const approval = await apiRequest<{ approval_id: string; proposal_id: string }>(
        `/approvals/${proposalId}/approve`,
        {
          method: "POST",
          body: JSON.stringify({ reason: "Approved + 1-click Live Execute via Terminal UI" }),
        }
      );
      try {
        const order = await apiRequest<{ status: string; broker_order_id?: string | null }>(
          "/trading/orders",
          {
            method: "POST",
            body: JSON.stringify({
              proposal_id: approval.proposal_id,
              approval_id: approval.approval_id,
              idempotency_key: `ui-live-${proposalId}-${Date.now()}`,
            }),
          }
        );
        setNotice(
          `Approved & live order submitted (status=${order.status}${
            order.broker_order_id ? `, broker=${order.broker_order_id}` : ""
          }).`
        );
      } catch (liveErr) {
        setNotice(
          `Proposal approved, live order not placed: ${
            liveErr instanceof Error ? liveErr.message : "Live execution unavailable"
          }`
        );
      }
      await refresh();
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Approval failed");
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Trade Approvals"
          subtitle="Every live/semi-automated trade requires explicit hash-bound confirmation before expiry"
          badge={<ProvenanceBadge label={activeProvenance} />}
          actions={
            <button
              type="button"
              onClick={createSampleProposal}
              className="px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 text-xs font-semibold text-white shadow-panel transition-colors"
            >
              Generate Risk-Checked Proposal
            </button>
          }
        />

        {riskStatus?.kill_switch_active && (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-800">
            <span>
              <strong>Kill Switch is ACTIVE:</strong> New trade proposals and order submissions are blocked until deactivated.
            </span>
            <Link href="/risk" className="font-semibold underline hover:text-rose-950">
              Open Risk Center →
            </Link>
          </div>
        )}

        {notice && (
          <NoticeBanner
            message={notice}
            tone={
              notice.toLowerCase().includes("failed") ||
              notice.toLowerCase().includes("blocked") ||
              notice.toLowerCase().includes("kill switch")
                ? "warning"
                : "info"
            }
          />
        )}

        <form
          onSubmit={submitMfaStepUp}
          className="terminal-card p-3 flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 text-xs"
        >
          <div className="space-y-0.5">
            <div className="font-semibold text-terminal-text">
              Mobile MFA Step-Up Verification Required (Approve &amp; Reject)
            </div>
            <div className="text-[11px] text-terminal-muted font-mono">
              {mfaValidUntil ? `MFA active (${mfaValidUntil})` : "Enter 6-digit TOTP before approving or rejecting any proposal."}
            </div>
          </div>
          <div className="flex items-center gap-2">
            <input
              type="text"
              inputMode="numeric"
              aria-label="6-digit TOTP step-up code"
              value={totpCode}
              onChange={(e) => setTotpCode(e.target.value)}
              placeholder="6-digit TOTP"
              maxLength={8}
              className="terminal-input font-mono w-32"
            />
            <button
              type="submit"
              className="px-3 py-1.5 rounded-md bg-slate-800 hover:bg-slate-900 text-white font-semibold whitespace-nowrap"
            >
              Verify MFA (5m)
            </button>
          </div>
        </form>

        {proposals.length === 0 ? (
          <EmptyState
            icon={CheckSquare}
            title="No trade proposals awaiting confirmation"
            description="Generate a risk-checked proposal or run the AI Market Scanner to queue hash-bound trades for approval."
          />
        ) : (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            {proposals.map((p) => {
              const contra = p.analysis_snapshot?.contradictory_evidence ?? [];
              const validationStatus =
                p.analysis_snapshot?.validation_status || "DETERMINISTIC_RISK_VERIFIED";
              return (
                <div
                  key={p.id}
                  className={`terminal-card p-4 space-y-3 ${
                    focusProposalId === p.id ? "ring-2 ring-sky-600" : ""
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      <div className="text-sm font-mono font-semibold text-terminal-text flex items-center gap-2">
                        <span
                          className={`px-1.5 py-0.5 rounded text-[10px] font-bold border ${
                            p.side === "BUY"
                              ? "bg-emerald-50 border-emerald-200 text-emerald-800"
                              : "bg-rose-50 border-rose-200 text-rose-800"
                          }`}
                        >
                          {p.side}
                        </span>
                        <span>
                          {p.quantity} × {p.trading_symbol}
                        </span>
                      </div>
                      <div className="text-[11px] font-mono text-terminal-muted mt-1 flex flex-wrap items-center gap-1.5">
                        <span>
                          {p.underlying_name} · Exp {p.expiry_date} · {p.order_type} · Mode{" "}
                          {p.execution_mode}
                        </span>
                        {p.analysis_snapshot?.holding_mode && (
                          <span className="px-1.5 py-0.2 rounded border border-sky-200 bg-sky-50 text-sky-800 text-[10px] font-semibold">
                            {p.analysis_snapshot.holding_mode}
                            {p.analysis_snapshot.product_type
                              ? ` · ${p.analysis_snapshot.product_type}`
                              : ""}
                          </span>
                        )}
                        {p.status === "PROPOSED" && (
                          <span
                            className={`px-1.5 py-0.2 rounded border text-[10px] font-semibold ${
                              Math.max(
                                0,
                                Math.floor((new Date(p.expires_at).getTime() - nowMs) / 1000)
                              ) <= 15
                                ? "border-rose-200 bg-rose-50 text-rose-700"
                                : "border-amber-200 bg-amber-50 text-amber-800"
                            }`}
                          >
                            TTL{" "}
                            {Math.max(
                              0,
                              Math.floor((new Date(p.expires_at).getTime() - nowMs) / 1000)
                            )}
                            s
                          </span>
                        )}
                      </div>
                    </div>
                    <span
                      className={`text-[11px] font-mono font-semibold px-2 py-0.5 rounded border ${
                        STATUS_BADGE[p.status] ||
                        "bg-terminal-surface border-terminal-border text-terminal-secondary"
                      }`}
                    >
                      {p.status}
                    </span>
                  </div>

                  <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 rounded-md bg-terminal-bg border border-terminal-border p-2.5 text-xs font-mono tabular-nums text-terminal-secondary">
                    <div>
                      <span className="text-terminal-muted">Entry: </span>
                      <span className="font-semibold text-terminal-text">
                        ₹{p.proposed_entry_price}
                      </span>
                    </div>
                    <div>
                      <span className="text-terminal-muted">SL: </span>
                      <span className="font-semibold text-rose-700">₹{p.stop_loss_price}</span>
                    </div>
                    <div>
                      <span className="text-terminal-muted">Target: </span>
                      <span className="font-semibold text-emerald-700">₹{p.target_price}</span>
                    </div>
                    <div>R:R: {p.reward_to_risk}</div>
                    <div>Max Loss: ₹{p.max_loss_inr}</div>
                    <div>
                      Margin: ₹{p.estimated_margin_inr}{" "}
                      {p.margin_is_estimated && (
                        <span className="text-amber-800 font-semibold">(EST)</span>
                      )}
                    </div>
                    <div>Charges: ₹{p.estimated_charges_inr}</div>
                    <div>Validation: {validationStatus}</div>
                  </div>

                  {p.mobile_review && (
                    <div className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 space-y-1.5 text-[11px] font-mono">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="text-terminal-muted">MOBILE PAYOFF &amp; EXPECTANCY PREVIEW</span>
                        <span
                          className={`font-semibold ${
                            Number(p.mobile_review.net_expectancy_inr) >= 0 ? "text-emerald-700" : "text-rose-700"
                          }`}
                        >
                          Net Exp ₹{p.mobile_review.net_expectancy_inr} (Exp/MaxLoss {p.mobile_review.expectancy_to_max_loss_ratio}x)
                        </span>
                      </div>
                      <div className="flex flex-wrap gap-3 text-terminal-secondary">
                        <span>Max Loss: ₹{p.mobile_review.max_loss_inr}</span>
                        <span>Max Profit: {p.mobile_review.max_profit_inr ? `₹${p.mobile_review.max_profit_inr}` : "Uncapped"}</span>
                        <span>BE: {p.mobile_review.breakevens.length > 0 ? p.mobile_review.breakevens.join(", ") : "-"}</span>
                      </div>
                      {p.mobile_review.payoff_preview.length > 0 && (
                        <div className="grid grid-cols-4 sm:grid-cols-6 gap-1 pt-1">
                          {p.mobile_review.payoff_preview.slice(0, 6).map((pt) => (
                            <div
                              key={pt.spot}
                              className="rounded border border-terminal-border bg-terminal-surface px-1.5 py-0.5 text-[10px]"
                            >
                              <div className="text-terminal-muted">{pt.spot}</div>
                              <div className={pt.pnl_inr >= 0 ? "text-emerald-700 font-semibold" : "text-rose-700 font-semibold"}>
                                ₹{pt.pnl_inr}
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  )}

                  {p.legs_payload && p.legs_payload.length > 0 && (
                    <div className="space-y-1 text-[11px] font-mono">
                      <div className="text-terminal-muted uppercase font-semibold">
                        Order Legs ({p.legs_payload.length})
                      </div>
                      <div className="grid gap-1">
                        {p.legs_payload.map((leg, i) => (
                          <div
                            key={`${leg.trading_symbol}-${i}`}
                            className="flex justify-between rounded border border-terminal-border bg-terminal-bg px-2 py-1"
                          >
                            <span>
                              <strong
                                className={
                                  leg.side === "BUY" ? "text-emerald-700" : "text-rose-700"
                                }
                              >
                                {leg.side}
                              </strong>{" "}
                              {leg.quantity} × {leg.trading_symbol}
                            </span>
                            <span>₹{leg.price}</span>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {p.analysis_snapshot?.explanation && (
                    <div className="text-xs text-terminal-secondary bg-terminal-bg border border-terminal-border rounded-md p-2.5">
                      <span className="font-semibold text-terminal-text">AI Explanation: </span>
                      {p.analysis_snapshot.explanation}
                    </div>
                  )}

                  {contra.length > 0 && (
                    <div className="text-[11px] text-amber-900 bg-amber-50 border border-amber-200 rounded-md p-2">
                      <span className="font-semibold">Contradictory Evidence: </span>
                      {contra.join(" | ")}
                    </div>
                  )}

                  <div className="text-[11px] font-mono text-terminal-muted truncate">
                    Hash: {p.binding_hash} · Expires: {p.expires_at}
                  </div>

                  {p.status === "PROPOSED" && (
                    <div className="flex flex-wrap gap-2 pt-1">
                      <button
                        type="button"
                        onClick={() => handleDecision(p.id, "approve")}
                        className="flex-1 inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-md bg-emerald-700 hover:bg-emerald-800 text-xs font-semibold text-white shadow-panel transition-colors"
                      >
                        <CheckCircle2 className="w-3.5 h-3.5" aria-hidden="true" />
                        <span>Approve Proposal</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => approveAndExecuteLive(p.id)}
                        className="px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 text-xs font-semibold text-white shadow-panel transition-colors"
                      >
                        Approve &amp; Execute Live
                      </button>
                      <button
                        type="button"
                        onClick={() => handleDecision(p.id, "reject")}
                        className="inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-md bg-rose-700 hover:bg-rose-800 text-xs font-semibold text-white shadow-panel transition-colors"
                      >
                        <XCircle className="w-3.5 h-3.5" aria-hidden="true" />
                        <span>Reject</span>
                      </button>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    </AppShell>
  );
}
