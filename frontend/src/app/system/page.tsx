"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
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
        <div className="border-b border-terminal-border pb-3">
          <h1 className="text-lg font-semibold text-white">System Monitoring &amp; Audit Trail</h1>
          <p className="text-xs text-terminal-muted">
            Readiness probes, broker/AI integration health, and immutable audit logs
          </p>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          <div className="rounded-lg border border-terminal-border bg-terminal-panel p-4 text-xs font-mono space-y-1">
            <div className="text-terminal-muted">READINESS</div>
            <div className={`text-base font-semibold ${readiness?.ready ? "text-emerald-300" : "text-amber-300"}`}>
              {readiness?.ready ? "READY" : "CHECKING"}
            </div>
            <div className="text-terminal-muted">
              DB: {readiness?.database || "-"} | Redis: {readiness?.redis || "-"}
            </div>
          </div>
          {integrations.map((item) => (
            <div
              key={item.service_name}
              className="rounded-lg border border-terminal-border bg-terminal-panel p-4 text-xs font-mono space-y-1"
            >
              <div className="text-terminal-muted uppercase">{item.service_name}</div>
              <div className="text-base font-semibold text-sky-300">{item.status}</div>
              <div className="text-terminal-muted truncate">
                {item.last_error || JSON.stringify(item.details)}
              </div>
            </div>
          ))}
        </div>

        {authNotice && (
          <div className="rounded border border-amber-500/40 bg-amber-500/10 text-amber-200 px-3 py-2 text-xs">
            {authNotice}
          </div>
        )}

        <div className="rounded-lg border border-terminal-border bg-terminal-panel overflow-hidden">
          <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono uppercase tracking-wider text-terminal-muted">
            Recent Audit Events
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs font-mono">
              <thead className="bg-terminal-bg/60 text-terminal-muted border-b border-terminal-border">
                <tr>
                  <th className="px-3 py-2">Timestamp (UTC)</th>
                  <th className="px-3 py-2">Action</th>
                  <th className="px-3 py-2">Resource</th>
                  <th className="px-3 py-2">Correlation ID</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-terminal-border/60">
                {logs.length === 0 ? (
                  <tr>
                    <td colSpan={4} className="px-3 py-4 text-center text-terminal-muted">
                      No audit records loaded.
                    </td>
                  </tr>
                ) : (
                  logs.map((row) => (
                    <tr key={row.id} className="hover:bg-terminal-surface/50">
                      <td className="px-3 py-2 whitespace-nowrap">{row.occurred_at}</td>
                      <td className="px-3 py-2 text-sky-300">{row.action}</td>
                      <td className="px-3 py-2">{row.resource_type}</td>
                      <td className="px-3 py-2 text-terminal-muted">{row.correlation_id || "-"}</td>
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
