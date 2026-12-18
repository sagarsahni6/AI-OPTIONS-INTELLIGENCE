"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { AlertOctagon, ShieldCheck } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import type { FiiDiiSnapshotItem, MarketEventsResponse, RiskCockpitResponse, ScalingLadderItem } from "@/types/v2";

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
  live_safety_review_required?: boolean;
  live_safety_incident_reason?: string | null;
  live_safety_incident_at?: string | null;
  live_safety_reviewed_at?: string | null;
}

interface RiskLimits {
  capital_inr: string;
  risk_per_trade_pct: string;
  scalping_risk_pct?: string;
  intraday_risk_pct?: string;
  swing_risk_pct?: string;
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
  const [fiiList, setFiiList] = useState<FiiDiiSnapshotItem[]>([]);
  const [marketEvents, setMarketEvents] = useState<MarketEventsResponse | null>(null);
  const [fiiCash, setFiiCash] = useState("0.00");
  const [diiCash, setDiiCash] = useState("0.00");
  const [fiiFut, setFiiFut] = useState("0.00");
  const [fiiSyncing, setFiiSyncing] = useState(false);
  const [eventTitle, setEventTitle] = useState("");
  const [eventCategory, setEventCategory] = useState("MACRO");
  const [eventImpact, setEventImpact] = useState<"HIGH" | "MEDIUM" | "LOW">("HIGH");
  const [eventBlockTrades, setEventBlockTrades] = useState(true);
  const [ladderSummary, setLadderSummary] = useState<ScalingLadderItem[]>([]);
  const [cockpit, setCockpit] = useState<RiskCockpitResponse | null>(null);
  const [reviewNotes, setReviewNotes] = useState("Root cause audited; reconciliation and risk controls verified");
  const [confirmReview, setConfirmReview] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  async function refreshAll() {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to view and manage deterministic risk controls.");
      return;
    }
    try {
      const [s, l, e, fii, evs, lad, ck] = await Promise.all([
        apiRequest<RiskStatus>("/risk/status"),
        apiRequest<RiskLimits>("/risk/limits"),
        apiRequest<RiskEventRow[]>("/risk/events"),
        apiRequest<FiiDiiSnapshotItem[]>("/intel/fii-dii").catch(() => []),
        apiRequest<MarketEventsResponse>("/intel/events").catch(() => null),
        apiRequest<ScalingLadderItem[]>("/strategies/scaling-ladder").catch(() => []),
        apiRequest<RiskCockpitResponse>("/risk/cockpit").catch(() => null),
      ]);
      setStatus(s);
      setLimits(l);
      setEvents(e);
      setFiiList(fii);
      setMarketEvents(evs);
      setLadderSummary(lad);
      setCockpit(ck);
      if (fii.length > 0) {
        setFiiCash(fii[0].fii_net_cash_inr);
        setDiiCash(fii[0].dii_net_cash_inr);
        setFiiFut(fii[0].fii_index_fut_net_inr);
      }
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Failed to load risk status");
    }
  }

  async function syncFiiDiiFromNse() {
    setFiiSyncing(true);
    setNotice(null);
    try {
      const res = await apiRequest<{
        synced: boolean;
        updated?: boolean;
        trade_date?: string;
        net_bias?: string;
        reason?: string;
      }>("/intel/fii-dii/sync-nse?force=true", { method: "POST" });
      await refreshAll();
      if (res.synced) {
        setNotice(
          `Synced live NSE FII/DII data for ${res.trade_date ?? "latest session"} (${res.net_bias ?? "NEUTRAL"}).`
        );
      } else {
        setNotice(res.reason ?? "NSE feed unavailable; manual override remains available.");
      }
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Failed to auto-sync FII/DII from NSE");
    } finally {
      setFiiSyncing(false);
    }
  }

  async function saveFiiDii(e: React.FormEvent) {
    e.preventDefault();
    setNotice(null);
    const todayIst = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata" }).format(new Date());
    try {
      await apiRequest("/intel/fii-dii", {
        method: "POST",
        body: JSON.stringify({
          trade_date: todayIst,
          fii_net_cash_inr: fiiCash,
          dii_net_cash_inr: diiCash,
          fii_index_fut_net_inr: fiiFut,
          fii_index_opt_net_inr: "0.00",
        }),
      });
      await refreshAll();
      setNotice("FII/DII flow snapshot recorded.");
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Failed to save FII/DII data");
    }
  }

  async function createMarketEvent(e: React.FormEvent) {
    e.preventDefault();
    if (!eventTitle.trim()) return;
    setNotice(null);
    const todayIst = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata" }).format(new Date());
    try {
      await apiRequest("/intel/events", {
        method: "POST",
        body: JSON.stringify({
          title: eventTitle.trim(),
          category: eventCategory,
          event_date: todayIst,
          impact_level: eventImpact,
          block_new_trades: eventBlockTrades,
        }),
      });
      setEventTitle("");
      await refreshAll();
      setNotice("Macro/news event logged to risk & AI context.");
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Failed to log market event");
    }
  }

  async function deleteMarketEvent(id: string) {
    try {
      await apiRequest(`/intel/events/${id}`, { method: "DELETE" });
      await refreshAll();
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Failed to remove event");
    }
  }

  async function clearSafetyReview(e: React.FormEvent) {
    e.preventDefault();
    setNotice(null);
    try {
      await apiRequest("/risk/safety-review/clear", {
        method: "POST",
        body: JSON.stringify({ resolution_notes: reviewNotes, confirmed: confirmReview }),
      });
      setConfirmReview(false);
      await refreshAll();
      setNotice("Manual safety review cleared. Live execution remains OFF until explicit mode switch.");
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Failed to clear safety review lock");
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
        <PageHeader
          title="Risk Center & Kill Switch"
          subtitle="Independent 15-point deterministic risk engine — AI models cannot override these limits"
          actions={
            status && (
              <span
                className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md text-xs font-mono font-semibold border ${
                  status.kill_switch_active
                    ? "bg-rose-50 border-rose-300 text-rose-800"
                    : "bg-emerald-50 border-emerald-200 text-emerald-800"
                }`}
              >
                {status.kill_switch_active ? (
                  <>
                    <AlertOctagon className="w-3.5 h-3.5" aria-hidden="true" />
                    KILL SWITCH ACTIVE
                  </>
                ) : (
                  <>
                    <ShieldCheck className="w-3.5 h-3.5" aria-hidden="true" />
                    RISK ENGINE NORMAL
                  </>
                )}
              </span>
            )
          }
        />

        {notice && <NoticeBanner message={notice} tone="info" />}

        {cockpit && (
          <div className="terminal-card p-4 space-y-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h2 className="text-sm font-semibold text-terminal-text">
                  Unified Risk Cockpit (Single-Screen Control)
                </h2>
                <p className="text-[11px] text-terminal-muted">
                  Live portfolio Greeks, -3% spot / +10 vol pts stress loss, margin utilization trajectory, drawdown ladder &amp; MFA controls.
                </p>
              </div>
              <span
                className={`px-2 py-0.5 rounded border font-mono text-[11px] font-semibold ${
                  cockpit.portfolio_stress.stress_gate_passed
                    ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                    : "border-rose-200 bg-rose-50 text-rose-800"
                }`}
              >
                STRESS GATE: {cockpit.portfolio_stress.stress_gate_passed ? "PASS" : "BREACH"} · Worst ₹
                {cockpit.portfolio_stress.worst_stress_loss_inr} ({cockpit.portfolio_stress.worst_stress_loss_pct}%)
              </span>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5 font-mono tabular-nums">
              <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1">
                <div className="text-[10px] text-terminal-muted">PORTFOLIO GREEKS (SPOT {cockpit.portfolio_greeks.spot_ref_price})</div>
                <div className="text-terminal-text font-semibold">
                  Δ {cockpit.portfolio_greeks.net_delta} · Γ {cockpit.portfolio_greeks.net_gamma}
                </div>
                <div className="text-terminal-secondary">
                  Vega ₹{cockpit.portfolio_greeks.net_vega} · Θ ₹{cockpit.portfolio_greeks.net_theta}/d
                </div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1">
                <div className="text-[10px] text-terminal-muted">MARGIN UTILIZATION ({cockpit.margin_utilization_pct}%)</div>
                <div className="text-terminal-text font-semibold">
                  Used ₹{cockpit.used_margin_inr} / Avail ₹{cockpit.available_margin_inr}
                </div>
                <div className="text-terminal-secondary">
                  Equity ₹{cockpit.broker_equity_inr} · Day P&amp;L ₹{cockpit.today_pnl_inr}
                </div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1">
                <div className="text-[10px] text-terminal-muted">DRAWDOWN LADDER</div>
                <div className="font-semibold text-amber-800">
                  Tier {cockpit.drawdown_ladder.current_tier} ({cockpit.drawdown_ladder.size_multiplier}x size)
                </div>
                <div className="text-[11px] text-terminal-muted truncate">{cockpit.drawdown_ladder.reason}</div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1">
                <div className="text-[10px] text-terminal-muted">MFA GOVERNANCE SWITCHES</div>
                <div className="text-terminal-text font-semibold">
                  Kill Deact MFA: YES · Approvals MFA: YES
                </div>
                <div className="text-[11px] text-terminal-secondary">
                  Live Stages: {cockpit.scaling_ladders.filter((x) => x.current_stage !== "PAPER_SHADOW").length} /{" "}
                  {cockpit.scaling_ladders.length}
                </div>
              </div>
            </div>

            <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-1.5 font-mono text-[11px] tabular-nums">
              {cockpit.portfolio_stress.scenarios.map((sc) => (
                <div
                  key={sc.scenario}
                  className={`rounded border px-2 py-1.5 ${
                    sc.scenario === "SPOT_-3PCT_VOL_+10PTS"
                      ? "border-amber-300 bg-amber-50/70"
                      : "border-terminal-border bg-terminal-bg"
                  }`}
                >
                  <div className="text-[10px] text-terminal-muted truncate">{sc.scenario}</div>
                  <div
                    className={`font-semibold ${
                      Number(sc.estimated_pnl_inr) < 0 ? "text-rose-700" : "text-emerald-700"
                    }`}
                  >
                    ₹{sc.estimated_pnl_inr}
                  </div>
                </div>
              ))}
            </div>

            {cockpit.margin_trajectory.length > 0 && (
              <div className="space-y-1 font-mono text-[10px]">
                <div className="text-terminal-muted">RECENT MARGIN UTILIZATION TRAJECTORY</div>
                <div className="flex flex-wrap gap-1.5">
                  {cockpit.margin_trajectory.map((m) => (
                    <span
                      key={m.trade_date}
                      className="px-2 py-0.5 rounded border border-terminal-border bg-terminal-bg text-terminal-secondary"
                    >
                      {m.trade_date}: {m.utilization_pct}% (₹{m.open_exposure_inr})
                    </span>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}

        <div className="terminal-card p-4 space-y-3 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-terminal-text">
                Phase 5 Safety-Incident Lock &amp; Scaling Ladder Status
              </h2>
              <p className="text-[11px] text-terminal-muted">
                Any live safety incident forces live trading OFF until cleared with fresh MFA step-up; trailing 30-trade negative expectancy auto-demotes strategies to shadow.
              </p>
            </div>
            <Link
              href="/strategy-lab"
              className="px-2.5 py-1 rounded border border-sky-300 bg-sky-50 hover:bg-sky-100 text-sky-900 font-mono font-semibold"
            >
              Manage Scaling Ladder ({ladderSummary.filter((x) => x.current_stage !== "PAPER_SHADOW").length} Live /{" "}
              {ladderSummary.filter((x) => x.demotion.is_demoted).length} Demoted)
            </Link>
          </div>
          {status?.live_safety_review_required ? (
            <form onSubmit={clearSafetyReview} className="rounded border border-rose-300 bg-rose-50/70 p-3 space-y-2.5">
              <div className="font-mono font-semibold text-rose-900">
                LIVE SAFETY REVIEW REQUIRED: {status.live_safety_incident_reason ?? "SAFETY_INCIDENT"} (
                {status.live_safety_incident_at ?? ""})
              </div>
              <input
                type="text"
                aria-label="Safety review resolution notes"
                value={reviewNotes}
                onChange={(e) => setReviewNotes(e.target.value)}
                className="terminal-input w-full font-mono"
              />
              <label className="flex items-center gap-2 text-rose-900 cursor-pointer">
                <input
                  type="checkbox"
                  checked={confirmReview}
                  onChange={(e) => setConfirmReview(e.target.checked)}
                />
                <span>Confirm manual incident review completed (fresh MFA step-up required)</span>
              </label>
              <button
                type="submit"
                className="px-3 py-1.5 rounded bg-rose-700 hover:bg-rose-800 text-white font-semibold"
              >
                Clear Safety Lock (Keep Live OFF)
              </button>
            </form>
          ) : (
            <div className="text-[11px] font-mono text-emerald-800 bg-emerald-50 border border-emerald-200 rounded px-2.5 py-1.5">
              SAFETY INCIDENT LOCK: CLEAR{" "}
              {status?.live_safety_reviewed_at ? `(Last reviewed: ${status.live_safety_reviewed_at})` : ""}
            </div>
          )}
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div
            className={`rounded-lg border p-4 space-y-3 shadow-panel ${
              status?.kill_switch_active
                ? "border-rose-300 bg-rose-50/50"
                : "border-rose-200 bg-terminal-panel"
            }`}
          >
            <h2 className="text-sm font-semibold text-rose-800 flex items-center gap-2">
              <AlertOctagon className="w-4 h-4 text-rose-700" aria-hidden="true" />
              <span>Emergency Global Kill Switch</span>
            </h2>
            <p className="text-xs text-terminal-muted">
              Immediately halts new proposals/orders and cancels open orders with broker confirmation.
            </p>
            <input
              type="text"
              aria-label="Kill switch reason"
              value={ksReason}
              onChange={(e) => setKsReason(e.target.value)}
              className="terminal-input w-full text-xs"
              placeholder="Reason for activation/deactivation"
            />
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                onClick={() => toggleKillSwitch(true)}
                className="px-3 py-1.5 rounded-md bg-rose-700 hover:bg-rose-800 text-xs font-semibold text-white shadow-panel transition-colors"
              >
                Activate Kill Switch
              </button>
              <button
                type="button"
                onClick={() => toggleKillSwitch(false)}
                className="px-3 py-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface text-xs font-medium text-terminal-secondary shadow-panel transition-colors"
              >
                Deactivate
              </button>
            </div>
          </div>

          {limits && (
            <form onSubmit={saveLimits} className="terminal-card p-4 space-y-3 text-xs">
              <h2 className="text-sm font-semibold text-terminal-text">
                Configurable Capital &amp; Loss Limits
              </h2>
              <div className="grid grid-cols-2 gap-2.5 font-mono tabular-nums">
                <label className="space-y-1">
                  <span className="text-terminal-muted font-medium block">Capital (INR)</span>
                  <input
                    type="text"
                    value={limits.capital_inr}
                    onChange={(e) => setLimits({ ...limits, capital_inr: e.target.value })}
                    className="terminal-input w-full"
                  />
                </label>
                <label className="space-y-1">
                  <span className="text-terminal-muted font-medium block">Risk / Trade (%)</span>
                  <input
                    type="text"
                    value={limits.risk_per_trade_pct}
                    onChange={(e) =>
                      setLimits({ ...limits, risk_per_trade_pct: e.target.value })
                    }
                    className="terminal-input w-full"
                  />
                </label>
                <label className="col-span-2 space-y-1">
                  <span className="text-terminal-muted font-medium block">
                    Style Risk Caps: Scalping / Intraday / Swing (%)
                  </span>
                  <div className="grid grid-cols-3 gap-1.5">
                    <input
                      type="text"
                      aria-label="Scalping risk %"
                      value={limits.scalping_risk_pct ?? "1.00"}
                      onChange={(e) =>
                        setLimits({ ...limits, scalping_risk_pct: e.target.value })
                      }
                      className="terminal-input w-full"
                    />
                    <input
                      type="text"
                      aria-label="Intraday risk %"
                      value={limits.intraday_risk_pct ?? limits.risk_per_trade_pct}
                      onChange={(e) =>
                        setLimits({ ...limits, intraday_risk_pct: e.target.value })
                      }
                      className="terminal-input w-full"
                    />
                    <input
                      type="text"
                      aria-label="Swing risk %"
                      value={limits.swing_risk_pct ?? "1.50"}
                      onChange={(e) =>
                        setLimits({ ...limits, swing_risk_pct: e.target.value })
                      }
                      className="terminal-input w-full"
                    />
                  </div>
                </label>
                <label className="space-y-1">
                  <span className="text-terminal-muted font-medium block">Daily Loss Cap (%)</span>
                  <input
                    type="text"
                    value={limits.daily_loss_limit_pct}
                    onChange={(e) =>
                      setLimits({ ...limits, daily_loss_limit_pct: e.target.value })
                    }
                    className="terminal-input w-full"
                  />
                </label>
                <label className="space-y-1">
                  <span className="text-terminal-muted font-medium block">Max Open Positions</span>
                  <input
                    type="number"
                    value={limits.max_simultaneous_positions}
                    onChange={(e) =>
                      setLimits({ ...limits, max_simultaneous_positions: Number(e.target.value) })
                    }
                    className="terminal-input w-full"
                  />
                </label>
              </div>
              <label className="flex items-center gap-2 text-terminal-secondary cursor-pointer">
                <input
                  type="checkbox"
                  checked={confirmEdit}
                  onChange={(e) => setConfirmEdit(e.target.checked)}
                  className="rounded border-terminal-border-strong text-sky-700 focus:ring-sky-600"
                />
                <span>Confirm audit-logged modification of risk limits</span>
              </label>
              <button
                type="submit"
                className="px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 text-white font-semibold shadow-panel transition-colors"
              >
                Update Risk Limits
              </button>
            </form>
          )}
        </div>

        {marketEvents?.event_risk_active && (
          <NoticeBanner
            tone="warning"
            message={`EVENT RISK BLOCK ACTIVE: ${marketEvents.blocking_events
              .map((b) => b.title)
              .join(", ")}. New proposals & live orders are halted until dismissed.`}
          />
        )}

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="terminal-card p-4 space-y-3 text-xs">
            <h2 className="text-sm font-semibold text-terminal-text">
              Macro / News Event Calendar Guard
            </h2>
            <form onSubmit={createMarketEvent} className="grid grid-cols-1 sm:grid-cols-4 gap-2 font-mono">
              <input
                type="text"
                aria-label="Event title"
                placeholder="e.g. RBI MPC / CPI Print"
                value={eventTitle}
                onChange={(e) => setEventTitle(e.target.value)}
                className="terminal-input sm:col-span-2"
              />
              <select
                aria-label="Event category"
                value={eventCategory}
                onChange={(e) => setEventCategory(e.target.value)}
                className="terminal-input"
              >
                <option value="MACRO">MACRO</option>
                <option value="EXPIRY">EXPIRY</option>
                <option value="EARNINGS">EARNINGS</option>
                <option value="CUSTOM">CUSTOM</option>
              </select>
              <select
                aria-label="Event impact"
                value={eventImpact}
                onChange={(e) => setEventImpact(e.target.value as "HIGH" | "MEDIUM" | "LOW")}
                className="terminal-input"
              >
                <option value="HIGH">HIGH</option>
                <option value="MEDIUM">MEDIUM</option>
                <option value="LOW">LOW</option>
              </select>
              <label className="sm:col-span-2 flex items-center gap-2 text-terminal-secondary cursor-pointer font-sans">
                <input
                  type="checkbox"
                  checked={eventBlockTrades}
                  onChange={(e) => setEventBlockTrades(e.target.checked)}
                />
                <span>Block new proposals/orders during event</span>
              </label>
              <button
                type="submit"
                className="sm:col-span-2 px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 text-white font-sans font-semibold"
              >
                Add Macro Event
              </button>
            </form>
            <div className="space-y-1.5 font-mono">
              {(marketEvents?.events ?? []).length === 0 ? (
                <div className="text-terminal-muted font-sans">No active macro/news events logged.</div>
              ) : (
                (marketEvents?.events ?? []).map((ev) => (
                  <div
                    key={ev.id}
                    className="rounded-md border border-terminal-border bg-terminal-bg px-2.5 py-2 flex items-center justify-between gap-2"
                  >
                    <div>
                      <div className="font-semibold text-terminal-text">
                        {ev.title}{" "}
                        <span className="text-[10px] text-amber-700">
                          [{ev.category} · {ev.impact_level}]
                        </span>
                      </div>
                      <div className="text-[10px] text-terminal-muted">
                        {ev.event_date} · {ev.block_new_trades ? "BLOCKS TRADES" : "ADVISORY"}
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={() => deleteMarketEvent(ev.id)}
                      className="px-2 py-0.5 rounded border border-rose-200 bg-rose-50 text-rose-700 text-[10px] font-semibold"
                    >
                      Remove
                    </button>
                  </div>
                ))
              )}
            </div>
          </div>

          <div className="terminal-card p-4 space-y-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <h2 className="text-sm font-semibold text-terminal-text">
                  FII / DII Institutional Flow (Cr INR)
                </h2>
                {fiiList[0] && (
                  <span
                    className={`px-2 py-0.5 rounded-full text-[10px] font-mono font-semibold border ${
                      fiiList[0].source === "NSE_AUTO" || (fiiList[0].notes ?? "").startsWith("NSE Auto-Sync")
                        ? "border-sky-200 bg-sky-50 text-sky-700"
                        : "border-slate-200 bg-slate-50 text-slate-600"
                    }`}
                  >
                    {fiiList[0].source === "NSE_AUTO" || (fiiList[0].notes ?? "").startsWith("NSE Auto-Sync")
                      ? "NSE AUTO-SYNC"
                      : "MANUAL"}
                  </span>
                )}
              </div>
              <button
                type="button"
                onClick={syncFiiDiiFromNse}
                disabled={fiiSyncing}
                className="px-2.5 py-1 rounded border border-sky-300 bg-sky-50 hover:bg-sky-100 text-sky-800 text-[11px] font-semibold disabled:opacity-60"
              >
                {fiiSyncing ? "Syncing NSE..." : "Sync Live from NSE"}
              </button>
            </div>
            <p className="text-[11px] text-terminal-muted">
              Auto-syncs official NSE Cash FII/DII &amp; Index Futures OI on startup and hourly (EOD published
              ~18:30 IST). Use the inputs below only for a manual override.
            </p>
            <form onSubmit={saveFiiDii} className="grid grid-cols-3 gap-2 font-mono">
              <label className="space-y-1">
                <span className="text-terminal-muted block">FII Cash</span>
                <input
                  type="text"
                  aria-label="FII net cash"
                  value={fiiCash}
                  onChange={(e) => setFiiCash(e.target.value)}
                  className="terminal-input w-full"
                />
              </label>
              <label className="space-y-1">
                <span className="text-terminal-muted block">DII Cash</span>
                <input
                  type="text"
                  aria-label="DII net cash"
                  value={diiCash}
                  onChange={(e) => setDiiCash(e.target.value)}
                  className="terminal-input w-full"
                />
              </label>
              <label className="space-y-1">
                <span className="text-terminal-muted block">FII Idx Fut</span>
                <input
                  type="text"
                  aria-label="FII index futures"
                  value={fiiFut}
                  onChange={(e) => setFiiFut(e.target.value)}
                  className="terminal-input w-full"
                />
              </label>
              <button
                type="submit"
                className="col-span-3 px-3 py-1.5 rounded-md bg-emerald-700 hover:bg-emerald-800 text-white font-sans font-semibold"
              >
                Save Manual Override
              </button>
            </form>
            <div className="space-y-1.5 font-mono">
              {fiiList.slice(0, 4).map((f) => (
                <div
                  key={f.id}
                  className="rounded-md border border-terminal-border bg-terminal-bg px-2.5 py-1.5 space-y-0.5"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-terminal-secondary">
                      {f.trade_date} · FII ₹{f.fii_net_cash_inr} · DII ₹{f.dii_net_cash_inr}
                    </span>
                    <span
                      className={`font-semibold ${
                        f.net_bias === "BULLISH"
                          ? "text-emerald-700"
                          : f.net_bias === "BEARISH"
                            ? "text-rose-700"
                            : "text-terminal-muted"
                      }`}
                    >
                      {f.net_bias}
                    </span>
                  </div>
                  {f.notes && <div className="text-[10px] font-sans text-terminal-muted truncate">{f.notes}</div>}
                </div>
              ))}
            </div>
          </div>
        </div>

        <div className="terminal-card overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
            Risk Events &amp; Rejections
          </div>
          <table className="w-full text-left text-xs font-mono">
            <thead className="terminal-table-head">
              <tr>
                <th className="px-3 py-2.5">Timestamp</th>
                <th className="px-3 py-2.5">Severity</th>
                <th className="px-3 py-2.5">Event</th>
                <th className="px-3 py-2.5">Message</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border">
              {events.length === 0 ? (
                <tr>
                  <td colSpan={4} className="px-3 py-6 text-center text-terminal-muted font-sans">
                    No risk events recorded.
                  </td>
                </tr>
              ) : (
                events.map((ev) => (
                  <tr key={ev.id} className="hover:bg-terminal-surface/60 transition-colors">
                    <td className="px-3 py-2 text-terminal-secondary">{ev.occurred_at}</td>
                    <td className="px-3 py-2 text-amber-800 font-semibold">{ev.severity}</td>
                    <td className="px-3 py-2 text-sky-700 font-semibold">{ev.event_type}</td>
                    <td className="px-3 py-2 text-terminal-text font-sans">{ev.message}</td>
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
