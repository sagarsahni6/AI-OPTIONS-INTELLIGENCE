"use client";

import React, { useEffect, useState } from "react";
import { AlertOctagon, ShieldCheck } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

interface RiskStatus {
  capital_inr: string;
  kill_switch_active: boolean;
  open_positions: number;
  max_simultaneous_positions: number;
  daily_loss_limit_inr: string;
  weekly_loss_limit_inr: string;
  consecutive_losses: number;
  daily_lockout_triggered: boolean;
  weekly_lockout_triggered: boolean;
  allow_naked_short: boolean;
  allow_averaging_losers: boolean;
}

interface RiskLimits {
  capital_inr: string;
  risk_per_trade_pct: string;
  max_risk_per_trade_pct: string;
  daily_loss_limit_pct: string;
  weekly_loss_limit_pct: string;
  max_simultaneous_positions: number;
  consecutive_loss_pause_count: number;
  max_open_exposure_pct: string;
  max_bid_ask_spread_pct: string;
  allow_naked_short: boolean;
  allow_averaging_losers: boolean;
  kill_switch_active: boolean;
}

interface RiskEventRow {
  id: string;
  event_type: string;
  severity: string;
  message: string;
  occurred_at: string;
}

export default function RiskPage() {
  const [status, setStatus] = useState<RiskStatus | null>(null);
  const [limits, setLimits] = useState<RiskLimits | null>(null);
  const [events, setEvents] = useState<RiskEventRow[]>([]);
  const [ksReason, setKsReason] = useState("Manual trader safety halt");
  const [confirmEdit, setConfirmEdit] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  async function refreshAll() {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to view and manage deterministic risk controls.");
      return;
    }
    try {
      const [s, l, e] = await Promise.all([
        apiRequest<RiskStatus>("/risk/status"),
        apiRequest<RiskLimits>("/risk/limits"),
        apiRequest<RiskEventRow[]>("/risk/events"),
      ]);
      setStatus(s);
      setLimits(l);
      setEvents(e);
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Failed to load risk status");
    }
  }

  useEffect(() => {
    refreshAll();
  }, []);

  async function toggleKillSwitch(activate: boolean) {
    setNotice(null);
    try {
      await apiRequest(`/risk/kill-switch/${activate ? "activate" : "deactivate"}`, {
        method: "POST",
        body: JSON.stringify({ reason: ksReason }),
      });
      await refreshAll();
      setNotice(activate ? "GLOBAL KILL SWITCH ACTIVATED." : "Kill switch deactivated.");
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Kill switch action failed");
    }
  }

  async function saveLimits(e: React.FormEvent) {
    e.preventDefault();
    if (!limits) return;
    setNotice(null);
    try {
      await apiRequest("/risk/limits", {
        method: "PUT",
        body: JSON.stringify({ ...limits, confirmed: confirmEdit }),
      });
      setConfirmEdit(false);
      await refreshAll();
      setNotice("Risk limits updated and audit-logged.");
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Update failed");
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border pb-3">
          <div>
            <h1 className="text-lg font-semibold text-white">Risk Center &amp; Kill Switch</h1>
            <p className="text-xs text-terminal-muted">
              Independent 15-point deterministic risk engine — AI models cannot override these limits
            </p>
          </div>
          {status && (
            <span
              className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded text-xs font-mono border ${
                status.kill_switch_active
                  ? "bg-rose-500/20 border-rose-500/50 text-rose-200"
                  : "bg-emerald-500/15 border-emerald-500/40 text-emerald-300"
              }`}
            >
              {status.kill_switch_active ? (
                <>
                  <AlertOctagon className="w-3.5 h-3.5" />
                  KILL SWITCH ACTIVE
                </>
              ) : (
                <>
                  <ShieldCheck className="w-3.5 h-3.5" />
                  RISK ENGINE NORMAL
                </>
              )}
            </span>
          )}
        </div>

        {notice && (
          <div className="rounded border border-sky-500/40 bg-sky-500/10 text-sky-200 px-3 py-2 text-xs">
            {notice}
          </div>
        )}

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="rounded-lg border border-rose-500/30 bg-terminal-panel p-4 space-y-3">
            <h2 className="text-sm font-semibold text-rose-200">Emergency Global Kill Switch</h2>
            <p className="text-xs text-terminal-muted">
              Immediately halts new proposals/orders and cancels open orders with broker confirmation.
            </p>
            <input
              type="text"
              value={ksReason}
              onChange={(e) => setKsReason(e.target.value)}
              className="w-full rounded border border-terminal-border bg-terminal-bg px-2.5 py-1.5 text-xs text-white"
              placeholder="Reason for activation/deactivation"
            />
            <div className="flex gap-2">
              <button
                type="button"
                onClick={() => toggleKillSwitch(true)}
                className="px-3 py-1.5 rounded bg-rose-600 hover:bg-rose-500 text-xs font-semibold text-white"
              >
                Activate Kill Switch
              </button>
              <button
                type="button"
                onClick={() => toggleKillSwitch(false)}
                className="px-3 py-1.5 rounded border border-terminal-border bg-terminal-surface hover:bg-terminal-bg text-xs text-slate-200"
              >
                Deactivate
              </button>
            </div>
          </div>

          {limits && (
            <form
              onSubmit={saveLimits}
              className="rounded-lg border border-terminal-border bg-terminal-panel p-4 space-y-3 text-xs"
            >
              <h2 className="text-sm font-semibold text-white">Configurable Capital &amp; Loss Limits</h2>
              <div className="grid grid-cols-2 gap-2 font-mono">
                <label className="space-y-1">
                  <span className="text-terminal-muted block">Capital (INR)</span>
                  <input
                    type="text"
                    value={limits.capital_inr}
                    onChange={(e) => setLimits({ ...limits, capital_inr: e.target.value })}
                    className="w-full rounded border border-terminal-border bg-terminal-bg px-2 py-1 text-white"
                  />
                </label>
                <label className="space-y-1">
                  <span className="text-terminal-muted block">Risk / Trade (%)</span>
                  <input
                    type="text"
                    value={limits.risk_per_trade_pct}
                    onChange={(e) => setLimits({ ...limits, risk_per_trade_pct: e.target.value })}
                    className="w-full rounded border border-terminal-border bg-terminal-bg px-2 py-1 text-white"
                  />
                </label>
                <label className="space-y-1">
                  <span className="text-terminal-muted block">Daily Loss Cap (%)</span>
                  <input
                    type="text"
                    value={limits.daily_loss_limit_pct}
                    onChange={(e) => setLimits({ ...limits, daily_loss_limit_pct: e.target.value })}
                    className="w-full rounded border border-terminal-border bg-terminal-bg px-2 py-1 text-white"
                  />
                </label>
                <label className="space-y-1">
                  <span className="text-terminal-muted block">Max Open Positions</span>
                  <input
                    type="number"
                    value={limits.max_simultaneous_positions}
                    onChange={(e) =>
                      setLimits({ ...limits, max_simultaneous_positions: Number(e.target.value) })
                    }
                    className="w-full rounded border border-terminal-border bg-terminal-bg px-2 py-1 text-white"
                  />
                </label>
              </div>
              <label className="flex items-center gap-2 text-slate-300">
                <input
                  type="checkbox"
                  checked={confirmEdit}
                  onChange={(e) => setConfirmEdit(e.target.checked)}
                />
                <span>Confirm audit-logged modification of risk limits</span>
              </label>
              <button
                type="submit"
                className="px-3 py-1.5 rounded bg-sky-600 hover:bg-sky-500 text-white font-medium"
              >
                Update Risk Limits
              </button>
            </form>
          )}
        </div>

        <div className="rounded-lg border border-terminal-border bg-terminal-panel overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono uppercase tracking-wider text-terminal-muted">
            Risk Events &amp; Rejections
          </div>
          <table className="w-full text-left text-xs font-mono">
            <thead className="bg-terminal-bg/60 text-terminal-muted border-b border-terminal-border">
              <tr>
                <th className="px-3 py-2">Timestamp</th>
                <th className="px-3 py-2">Severity</th>
                <th className="px-3 py-2">Event</th>
                <th className="px-3 py-2">Message</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border/60">
              {events.length === 0 ? (
                <tr>
                  <td colSpan={4} className="px-3 py-4 text-center text-terminal-muted">
                    No risk events recorded.
                  </td>
                </tr>
              ) : (
                events.map((ev) => (
                  <tr key={ev.id}>
                    <td className="px-3 py-2">{ev.occurred_at}</td>
                    <td className="px-3 py-2 text-amber-300">{ev.severity}</td>
                    <td className="px-3 py-2 text-sky-300">{ev.event_type}</td>
                    <td className="px-3 py-2">{ev.message}</td>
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
