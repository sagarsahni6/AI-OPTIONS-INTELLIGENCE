"use client";

/**
 * Journal "Shadow (counterfactual)" tab (Phase C: C8).
 *
 * Lists settled shadow candidates with R-multiples. Veto saves (vetoed
 * candidates whose counterfactual R < 0) are highlighted with a pill and
 * words — never colour alone. These outcomes are counterfactual: no
 * orders were placed and no capital was at risk.
 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import { FlaskConical, RefreshCw } from "lucide-react";
import { EmptyState } from "@/components/common/TerminalUI";
import {
  Button,
  PanelError,
  SectionHeader,
  SkeletonRows,
  StaleChip,
  StatCard,
  StatusPill,
} from "@/components/common/ui";
import { formatInr, formatIstTime, formatNumber } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import {
  CandidateStatusPill,
  DecisionPill,
  InrOrUnavailable,
  ReasonList,
  SignedInr,
  SignedR,
  candidateOutcome,
} from "./ShadowUI";
import {
  SHADOW_DECISIONS,
  fetchShadowCandidates,
  humaniseCode,
  type CandidatesPage,
} from "./shadowData";

const PAGE_SIZE = 25;

function formatEntryIst(iso: string | null): string {
  if (!iso) return "—";
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return iso;
  const date = new Intl.DateTimeFormat("en-IN", {
    timeZone: "Asia/Kolkata",
    day: "2-digit",
    month: "short",
    year: "numeric",
  }).format(new Date(ms));
  return `${date} · ${formatIstTime(ms)}`;
}

export function ShadowJournalSection() {
  const [decisionFilter, setDecisionFilter] = useState("ALL");
  const [offset, setOffset] = useState(0);
  const [data, setData] = useState<CandidatesPage | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);

  const filtersRef = useRef({ decisionFilter, offset });
  filtersRef.current = { decisionFilter, offset };

  const load = useCallback(async () => {
    const { decisionFilter: decision, offset: pageOffset } = filtersRef.current;
    setLoading(true);
    try {
      const page = await fetchShadowCandidates({
        decision,
        status: "SETTLED",
        limit: PAGE_SIZE,
        offset: pageOffset,
      });
      setData(page);
      setError(null);
      setUpdatedAt(Date.now());
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load settled shadow candidates");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load, decisionFilter, offset]);

  usePolling(load, 15000, { runImmediately: false });

  const items = useMemo(() => data?.items ?? [], [data]);
  const stats = useMemo(() => {
    let vetoSaves = 0;
    let vetoMisses = 0;
    let rSum = 0;
    let rCount = 0;
    for (const item of items) {
      const outcome = candidateOutcome(item);
      if (outcome?.isVetoSave) vetoSaves += 1;
      if (item.decision === "VETOED" && item.rMultiple !== null && item.rMultiple > 0)
        vetoMisses += 1;
      if (item.rMultiple !== null) {
        rSum += item.rMultiple;
        rCount += 1;
      }
    }
    return {
      vetoSaves,
      vetoMisses,
      meanR: rCount > 0 ? rSum / rCount : null,
    };
  }, [items]);

  const pageStart = items.length > 0 ? (data?.offset ?? 0) + 1 : 0;
  const pageEnd = (data?.offset ?? 0) + items.length;
  const hasPrev = offset > 0;
  const hasNext = data !== null && data.offset + items.length < data.total;

  return (
    <section aria-label="Shadow counterfactual outcomes" className="space-y-3">
      <SectionHeader
        title="Shadow (counterfactual) outcomes"
        actions={
          <span className="flex flex-wrap items-center gap-2">
            <StaleChip updatedAt={updatedAt} />
            <Link
              href="/shadow-evidence"
              className="inline-flex min-h-[40px] items-center rounded-md border border-terminal-border-strong bg-terminal-panel px-3.5 py-2 text-xs font-semibold text-terminal-text hover:bg-terminal-surface transition-colors"
            >
              Open Shadow Evidence
            </Link>
            <Button variant="outline" busy={loading} onClick={() => void load()}>
              <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
              Refresh
            </Button>
          </span>
        }
      />
      <p className="text-xs text-terminal-secondary max-w-3xl">
        Settled shadow candidates: what each candidate <em>would have</em> made or lost at its
        suggested size after modelled costs and slippage. A <strong>veto save</strong> is a vetoed
        candidate that would have lost (R &lt; 0) — the veto protected capital. These are
        counterfactual records only; no orders were placed and no capital was at risk, so they are
        kept separate from the real trade journal above.
      </p>

      <div className="flex flex-wrap items-end gap-2">
        <label className="flex flex-col gap-1 text-data font-medium text-terminal-muted">
          Decision
          <select
            aria-label="Filter shadow outcomes by decision"
            value={decisionFilter}
            onChange={(e) => {
              setDecisionFilter(e.target.value);
              setOffset(0);
            }}
            className="terminal-input text-xs min-h-[40px]"
          >
            <option value="ALL">All decisions</option>
            {SHADOW_DECISIONS.map((d) => (
              <option key={d} value={d}>
                {d.replaceAll("_", " ")}
              </option>
            ))}
          </select>
        </label>
        {decisionFilter !== "ALL" && (
          <Button
            variant="ghost"
            onClick={() => {
              setDecisionFilter("ALL");
              setOffset(0);
            }}
          >
            Clear filter
          </Button>
        )}
      </div>

      {loading && !data ? (
        <SkeletonRows rows={6} />
      ) : error && !data ? (
        <PanelError
          message={`Shadow outcomes unavailable: ${error}`}
          onRetry={() => void load()}
        />
      ) : data && items.length === 0 ? (
        <EmptyState
          icon={FlaskConical}
          title={
            decisionFilter !== "ALL"
              ? `No settled ${decisionFilter.replaceAll("_", " ")} candidates yet`
              : "No settled shadow candidates yet — shadow sessions populate this"
          }
          description="Once shadow candidates settle, their counterfactual R-multiples and veto saves appear here."
          action={
            decisionFilter !== "ALL" ? (
              <Button
                variant="outline"
                onClick={() => {
                  setDecisionFilter("ALL");
                  setOffset(0);
                }}
              >
                Show all decisions
              </Button>
            ) : (
              <Link
                href="/shadow-evidence"
                className="inline-flex min-h-[40px] items-center rounded-md border border-terminal-border-strong bg-terminal-panel px-3.5 py-2 text-xs font-semibold text-terminal-text hover:bg-terminal-surface transition-colors"
              >
                Open Shadow Evidence
              </Link>
            )
          }
        />
      ) : data ? (
        <>
          {error && (
            <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
              <span>
                Refresh failed ({error}) — showing last outcomes from {formatIstTime(updatedAt)}.
              </span>
              <Button variant="outline" onClick={() => void load()}>
                Retry
              </Button>
            </div>
          )}
          <div className={`space-y-3 ${error ? "opacity-60" : ""}`}>
            <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
              <StatCard
                label="Settled shown"
                value={`${formatNumber(pageStart, 0)}–${formatNumber(pageEnd, 0)} of ${formatNumber(data.total, 0)}`}
                sub={decisionFilter === "ALL" ? "All decisions" : decisionFilter.replaceAll("_", " ")}
              />
              <StatCard
                label="Veto saves (this page)"
                value={formatNumber(stats.vetoSaves, 0)}
                tone={stats.vetoSaves > 0 ? "profit" : "neutral"}
                sub="Vetoed candidates that would have lost"
              />
              <StatCard
                label="Veto misses (this page)"
                value={formatNumber(stats.vetoMisses, 0)}
                tone={stats.vetoMisses > 0 ? "warn" : "neutral"}
                sub="Vetoed candidates that would have profited"
              />
              <StatCard
                label="Mean R (this page)"
                value={<SignedR value={stats.meanR} decimals={3} />}
                sub="Counterfactual, after modelled costs"
              />
            </div>

            <div className="terminal-card overflow-x-auto">
              <p className="px-3 pt-2 text-data text-terminal-muted sm:hidden">
                Scroll horizontally to see all columns →
              </p>
              <Table caption="Settled shadow candidates with counterfactual R-multiples and P&amp;L. Veto saves are labelled in words and highlighted; colour is never the only signal." className="min-w-[1080px]">
                <TableHead>
                  <Tr>
                    <Th scope="col" className="">Entry (IST)</Th>
                    <Th scope="col" className="">Underlying</Th>
                    <Th scope="col" className="">Strategy</Th>
                    <Th scope="col" className="">Regime</Th>
                    <Th scope="col" className="">Decision</Th>
                    <Th scope="col" className="">Outcome</Th>
                    <Th scope="col" className="">R-multiple</Th>
                    <Th scope="col" className="">Counterfactual P&amp;L</Th>
                    <Th scope="col" className="">EV at entry</Th>
                    <Th scope="col" className="">Veto / entry-rule reasons</Th>
                  </Tr>
                </TableHead>
                <tbody className="divide-y divide-terminal-border">
                  {items.map((c) => {
                    const outcome = candidateOutcome(c);
                    const reasons = [...c.vetoReasons, ...c.entryRuleFailures];
                    return (
                      <Tr
                        key={c.id || `${c.candidateRef}-${c.entryTs}`}
                        className={`hover:bg-terminal-surface/60 transition-colors ${
                          outcome?.isVetoSave ? "bg-profit-bg/60 border-l-4 border-l-profit" : ""
                        }`}
                      >
                        <Td className="text-terminal-secondary whitespace-nowrap">
                          {formatEntryIst(c.entryTs)}
                        </Td>
                        <Th scope="row" className="font-semibold text-terminal-text">
                          {c.underlying}
                          {c.direction !== "—" && (
                            <span className="block text-data font-normal text-terminal-muted">
                              {c.direction}
                              {c.spotPrice !== null ? ` · spot ${formatInr(c.spotPrice, 2)}` : ""}
                            </span>
                          )}
                        </Th>
                        <Td className="text-terminal-secondary">{c.strategyCode}</Td>
                        <Td className="text-terminal-secondary">{c.marketRegime}</Td>
                        <Td className="">
                          <DecisionPill decision={c.decision} />
                          <span className="block mt-1">
                            <CandidateStatusPill status={c.status} />
                          </span>
                        </Td>
                        <Td className="">
                          {outcome ? (
                            <StatusPill tone={outcome.tone}>{outcome.label}</StatusPill>
                          ) : (
                            <span className="text-warn font-semibold">Outcome unavailable</span>
                          )}
                          {c.exitReason && (
                            <span className="block mt-1 text-data text-terminal-muted">
                              Exit: {humaniseCode(c.exitReason)}
                            </span>
                          )}
                        </Td>
                        <Td className="">
                          <SignedR value={c.rMultiple} decimals={2} />
                        </Td>
                        <Td className="">
                          <SignedInr value={c.netPnlInr} />
                          {(c.chargesInr !== null || c.slippageInr !== null) && (
                            <span className="block text-data text-terminal-muted">
                              net of{" "}
                              {[
                                c.chargesInr !== null ? `charges ${formatInr(c.chargesInr)}` : null,
                                c.slippageInr !== null
                                  ? `slippage ${formatInr(c.slippageInr)}`
                                  : null,
                              ]
                                .filter(Boolean)
                                .join(" · ")}
                            </span>
                          )}
                        </Td>
                        <Td className="">
                          <InrOrUnavailable value={c.expectedValueInr} />
                        </Td>
                        <Td className="text-terminal-secondary font-sans min-w-[220px]">
                          <ReasonList reasons={reasons} emptyText="None recorded" />
                        </Td>
                      </Tr>
                    );
                  })}
                </tbody>
              </Table>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-xs text-terminal-muted tabular-nums">
                Showing {formatNumber(pageStart, 0)}–{formatNumber(pageEnd, 0)} of{" "}
                {formatNumber(data.total, 0)} settled candidates
              </span>
              <span className="flex items-center gap-2">
                <Button
                  variant="outline"
                  disabled={!hasPrev || loading}
                  onClick={() => setOffset((o) => Math.max(0, o - PAGE_SIZE))}
                >
                  Previous
                </Button>
                <Button
                  variant="outline"
                  disabled={!hasNext || loading}
                  onClick={() => setOffset((o) => o + PAGE_SIZE)}
                >
                  Next
                </Button>
              </span>
            </div>
          </div>
        </>
      ) : null}
    </section>
  );
}
