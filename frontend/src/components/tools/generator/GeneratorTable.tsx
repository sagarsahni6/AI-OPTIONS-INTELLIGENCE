"use client";

import React from "react";
import { Bookmark, BookmarkCheck, Eye } from "lucide-react";
import { Table, TableHead, Td, Th, Tr } from "@/components/common/Table";
import { Button, StatusPill } from "@/components/common/ui";
import {
  vetoLabel,
  type CandidateQuickFilter,
  type CandidateSortKey,
  type GeneratorCandidate,
} from "@/components/tools/generatorData";
import { formatInr, formatNumber } from "@/lib/format";

function humanise(code: string | null): string {
  if (!code) return "—";
  return code.replaceAll("_", " ").toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
}

const FILTER_OPTIONS: Array<{ key: CandidateQuickFilter; label: string }> = [
  { key: "ALL", label: "All" },
  { key: "ACTIONABLE", label: "Actionable only" },
  { key: "PARETO", label: "Pareto frontier" },
  { key: "NEAR_MISS", label: "Near misses" },
];

export function GeneratorTable({
  candidates,
  totalEvaluated,
  filter,
  onFilterChange,
  sortKey,
  sortDir,
  onSort,
  selectedCandidateId,
  nearestCandidateId,
  compareIds,
  onToggleCompare,
  onOpenCompare,
  onInspect,
  savedIds,
  onToggleSave,
  busyKey,
}: {
  candidates: GeneratorCandidate[];
  totalEvaluated: number | null;
  filter: CandidateQuickFilter;
  onFilterChange: (next: CandidateQuickFilter) => void;
  sortKey: CandidateSortKey;
  sortDir: "asc" | "desc";
  onSort: (key: CandidateSortKey) => void;
  selectedCandidateId: string | null;
  nearestCandidateId: string | null;
  compareIds: string[];
  onToggleCompare: (id: string) => void;
  onOpenCompare: () => void;
  onInspect: (candidate: GeneratorCandidate) => void;
  savedIds: Record<string, boolean>;
  onToggleSave: (candidate: GeneratorCandidate, nextSaved: boolean) => void;
  busyKey: string | null;
}) {
  const sortArrow = (key: CandidateSortKey) =>
    sortKey === key ? (sortDir === "asc" ? " ▲" : " ▼") : "";

  return (
    <div className="terminal-card p-3.5 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Candidate filter">
          {FILTER_OPTIONS.map((opt) => (
            <button
              key={opt.key}
              type="button"
              aria-pressed={filter === opt.key}
              onClick={() => onFilterChange(opt.key)}
              className={`rounded border px-2.5 py-1 text-data font-medium transition-colors ${
                filter === opt.key
                  ? "border-info-border bg-info-bg text-info"
                  : "border-terminal-border bg-terminal-bg text-terminal-secondary hover:bg-terminal-surface"
              }`}
            >
              {opt.label}
            </button>
          ))}
          <span className="ml-2 text-data text-terminal-muted">
            Showing {candidates.length}
            {totalEvaluated !== null ? ` of ${totalEvaluated} evaluated` : ""}
          </span>
        </div>
        {compareIds.length > 0 && (
          <Button variant="primary" onClick={onOpenCompare}>
            Compare selected ({compareIds.length}/3)
          </Button>
        )}
      </div>

      {candidates.length === 0 ? (
        <p className="py-6 text-center text-xs text-terminal-muted">
          No candidates match this filter. Try switching to “All” or adjusting constraints above.
        </p>
      ) : (
        <Table
          caption="Ranked option strategy candidates. Click Inspect or any row to open full payoff, Greeks, scenarios, and adjustment plan."
          className="min-w-[920px]"
        >
          <TableHead>
            <Tr>
              <Th scope="col" className="w-8">
                <span className="sr-only">Compare</span>
              </Th>
              <Th scope="col">
                <button type="button" className="font-semibold hover:text-terminal-text" onClick={() => onSort("rank")}>
                  Rank{sortArrow("rank")}
                </button>
              </Th>
              <Th scope="col">Structure</Th>
              <Th scope="col">
                <button type="button" className="font-semibold hover:text-terminal-text" onClick={() => onSort("dte")}>
                  Expiry{sortArrow("dte")}
                </button>
              </Th>
              <Th scope="col">Type / Dir</Th>
              <Th scope="col">
                <button type="button" className="font-semibold hover:text-terminal-text" onClick={() => onSort("pop")}>
                  POP (Rank){sortArrow("pop")}
                </button>
              </Th>
              <Th scope="col">
                <button type="button" className="font-semibold hover:text-terminal-text" onClick={() => onSort("ev")}>
                  EV / Lot{sortArrow("ev")}
                </button>
              </Th>
              <Th scope="col">
                <button type="button" className="font-semibold hover:text-terminal-text" onClick={() => onSort("maxLoss")}>
                  Max Loss{sortArrow("maxLoss")}
                </button>
              </Th>
              <Th scope="col">Lots / Margin</Th>
              <Th scope="col">
                <button type="button" className="font-semibold hover:text-terminal-text" onClick={() => onSort("score")}>
                  Score{sortArrow("score")}
                </button>
              </Th>
              <Th scope="col">Status / Veto</Th>
              <Th scope="col">Actions</Th>
            </Tr>
          </TableHead>
          <tbody className="divide-y divide-terminal-border">
            {candidates.map((c) => {
              const isSelected = selectedCandidateId === c.candidateId;
              const isNearest = nearestCandidateId === c.candidateId;
              const isSaved = savedIds[c.candidateId] ?? c.saved;
              const checked = compareIds.includes(c.candidateId);
              const compareDisabled = !checked && compareIds.length >= 3;
              const isCredit = (c.payoff.netDebitCreditInr ?? 0) < 0;
              const primaryVeto = c.vetoReasons[0] ?? (c.sizing.capitalFeasible === false ? "CAPITAL_INFEASIBLE" : null);

              return (
                <Tr
                  key={c.candidateId}
                  className={`cursor-pointer transition-colors ${
                    isSelected
                      ? "bg-info-bg"
                      : !c.actionable
                        ? "opacity-80 hover:bg-terminal-surface"
                        : "hover:bg-terminal-surface"
                  }`}
                  onClick={() => onInspect(c)}
                >
                  <Td onClick={(e) => e.stopPropagation()}>
                    <input
                      type="checkbox"
                      aria-label={`Select ${c.label} for comparison`}
                      checked={checked}
                      disabled={compareDisabled}
                      onChange={() => onToggleCompare(c.candidateId)}
                      className="h-4 w-4 cursor-pointer"
                    />
                  </Td>
                  <Td className="font-mono font-semibold tabular-nums">
                    {c.rank !== null ? `#${c.rank}` : "—"}
                    {c.pareto && (
                      <span className="ml-1 inline-block h-1.5 w-1.5 rounded-full bg-info" title="Pareto frontier" />
                    )}
                  </Td>
                  <Th scope="row" className="font-medium text-terminal-text max-w-[230px]">
                    <div className="truncate" title={c.label}>{c.label}</div>
                    <div className="text-data font-mono text-terminal-muted">
                      {humanise(c.family)}
                      {isNearest ? " · Nearest" : ""}
                    </div>
                  </Th>
                  <Td className="font-mono tabular-nums whitespace-nowrap">
                    {c.expiryDate ?? "—"}
                    {c.dte !== null && (
                      <span className="block text-data text-terminal-muted">{c.dte}d</span>
                    )}
                  </Td>
                  <Td className="whitespace-nowrap">
                    <StatusPill tone={isCredit ? "profit" : "info"}>
                      {isCredit ? "Credit" : "Debit"}
                    </StatusPill>
                    <span className="block text-data text-terminal-muted mt-0.5">{humanise(c.direction)}</span>
                  </Td>
                  <Td className="font-mono tabular-nums whitespace-nowrap">
                    <div className="font-semibold text-terminal-text">
                      {c.pop.popRankPct !== null ? `${formatNumber(c.pop.popRankPct, 1)}%` : "—"}
                    </div>
                    <div className="text-data text-terminal-muted">
                      RN {c.pop.popRnPct !== null ? `${formatNumber(c.pop.popRnPct, 0)}%` : "—"} · Ph{" "}
                      {c.pop.popPhysicalPct !== null ? `${formatNumber(c.pop.popPhysicalPct, 0)}%` : "—"}
                    </div>
                  </Td>
                  <Td className="font-mono tabular-nums whitespace-nowrap">
                    <div
                      className={`font-semibold ${
                        (c.ev.evPerLotInr ?? 0) > 0
                          ? "text-profit"
                          : (c.ev.evPerLotInr ?? 0) < 0
                            ? "text-loss"
                            : "text-terminal-text"
                      }`}
                    >
                      {c.ev.evPerLotInr !== null ? formatInr(c.ev.evPerLotInr, 0, { signed: true }) : "—"}
                    </div>
                    <div className="text-data text-terminal-muted">
                      ratio {c.ev.evRatio !== null ? formatNumber(c.ev.evRatio, 3) : "—"}
                    </div>
                  </Td>
                  <Td className="font-mono tabular-nums whitespace-nowrap">
                    <div className="font-semibold text-loss">
                      {c.payoff.maxLossPerLotInr !== null ? formatInr(c.payoff.maxLossPerLotInr, 0) : "—"}
                    </div>
                    <div className="text-data text-terminal-muted">
                      {c.sizing.lossPctOfCapital !== null ? `${formatNumber(c.sizing.lossPctOfCapital, 2)}% cap` : ""}
                    </div>
                  </Td>
                  <Td className="font-mono tabular-nums whitespace-nowrap">
                    <div>{c.sizing.lots !== null ? `${formatNumber(c.sizing.lots, 0)} lot` : "—"}</div>
                    <div className="text-data text-terminal-muted">
                      {c.sizing.marginEstimatePerLotInr !== null
                        ? `${formatInr(c.sizing.marginEstimatePerLotInr, 0)}${c.sizing.marginIsEstimated ? "*" : ""}`
                        : "—"}
                    </div>
                  </Td>
                  <Td className="font-mono font-semibold tabular-nums">
                    {c.score !== null ? formatNumber(c.score, 1) : "—"}
                  </Td>
                  <Td className="max-w-[190px]">
                    {c.actionable ? (
                      <StatusPill tone="profit">Actionable</StatusPill>
                    ) : (
                      <div className="space-y-0.5">
                        <StatusPill tone="warn">Blocked</StatusPill>
                        {primaryVeto && (
                          <div className="truncate text-data text-warn" title={c.vetoReasons.map(vetoLabel).join("; ")}>
                            {vetoLabel(primaryVeto)}
                          </div>
                        )}
                      </div>
                    )}
                  </Td>
                  <Td onClick={(e) => e.stopPropagation()} className="whitespace-nowrap">
                    <div className="flex items-center gap-1">
                      <button
                        type="button"
                        aria-label={`Inspect ${c.label}`}
                        onClick={() => onInspect(c)}
                        className="rounded border border-terminal-border bg-terminal-bg p-1.5 text-terminal-secondary hover:bg-terminal-surface hover:text-terminal-text"
                      >
                        <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                      </button>
                      <button
                        type="button"
                        aria-label={isSaved ? `Unsave ${c.label}` : `Save ${c.label}`}
                        disabled={busyKey === `${c.candidateId}:save`}
                        onClick={() => onToggleSave(c, !isSaved)}
                        className={`rounded border p-1.5 transition-colors ${
                          isSaved
                            ? "border-info-border bg-info-bg text-info"
                            : "border-terminal-border bg-terminal-bg text-terminal-secondary hover:bg-terminal-surface hover:text-terminal-text"
                        }`}
                      >
                        {isSaved ? (
                          <BookmarkCheck className="h-3.5 w-3.5" aria-hidden="true" />
                        ) : (
                          <Bookmark className="h-3.5 w-3.5" aria-hidden="true" />
                        )}
                      </button>
                    </div>
                  </Td>
                </Tr>
              );
            })}
          </tbody>
        </Table>
      )}
    </div>
  );
}
