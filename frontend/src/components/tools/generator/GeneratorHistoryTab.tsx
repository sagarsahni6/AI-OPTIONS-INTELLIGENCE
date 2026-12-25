"use client";

import React from "react";
import { RefreshCw } from "lucide-react";
import { Table, TableHead, Td, Th, Tr } from "@/components/common/Table";
import { Button, PanelError, SectionHeader, SkeletonRows, StatusPill } from "@/components/common/ui";
import { vetoLabel, type GeneratorRunSummary } from "@/components/tools/generatorData";
import { formatInr, formatIstDateTime, formatNumber } from "@/lib/format";

function humanise(code: string | null): string {
  if (!code) return "—";
  return code.replaceAll("_", " ").toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
}

export function GeneratorHistoryTab({
  runs,
  loading,
  error,
  onRefresh,
  onLoadRun,
  onRerun,
}: {
  runs: GeneratorRunSummary[];
  loading: boolean;
  error: string | null;
  onRefresh: () => void;
  onLoadRun: (runId: string) => void;
  onRerun: (summary: GeneratorRunSummary) => void;
}) {
  return (
    <section aria-label="Generator run history" className="terminal-card p-4 space-y-3">
      <SectionHeader
        title="Run history"
        actions={
          <Button variant="outline" busy={loading} onClick={onRefresh}>
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Refresh
          </Button>
        }
      />
      {loading && runs.length === 0 ? (
        <SkeletonRows rows={4} />
      ) : error && runs.length === 0 ? (
        <PanelError message={error} onRetry={onRefresh} />
      ) : runs.length === 0 ? (
        <p className="py-6 text-center text-xs text-terminal-muted">
          No past generation runs found yet.
        </p>
      ) : (
        <Table caption="Recent POP Strategy Generator runs" className="min-w-[820px]">
          <TableHead>
            <Tr>
              <Th scope="col">Time (IST)</Th>
              <Th scope="col">Underlying</Th>
              <Th scope="col">Type / Expiry</Th>
              <Th scope="col">Targets</Th>
              <Th scope="col">Status</Th>
              <Th scope="col">Eval / Act</Th>
              <Th scope="col">Duration</Th>
              <Th scope="col">Actions</Th>
            </Tr>
          </TableHead>
          <tbody className="divide-y divide-terminal-border">
            {runs.map((r) => (
              <Tr key={r.runId}>
                <Td className="font-mono text-data tabular-nums whitespace-nowrap">
                  {r.generatedAt ? formatIstDateTime(r.generatedAt) : "—"}
                </Td>
                <Th scope="row" className="font-medium text-terminal-text">
                  {r.underlying}
                  {r.preset && <span className="block text-data text-terminal-muted">{humanise(r.preset)}</span>}
                </Th>
                <Td className="font-mono text-data whitespace-nowrap">
                  {humanise(r.runType)}
                  <span className="block text-terminal-muted">
                    {r.expiriesScanned.length > 1
                      ? `${r.expiriesScanned.length} expiries`
                      : r.expiryDate ?? "—"}
                    {r.horizon ? ` · ${humanise(r.horizon)}` : ""}
                  </span>
                </Td>
                <Td className="font-mono text-data tabular-nums whitespace-nowrap">
                  POP {r.popTargetPct !== null ? `${formatNumber(r.popTargetPct, 0)}%` : "—"}
                  <span className="block text-terminal-muted">
                    {r.capitalInr !== null ? formatInr(r.capitalInr, 0) : "profile"}
                  </span>
                </Td>
                <Td>
                  <StatusPill
                    tone={
                      r.status === "COMPLETED" && r.actionableCount > 0
                        ? "profit"
                        : r.status === "REFUSED_STALE" || r.status === "FAILED"
                          ? "loss"
                          : "warn"
                    }
                  >
                    {humanise(r.status)}
                  </StatusPill>
                  {r.bindingConstraint && (
                    <span className="block text-data text-warn mt-0.5 truncate max-w-[160px]" title={vetoLabel(r.bindingConstraint)}>
                      {vetoLabel(r.bindingConstraint)}
                    </span>
                  )}
                </Td>
                <Td className="font-mono tabular-nums whitespace-nowrap">
                  {formatNumber(r.evaluatedCount, 0)} / {formatNumber(r.actionableCount, 0)}
                </Td>
                <Td className="font-mono tabular-nums whitespace-nowrap">
                  {r.durationMs !== null ? `${formatNumber(r.durationMs / 1000, 1)}s` : "—"}
                </Td>
                <Td className="whitespace-nowrap">
                  <div className="flex gap-1.5">
                    {r.runType !== "BACKTEST" && (
                      <>
                        <Button variant="outline" onClick={() => onLoadRun(r.runId)}>Load</Button>
                        <Button variant="outline" onClick={() => onRerun(r)}>Re-run</Button>
                      </>
                    )}
                  </div>
                </Td>
              </Tr>
            ))}
          </tbody>
        </Table>
      )}
    </section>
  );
}
