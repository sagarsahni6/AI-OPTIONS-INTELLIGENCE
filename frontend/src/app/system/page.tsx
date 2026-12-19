"use client";

import React, { useCallback, useRef, useState } from "react";
import Link from "next/link";
import { AppShell } from "@/components/common/AppShell";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { Button, PanelError, SkeletonRows, StaleChip, StatusPill, type PillTone } from "@/components/common/ui";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import { usePolling } from "@/lib/polling";
import type { AuditLogEntry, IntegrationHealthItem, MarketSessionStatus, ReadinessStatus } from "@/types/trading";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";

function formatIstDateTime(iso: string | null | undefined): string {
  if (!iso) return "Unavailable";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "Unavailable";
  return (
    new Intl.DateTimeFormat("en-IN", {
      timeZone: "Asia/Kolkata",
      day: "2-digit",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(d) + " IST"
  );
}

function integrationTone(status: string): PillTone {
  const s = status.toUpperCase();
  if (s === "HEALTHY" || s === "OK" || s === "CONNECTED") return "profit";
  if (s === "DEGRADED" || s === "PARTIAL") return "warn";
  if (s === "DOWN" || s === "ERROR" || s === "FAILED") return "loss";
  return "neutral";
}

const HOLIDAY_RE = /^\d{4}-\d{2}-\d{2}$/;

function validateHolidays(raw: string): { holidays: string[]; error: string | null } {
  const parts = raw
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter((s) => s.length > 0);
  for (const p of parts) {
    if (!HOLIDAY_RE.test(p)) {
      return { holidays: [], error: `"${p}" is not a valid date. Use YYYY-MM-DD, comma-separated.` };
    }
    const d = new Date(`${p}T00:00:00Z`);
    if (Number.isNaN(d.getTime()) || d.toISOString().slice(0, 10) !== p) {
      return { holidays: [], error: `"${p}" is not a real calendar date.` };
    }
  }
  return { holidays: [...new Set(parts)].sort(), error: null };
}

export default function SystemPage() {
  const [readiness, setReadiness] = useState<ReadinessStatus | null>(null);
  const [readinessError, setReadinessError] = useState<string | null>(null);
  const [marketStatus, setMarketStatus] = useState<MarketSessionStatus | null>(null);
  const [marketError, setMarketError] = useState<string | null>(null);
  const [holidayInput, setHolidayInput] = useState("");
  const [holidayError, setHolidayError] = useState<string | null>(null);
  const [marketBusy, setMarketBusy] = useState(false);
  const [marketNotice, setMarketNotice] = useState<{ tone: "success" | "error"; text: string } | null>(null);
  const [confirmOverride, setConfirmOverride] = useState<boolean | null>(null);
  const [integrations, setIntegrations] = useState<IntegrationHealthItem[] | null>(null);
  const [integrationsError, setIntegrationsError] = useState<string | null>(null);
  const [logs, setLogs] = useState<AuditLogEntry[] | null>(null);
  const [logsError, setLogsError] = useState<string | null>(null);
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);
  const holidayDirtyRef = useRef(false);
  const [signedIn, setSignedIn] = useState<boolean | null>(null);

  const loadAll = useCallback(async () => {
    const hasToken = Boolean(getStoredAccessToken());
    setSignedIn(hasToken);
    let anyProbeOk = false;

    try {
      const r = await apiRequest<ReadinessStatus>("/system/readiness");
      setReadiness(r);
      setReadinessError(null);
      anyProbeOk = true;
    } catch (err) {
      setReadinessError(err instanceof Error ? err.message : "Readiness probe failed");
    }

    try {
      const ms = await apiRequest<MarketSessionStatus>("/system/market-status");
      setMarketStatus(ms);
      setMarketError(null);
      anyProbeOk = true;
      // Never refill an input the operator is editing — clearing all
      // holidays must survive the next poll (L3).
      if (!holidayDirtyRef.current) {
        setHolidayInput((ms.custom_holidays || []).join(", "));
      }
    } catch (err) {
      setMarketError(err instanceof Error ? err.message : "Market status request failed");
    }

    if (!hasToken) {
      setIntegrations(null);
      setLogs(null);
      if (anyProbeOk) setUpdatedAt(Date.now());
      return;
    }

    try {
      const items = await apiRequest<IntegrationHealthItem[]>("/system/integrations");
      setIntegrations(items);
      setIntegrationsError(null);
      anyProbeOk = true;
    } catch (err) {
      setIntegrationsError(err instanceof Error ? err.message : "Integration status request failed");
    }

    try {
      const rows = await apiRequest<AuditLogEntry[]>("/system/logs?limit=25");
      setLogs(rows);
      setLogsError(null);
      anyProbeOk = true;
    } catch (err) {
      setLogsError(err instanceof Error ? err.message : "Audit log request failed");
    }

    // A round where every probe failed must not stamp the page fresh (M1).
    if (anyProbeOk) setUpdatedAt(Date.now());
  }, []);

  usePolling(loadAll, 15000);

  async function saveMarketControls(overrideVal?: boolean) {
    const { holidays, error } = validateHolidays(holidayInput);
    if (error) {
      setHolidayError(error);
      return;
    }
    setHolidayError(null);
    setMarketBusy(true);
    setMarketNotice(null);
    try {
      const updated = await apiRequest<MarketSessionStatus>("/system/market-controls", {
        method: "PUT",
        body: JSON.stringify({
          after_hours_testing_override:
            overrideVal !== undefined ? overrideVal : marketStatus?.after_hours_override ?? false,
          custom_holidays: holidays,
        }),
      });
      setMarketStatus(updated);
      holidayDirtyRef.current = false;
      setHolidayInput((updated.custom_holidays || []).join(", "));
      setMarketNotice({
        tone: "success",
        text: updated.after_hours_override
          ? "After-Hours Testing Override enabled for simulated PAPER testing."
          : "Strict NSE Market-Closed Stop-All enforcement saved.",
      });
    } catch (err) {
      setMarketNotice({
        tone: "error",
        text: err instanceof Error ? err.message : "Failed to update market controls",
      });
    } finally {
      setMarketBusy(false);
      setConfirmOverride(null);
    }
  }

  const liveEnabled = Boolean(readiness?.live_execution_enabled);

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="System Monitoring & Audit Trail"
          subtitle="Readiness probes, broker/AI integration health, and immutable audit logs"
          actions={
            <div className="flex flex-wrap items-center gap-2">
              <StaleChip updatedAt={updatedAt} staleAfterMs={30000} warnAfterMs={16000} />
              <Button variant="outline" onClick={() => void loadAll()}>
                Refresh
              </Button>
            </div>
          }
        />

        {signedIn === false && (
          <NoticeBanner
            message="Sign in as TRADER or ADMIN to inspect integration status and audit logs. Readiness market-session below are public probes."
            tone="warning"
            showSignIn
          />
        )}

        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          <div className="terminal-card p-4 text-xs font-mono space-y-1.5" aria-live="polite">
            <div className="text-data text-terminal-muted">READINESS</div>
            {readinessError && !readiness ? (
              <>
                <div className="text-base font-semibold text-loss">PROBE FAILED</div>
                <div className="text-terminal-muted">{readinessError}</div>
                <Button variant="outline" onClick={() => void loadAll()}>
                  Retry probe
                </Button>
              </>
            ) : !readiness ? (
              <>
                <div className="text-base font-semibold text-terminal-muted">Loading readiness…</div>
                <SkeletonRows rows={2} />
              </>
            ) : (
              <>
                <div className={`text-base font-semibold ${readiness.ready ? "text-profit" : "text-warn"}`}>
                  {readiness.ready ? "READY" : "NOT READY"}
                </div>
                <div className="text-terminal-muted">
                  DB: {readiness.database || "Unavailable"} | Redis: {readiness.redis || "Unavailable"}
                </div>
                <div className="text-terminal-muted">
                  Broker adapter: {readiness.broker_adapter || "Unavailable"} · Mode: {readiness.trading_mode}
                </div>
                <div>
                  <StatusPill tone={readiness.live_execution_enabled ? "live" : "paper"}>
                    {readiness.live_execution_enabled ? "LIVE EXECUTION ENABLED" : "LIVE EXECUTION OFF"}
                  </StatusPill>
                </div>
                {readinessError && (
                  <div className="text-loss">Last refresh failed: {readinessError} (showing previous values)</div>
                )}
              </>
            )}
          </div>

          {signedIn && integrations === null && !integrationsError && (
            <div className="terminal-card p-4">
              <SkeletonRows rows={3} />
            </div>
          )}
          {signedIn && integrationsError && (
            <PanelError
              message={`Integration status unavailable: ${integrationsError}`}
              onRetry={() => void loadAll()}
              className="md:col-span-2"
            />
          )}
          {signedIn && integrations !== null && integrations.length === 0 && !integrationsError && (
            <div className="terminal-card p-4 text-xs text-terminal-muted md:col-span-2">
              No integration health records reported by the backend yet.
            </div>
          )}
          {integrations?.map((item) => (
            <div key={item.service_name} className="terminal-card p-4 text-xs font-mono space-y-1.5">
              <div className="text-data text-terminal-muted uppercase">{item.service_name}</div>
              <div className="flex flex-wrap items-center gap-2">
                <StatusPill tone={integrationTone(item.status)}>{item.status}</StatusPill>
                <span className="text-terminal-muted tabular-nums">
                  Latency: {item.latency_ms !== null && item.latency_ms !== undefined ? `${item.latency_ms} ms` : "Unavailable"}
                </span>
              </div>
              <div className="text-terminal-muted">Checked: {formatIstDateTime(item.last_checked_at)}</div>
              {item.last_error && <div className="text-loss break-words">Error: {item.last_error}</div>}
              {item.details && Object.keys(item.details).length > 0 && (
                <details className="text-terminal-muted">
                  <summary className="cursor-pointer min-h-[40px] flex items-center text-terminal-secondary font-semibold">
                    Details
                  </summary>
                  <pre className="whitespace-pre-wrap break-words text-data bg-terminal-bg border border-terminal-border rounded p-2 mt-1">
                    {JSON.stringify(item.details, null, 2)}
                  </pre>
                </details>
              )}
            </div>
          ))}
        </div>

        {marketError && !marketStatus && (
          <PanelError message={`Market session status unavailable: ${marketError}`} onRetry={() => void loadAll()} />
        )}

        {!marketStatus && !marketError && (
          <div className="terminal-card p-4">
            <SkeletonRows rows={3} />
          </div>
        )}

        {marketStatus && (
          <div className="terminal-card p-4 space-y-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="space-y-0.5">
                <div className="text-data font-mono uppercase tracking-wider text-terminal-muted">
                  NSE Market Session &amp; Stop-All Guard
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <StatusPill tone={marketStatus.is_open ? "profit" : "loss"}>{marketStatus.state}</StatusPill>
                  <span className="text-terminal-secondary">{marketStatus.reason}</span>
                </div>
                {marketError && (
                  <div className="text-loss">Last refresh failed: {marketError} (showing previous values)</div>
                )}
              </div>
              <Button
                variant={marketStatus.after_hours_override ? "primary" : "outline"}
                busy={marketBusy}
                disabled={!signedIn || liveEnabled}
                onClick={() => setConfirmOverride(!marketStatus.after_hours_override)}
              >
                {marketStatus.after_hours_override
                  ? "Disable After-Hours Override"
                  : "Enable After-Hours Testing Override"}
              </Button>
            </div>
            {liveEnabled && (
              <div role="alert" className="rounded-md border border-loss-border bg-loss-bg text-loss px-3 py-2 font-medium">
                After-hours override is locked while live execution is enabled.
              </div>
            )}
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3 font-mono text-data">
              <div className="rounded border border-terminal-border bg-terminal-bg/50 p-2.5 space-y-1">
                <div className="text-terminal-muted">PAUSED SERVICES WHEN CLOSED</div>
                <div className="text-terminal-secondary">
                  {marketStatus.paused_services.length > 0
                    ? marketStatus.paused_services.join(", ")
                    : "None (all streaming, monitors & scanner active)"}
                </div>
                <div className="text-terminal-muted">Next NSE Open (IST): {marketStatus.next_open_ist}</div>
                <div className="text-terminal-muted">Current IST: {marketStatus.current_ist}</div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-bg/50 p-2.5 space-y-1.5">
                <label htmlFor="system-holidays" className="block text-terminal-muted">
                  Custom NSE Holidays (YYYY-MM-DD, comma-separated)
                </label>
                <div className="flex gap-2">
                  <input
                    id="system-holidays"
                    type="text"
                    value={holidayInput}
                    disabled={!signedIn || marketBusy}
                    aria-invalid={holidayError ? true : undefined}
                    aria-describedby={holidayError ? "system-holidays-error" : undefined}
                    onChange={(e) => {
                      holidayDirtyRef.current = true;
                      setHolidayInput(e.target.value);
                      setHolidayError(null);
                    }}
                    placeholder="2026-12-25, 2027-01-26"
                    className="terminal-input flex-1 min-h-[40px]"
                  />
                  <Button variant="outline" busy={marketBusy} disabled={!signedIn} onClick={() => void saveMarketControls()}>
                    Save Holidays
                  </Button>
                </div>
                {holidayError && (
                  <div id="system-holidays-error" role="alert" className="text-loss font-sans">
                    {holidayError}
                  </div>
                )}
              </div>
            </div>
            {marketNotice && (
              <NoticeBanner message={marketNotice.text} tone={marketNotice.tone === "error" ? "error" : "success"} />
            )}
          </div>
        )}

        <div className="terminal-card overflow-hidden">
          <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
            Recent Audit Events
          </div>
          {signedIn && logs === null && !logsError && (
            <div className="p-4">
              <SkeletonRows rows={4} />
            </div>
          )}
          {signedIn && logsError && (
            <div className="p-4">
              <PanelError message={`Audit logs unavailable: ${logsError}`} onRetry={() => void loadAll()} />
            </div>
          )}
          {signedIn === false && (
            <div className="p-4">
              <EmptyState
                title="Sign in to view the audit trail"
                description="Audit events are restricted to signed-in TRADER and ADMIN accounts."
                action={
                  <Link
                    href="/login?next=/system"
                    className="inline-flex items-center min-h-[40px] px-3.5 rounded-md bg-info-solid hover:bg-info-solid-hover text-white text-xs font-semibold"
                  >
                    Sign in
                  </Link>
                }
              />
            </div>
          )}
          {logs !== null && logs.length === 0 && !logsError && (
            <div className="p-4">
              <EmptyState title="No audit events yet" description="The backend returned an empty audit log for this account." />
            </div>
          )}
          {logs !== null && logs.length > 0 && (
            <div className="overflow-x-auto">
              <Table caption="Recent audit events, newest first. Timestamps shown in IST.">
                
                <TableHead>
                  <Tr>
                    <Th scope="col" className="">Timestamp (IST)</Th>
                    <Th scope="col" className="">Action</Th>
                    <Th scope="col" className="">Resource</Th>
                    <Th scope="col" className="">Correlation ID</Th>
                  </Tr>
                </TableHead>
                <tbody className="divide-y divide-terminal-border">
                  {logs.map((row) => (
                    <Tr key={row.id} className="hover:bg-terminal-surface/60 transition-colors">
                      <Td className="whitespace-nowrap text-terminal-secondary" title={row.occurred_at}>
                        {formatIstDateTime(row.occurred_at)}
                      </Td>
                      <Th scope="row" className="text-info font-semibold text-left">
                        {row.action}
                      </Th>
                      <Td className="text-terminal-text">{row.resource_type}</Td>
                      <Td className="text-terminal-muted break-all">{row.correlation_id || "—"}</Td>
                    </Tr>
                  ))}
                </tbody>
              </Table>
            </div>
          )}
        </div>
      </div>

      <ConfirmAction
        open={confirmOverride !== null}
        title={confirmOverride ? "Enable after-hours testing override?" : "Disable after-hours override?"}
        tone={confirmOverride ? "default" : "danger"}
        confirmLabel={confirmOverride ? "Enable override (PAPER only)" : "Disable override"}
        busy={marketBusy}
        requireCheckboxLabel={
          confirmOverride
            ? "I understand this only affects simulated PAPER testing and never enables live orders."
            : undefined
        }
        body={
          <div className="space-y-2">
            <p>
              {confirmOverride
                ? "Scanners, monitors and paper auto-trade will keep running outside NSE hours for simulated PAPER testing. Live execution stays governed by the mode switch compliance gate — this override cannot place real orders."
                : "Strict NSE market-closed stop-all enforcement resumes: streaming, monitors and scanner pause outside market hours."}
            </p>
            <p className="font-mono">
              Market state: {marketStatus?.state ?? "Unavailable"} · Live execution:{" "}
              {liveEnabled ? "ENABLED" : "OFF"}
            </p>
          </div>
        }
        onConfirm={() => {
          if (confirmOverride !== null) void saveMarketControls(confirmOverride);
        }}
        onCancel={() => setConfirmOverride(null)}
      />
    </AppShell>
  );
}
