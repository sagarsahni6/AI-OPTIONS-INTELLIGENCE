"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import type { AuditLogEntry, IntegrationHealthItem, MarketSessionStatus, ReadinessStatus } from "@/types/trading";

export default function SystemPage() {
  const [readiness, setReadiness] = useState<ReadinessStatus | null>(null);
  const [marketStatus, setMarketStatus] = useState<MarketSessionStatus | null>(null);
  const [holidayInput, setHolidayInput] = useState("");
  const [marketBusy, setMarketBusy] = useState(false);
  const [marketNotice, setMarketNotice] = useState<string | null>(null);
  const [integrations, setIntegrations] = useState<IntegrationHealthItem[]>([]);
  const [logs, setLogs] = useState<AuditLogEntry[]>([]);
  const [authNotice, setAuthNotice] = useState<string | null>(null);

  useEffect(() => {
    apiRequest<ReadinessStatus>("/system/readiness").then(setReadiness).catch(() => { });
    apiRequest<MarketSessionStatus>("/system/market-status")
      .then((ms) => {
        setMarketStatus(ms);
        setHolidayInput((ms.custom_holidays || []).join(", "));
      })
      .catch(() => { });
    if (!getStoredAccessToken()) {
      setAuthNotice("Sign in as TRADER or ADMIN to inspect integration status and audit logs.");
      return;
    }
    apiRequest<IntegrationHealthItem[]>("/system/integrations")
      .then(setIntegrations)
      .catch(() => { });
    apiRequest<AuditLogEntry[]>("/system/logs?limit=25")
      .then(setLogs)
      .catch((err) => setAuthNotice(err instanceof Error ? err.message : "Logs restricted"));
  }, []);

  async function saveMarketControls(overrideVal?: boolean) {
    setMarketBusy(true);
    setMarketNotice(null);
    try {
      const holidays = holidayInput
        .split(/[\s,]+/)
        .map((s) => s.trim())
        .filter((s) => s.length > 0);
      const updated = await apiRequest<MarketSessionStatus>("/system/market-controls", {
        method: "PUT",
        body: JSON.stringify({
          after_hours_testing_override:
            overrideVal !== undefined ? overrideVal : marketStatus?.after_hours_override ?? false,
          custom_holidays: holidays,
        }),
      });
      setMarketStatus(updated);
      setHolidayInput((updated.custom_holidays || []).join(", "));
      setMarketNotice(
        updated.after_hours_override
          ? "After-Hours Testing Override enabled for simulated PAPER testing."
          : "Strict NSE Market-Closed Stop-All enforcement saved."
      );
    } catch (err) {
      setMarketNotice(err instanceof Error ? err.message : "Failed to update market controls");
    } finally {
      setMarketBusy(false);
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="System Monitoring & Audit Trail"
          subtitle="Readiness probes, broker/AI integration health, and immutable audit logs"
        />

        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          <div className="terminal-card p-4 text-xs font-mono space-y-1">
            <div className="text-[11px] text-terminal-muted">READINESS</div>
            <div
              className={`text-base font-semibold ${readiness?.ready ? "text-emerald-700" : "text-amber-700"
                }`}
            >
              {readiness?.ready ? "READY" : "CHECKING"}
            </div>
            <div className="text-terminal-muted">
              DB: {readiness?.database || "-"} | Redis: {readiness?.redis || "-"}
            </div>
          </div>
          {integrations.map((item) => (
            <div key={item.service_name} className="terminal-card p-4 text-xs font-mono space-y-1">
              <div className="text-[11px] text-terminal-muted uppercase">{item.service_name}</div>
              <div className="text-base font-semibold text-sky-700">{item.status}</div>
              <div className="text-terminal-muted truncate">
                {item.last_error || JSON.stringify(item.details)}
              </div>
            </div>
          ))}
        </div>

        {authNotice && (
          <NoticeBanner message={authNotice} tone="warning" showSignIn={!getStoredAccessToken()} />
        )}

        {marketStatus && (
          <div className="terminal-card p-4 space-y-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="space-y-0.5">
                <div className="text-[11px] font-mono uppercase tracking-wider text-terminal-muted">
                  NSE Market Session &amp; Stop-All Guard
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <span
                    className={`px-2 py-0.5 rounded border font-mono font-semibold text-[11px] ${marketStatus.is_open
                        ? "bg-emerald-50 border-emerald-200 text-emerald-800"
                        : "bg-rose-50 border-rose-200 text-rose-800"
                      }`}
                  >
                    {marketStatus.state}
                  </span>
                  <span className="text-terminal-secondary">{marketStatus.reason}</span>
                </div>
              </div>
              <button
                type="button"
                disabled={marketBusy || !getStoredAccessToken() || Boolean(readiness?.live_execution_enabled)}
                onClick={() => void saveMarketControls(!marketStatus.after_hours_override)}
                className={`px-3 py-1.5 rounded-md border font-mono font-semibold transition-colors disabled:opacity-50 ${marketStatus.after_hours_override
                    ? "bg-sky-700 border-sky-700 text-white hover:bg-sky-800"
                    : "bg-terminal-panel border-terminal-border-strong text-terminal-text hover:bg-terminal-surface"
                  }`}
              >
                {marketStatus.after_hours_override
                  ? "Disable After-Hours Override"
                  : "Enable After-Hours Testing Override"}
              </button>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3 font-mono text-[11px]">
              <div className="rounded border border-terminal-border bg-terminal-bg/50 p-2.5 space-y-1">
                <div className="text-terminal-muted">PAUSED SERVICES WHEN CLOSED</div>
                <div className="text-terminal-secondary">
                  {marketStatus.paused_services.length > 0
                    ? marketStatus.paused_services.join(", ")
                    : "None (all streaming, monitors & scanner active)"}
                </div>
                <div className="text-terminal-muted">Next NSE Open (IST): {marketStatus.next_open_ist}</div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-bg/50 p-2.5 space-y-1.5">
                <label className="block text-terminal-muted">
                  Custom NSE Holidays (YYYY-MM-DD, comma-separated)
                </label>
                <div className="flex gap-2">
                  <input
                    type="text"
                    value={holidayInput}
                    onChange={(e) => setHolidayInput(e.target.value)}
                    placeholder="2026-12-25, 2027-01-26"
                    className="terminal-input flex-1"
                  />
                  <button
                    type="button"
                    disabled={marketBusy || !getStoredAccessToken()}
                    onClick={() => void saveMarketControls()}
                    className="px-3 py-1 rounded border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface disabled:opacity-50 text-terminal-text font-semibold"
                  >
                    Save Holidays
                  </button>
                </div>
              </div>
            </div>
            {marketNotice && <NoticeBanner message={marketNotice} tone="info" />}
          </div>
        )}

        <div className="terminal-card overflow-hidden">
          <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
            Recent Audit Events
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs font-mono">
              <thead className="terminal-table-head">
                <tr>
                  <th className="px-3 py-2.5">Timestamp (UTC)</th>
                  <th className="px-3 py-2.5">Action</th>
                  <th className="px-3 py-2.5">Resource</th>
                  <th className="px-3 py-2.5">Correlation ID</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-terminal-border">
                {logs.length === 0 ? (
                  <tr>
                    <td colSpan={4} className="px-3 py-6 text-center text-terminal-muted font-sans">
                      No audit records loaded.
                    </td>
                  </tr>
                ) : (
                  logs.map((row) => (
                    <tr key={row.id} className="hover:bg-terminal-surface/60 transition-colors">
                      <td className="px-3 py-2 whitespace-nowrap text-terminal-secondary">
                        {row.occurred_at}
                      </td>
                      <td className="px-3 py-2 text-sky-700 font-semibold">{row.action}</td>
                      <td className="px-3 py-2 text-terminal-text">{row.resource_type}</td>
                      <td className="px-3 py-2 text-terminal-muted">
                        {row.correlation_id || "-"}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </AppShell>
  );
}
