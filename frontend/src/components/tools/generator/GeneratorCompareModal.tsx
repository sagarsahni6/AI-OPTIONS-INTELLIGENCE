"use client";

import React from "react";
import { X } from "lucide-react";
import { Table, TableHead, Td, Th, Tr } from "@/components/common/Table";
import { Button, StatusPill } from "@/components/common/ui";
import { vetoLabel, type GeneratorCandidate } from "@/components/tools/generatorData";
import { formatInr, formatNumber } from "@/lib/format";

function humanise(code: string | null): string {
  if (!code) return "—";
  return code.replaceAll("_", " ").toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
}

export function GeneratorCompareModal({
  candidates,
  onClose,
  onInspect,
  onRemove,
}: {
  candidates: GeneratorCandidate[];
  onClose: () => void;
  onInspect: (c: GeneratorCandidate) => void;
  onRemove: (id: string) => void;
}) {
  if (candidates.length === 0) return null;

  const rows: Array<{ label: string; render: (c: GeneratorCandidate) => React.ReactNode }> = [
    {
      label: "Status",
      render: (c) =>
        c.actionable ? (
          <StatusPill tone="profit">Actionable</StatusPill>
        ) : (
          <StatusPill tone="warn">Blocked</StatusPill>
        ),
    },
    { label: "Expiry / DTE", render: (c) => `${c.expiryDate ?? "—"}${c.dte !== null ? ` (${c.dte}d)` : ""}` },
    { label: "Family / Dir", render: (c) => `${humanise(c.family)} · ${humanise(c.direction)}` },
    { label: "Score", render: (c) => (c.score !== null ? `${formatNumber(c.score, 1)} / 100` : "—") },
    {
      label: "POP Rank / RN / Phys",
      render: (c) =>
        `${c.pop.popRankPct !== null ? `${formatNumber(c.pop.popRankPct, 1)}%` : "—"} / ${
          c.pop.popRnPct !== null ? `${formatNumber(c.pop.popRnPct, 0)}%` : "—"
        } / ${c.pop.popPhysicalPct !== null ? `${formatNumber(c.pop.popPhysicalPct, 0)}%` : "—"}`,
    },
    {
      label: "Horizon",
      render: (c) =>
        c.pop.horizonUsed
          ? `${humanise(c.pop.horizonUsed)}${c.pop.holdingMinutesUsed !== null ? ` (${c.pop.holdingMinutesUsed}m)` : ""}`
          : "—",
    },
    {
      label: "EV / lot (ratio)",
      render: (c) => (
        <span className={(c.ev.evPerLotInr ?? 0) >= 0 ? "text-profit font-semibold" : "text-loss font-semibold"}>
          {c.ev.evPerLotInr !== null ? formatInr(c.ev.evPerLotInr, 0, { signed: true }) : "—"}
          {c.ev.evRatio !== null ? ` (${formatNumber(c.ev.evRatio, 3)})` : ""}
        </span>
      ),
    },
    {
      label: "Charges + Slip / lot",
      render: (c) =>
        c.ev.chargesPerLotInr !== null || c.ev.slippagePerLotInr !== null
          ? formatInr((c.ev.chargesPerLotInr ?? 0) + (c.ev.slippagePerLotInr ?? 0), 0)
          : "—",
    },
    {
      label: "Max Loss / lot",
      render: (c) => (
        <span className="text-loss font-semibold">
          {c.payoff.maxLossPerLotInr !== null ? formatInr(c.payoff.maxLossPerLotInr, 0) : "—"}
        </span>
      ),
    },
    {
      label: "Max Profit / lot",
      render: (c) => (
        <span className="text-profit font-semibold">
          {c.payoff.maxProfitPerLotInr !== null ? formatInr(c.payoff.maxProfitPerLotInr, 0) : "—"}
        </span>
      ),
    },
    {
      label: "Breakevens",
      render: (c) =>
        c.payoff.breakevens.length > 0
          ? c.payoff.breakevens.map((b) => formatNumber(b, 0)).join(" · ")
          : "—",
    },
    {
      label: "Lots / Margin",
      render: (c) =>
        `${c.sizing.lots ?? "—"} lot · ${
          c.sizing.marginEstimatePerLotInr !== null ? formatInr(c.sizing.marginEstimatePerLotInr, 0) : "—"
        }${c.sizing.marginIsEstimated ? " (est)" : ""}`,
    },
    {
      label: "1-lot min capital",
      render: (c) =>
        c.sizing.minCapitalFor1LotInr !== null ? formatInr(c.sizing.minCapitalFor1LotInr, 0) : "—",
    },
    {
      label: "Greeks (Δ / Θ / ν)",
      render: (c) =>
        c.greeks
          ? `${c.greeks.now.delta !== null ? formatNumber(c.greeks.now.delta, 2) : "—"} / ${
              c.greeks.now.thetaPerDay !== null ? formatNumber(c.greeks.now.thetaPerDay, 0) : "—"
            } / ${c.greeks.now.vegaPer1Pct !== null ? formatNumber(c.greeks.now.vegaPer1Pct, 0) : "—"}`
          : "—",
    },
    {
      label: "Veto reasons",
      render: (c) =>
        c.vetoReasons.length > 0 ? (
          <span className="text-data text-warn">{c.vetoReasons.map(vetoLabel).join("; ")}</span>
        ) : (
          <span className="text-data text-profit">None</span>
        ),
    },
  ];

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      role="dialog"
      aria-modal="true"
      aria-label="Compare candidates side by side"
      onClick={onClose}
    >
      <div
        className="flex max-h-[90vh] w-full max-w-5xl flex-col overflow-hidden rounded-lg border border-terminal-border-strong bg-terminal-panel shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between border-b border-terminal-border px-4 py-3">
          <h2 className="text-sm font-bold text-terminal-text">
            Side-by-Side Comparison ({candidates.length} candidates)
          </h2>
          <button
            type="button"
            aria-label="Close comparison modal"
            onClick={onClose}
            className="rounded border border-terminal-border bg-terminal-bg p-1.5 text-terminal-secondary hover:bg-terminal-surface"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
        <div className="flex-1 overflow-auto p-4">
          <Table caption="Side-by-side comparison of selected candidates" className="min-w-[680px]">
            <TableHead>
              <Tr>
                <Th scope="col" className="w-40">Metric</Th>
                {candidates.map((c) => (
                  <Th key={c.candidateId} scope="col">
                    <div className="space-y-1">
                      <div className="text-xs font-semibold text-terminal-text">{c.label}</div>
                      <div className="flex gap-1.5">
                        <Button variant="outline" onClick={() => onInspect(c)}>Inspect</Button>
                        <Button variant="outline" onClick={() => onRemove(c.candidateId)}>Remove</Button>
                      </div>
                    </div>
                  </Th>
                ))}
              </Tr>
            </TableHead>
            <tbody className="divide-y divide-terminal-border">
              {rows.map((row) => (
                <Tr key={row.label}>
                  <Th scope="row" className="text-terminal-muted">{row.label}</Th>
                  {candidates.map((c) => (
                    <Td key={c.candidateId} className="tabular-nums font-mono text-xs align-top">
                      {row.render(c)}
                    </Td>
                  ))}
                </Tr>
              ))}
            </tbody>
          </Table>
        </div>
      </div>
    </div>
  );
}
