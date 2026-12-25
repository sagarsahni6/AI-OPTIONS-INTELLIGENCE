"use client";

import React from "react";
import { BookmarkX, Eye, RefreshCw } from "lucide-react";
import { Table, TableHead, Td, Th, Tr } from "@/components/common/Table";
import { Button, PanelError, SectionHeader, SkeletonRows, StatusPill } from "@/components/common/ui";
import type { GeneratorCandidate } from "@/components/tools/generatorData";
import { formatInr, formatNumber } from "@/lib/format";

function humanise(code: string | null): string {
  if (!code) return "—";
  return code.replaceAll("_", " ").toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
}

export function GeneratorSavedTab({
  saved,
  loading,
  error,
  onRefresh,
  onInspect,
  onUnsave,
  onToggleCompare,
  compareIds,
  onOpenCompare,
  busyKey,
}: {
  saved: GeneratorCandidate[];
  loading: boolean;
  error: string | null;
  onRefresh: () => void;
  onInspect: (c: GeneratorCandidate) => void;
  onUnsave: (c: GeneratorCandidate) => void;
  onToggleCompare: (id: string) => void;
  compareIds: string[];
  onOpenCompare: () => void;
  busyKey: string | null;
}) {
  return (
    <section aria-label="Saved generator candidates" className="terminal-card p-4 space-y-3">
      <SectionHeader
        title={`Saved candidates (${saved.length})`}
        actions={
          <div className="flex gap-1.5">
            {compareIds.length > 0 && (
              <Button variant="primary" onClick={onOpenCompare}>
                Compare ({compareIds.length}/3)
              </Button>
            )}
            <Button variant="outline" busy={loading} onClick={onRefresh}>
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              Refresh
            </Button>
          </div>
        }
      />
      {loading && saved.length === 0 ? (
        <SkeletonRows rows={3} />
      ) : error && saved.length === 0 ? (
        <PanelError message={error} onRetry={onRefresh} />
      ) : saved.length === 0 ? (
        <p className="py-6 text-center text-xs text-terminal-muted">
          No saved candidates yet. Click the bookmark icon on any candidate to keep it here for review or comparison.
        </p>
      ) : (
        <Table caption="Saved generator candidates" className="min-w-[760px]">
          <TableHead>
            <Tr>
              <Th scope="col" className="w-8"><span className="sr-only">Compare</span></Th>
              <Th scope="col">Structure</Th>
              <Th scope="col">Expiry</Th>
              <Th scope="col">POP Rank</Th>
              <Th scope="col">EV / Lot</Th>
              <Th scope="col">Max Loss</Th>
              <Th scope="col">Status</Th>
              <Th scope="col">Actions</Th>
            </Tr>
          </TableHead>
          <tbody className="divide-y divide-terminal-border">
            {saved.map((c) => {
              const checked = compareIds.includes(c.candidateId);
              return (
                <Tr key={c.candidateId}>
                  <Td>
                    <input
                      type="checkbox"
                      aria-label={`Select saved candidate ${c.label} for comparison`}
                      checked={checked}
                      disabled={!checked && compareIds.length >= 3}
                      onChange={() => onToggleCompare(c.candidateId)}
                      className="h-4 w-4"
                    />
                  </Td>
                  <Th scope="row" className="font-medium text-terminal-text">
                    {c.label}
                    <span className="block text-data font-mono text-terminal-muted">
                      {humanise(c.family)} · {humanise(c.direction)}
                    </span>
                  </Th>
                  <Td className="font-mono tabular-nums">{c.expiryDate ?? "—"}</Td>
                  <Td className="font-mono tabular-nums">
                    {c.pop.popRankPct !== null ? `${formatNumber(c.pop.popRankPct, 1)}%` : "—"}
                  </Td>
                  <Td className="font-mono tabular-nums">
                    {c.ev.evPerLotInr !== null ? formatInr(c.ev.evPerLotInr, 0, { signed: true }) : "—"}
                  </Td>
                  <Td className="font-mono tabular-nums text-loss">
                    {c.payoff.maxLossPerLotInr !== null ? formatInr(c.payoff.maxLossPerLotInr, 0) : "—"}
                  </Td>
                  <Td>
                    <StatusPill tone={c.actionable ? "profit" : "warn"}>
                      {c.actionable ? "Actionable" : "Not actionable"}
                    </StatusPill>
                  </Td>
                  <Td className="whitespace-nowrap">
                    <div className="flex gap-1.5">
                      <Button variant="outline" onClick={() => onInspect(c)}>
                        <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                        Inspect
                      </Button>
                      <Button
                        variant="outline"
                        busy={busyKey === `${c.candidateId}:save`}
                        onClick={() => onUnsave(c)}
                      >
                        <BookmarkX className="h-3.5 w-3.5" aria-hidden="true" />
                        Unsave
                      </Button>
                    </div>
                  </Td>
                </Tr>
              );
            })}
          </tbody>
        </Table>
      )}
    </section>
  );
}
