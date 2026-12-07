"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import type { AuditLogEntry, IntegrationHealthItem, ReadinessStatus } from "@/types/trading";

export default function SystemPage() {
  const [readiness, setReadiness] = useState<ReadinessStatus | null>(null);
  const [integrations, setIntegrations] = useState<IntegrationHealthItem[]>([]);
  const [logs, setLogs] = useState<AuditLogEntry[]>([]);
  const [authNotice, setAuthNotice] = useState<string | null>(null);

  useEffect(() => {
    apiRequest<ReadinessStatus>("/system/readiness").then(setReadiness).catch(() => {});
    if (!getStoredAccessToken()) {
      setAuthNotice("Sign in as TRADER or ADMIN to inspect integration status and audit logs.");
      return;
    }
    apiRequest<IntegrationHealthItem[]>("/system/integrations")
      .then(setIntegrations)
      .catch(() => {});
    apiRequest<AuditLogEntry[]>("/system/logs?limit=25")
      .then(setLogs)
      .catch((err) => setAuthNotice(err instanceof Error ? err.message : "Logs restricted"));
  }, []);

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
              className={`text-base font-semibold ${
                readiness?.ready ? "text-emerald-700" : "text-amber-700"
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
