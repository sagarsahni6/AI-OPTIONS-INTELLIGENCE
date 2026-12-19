"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { FlaskConical, LogIn, RefreshCw, ShieldCheck } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { EmptyState, NoticeBanner, PageHeader, type NoticeTone } from "@/components/common/TerminalUI";
import {
  Button,
  PanelError,
  SectionHeader,
  SkeletonRows,
  StaleChip,
  StatCard,
  StatusPill,
} from "@/components/common/ui";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import {
  CandidateStatusPill,
  DecisionPill,
  GateMeter,
  InrOrUnavailable,
  PctOrUnavailable,
  ProgressGateMeter,
  ReasonList,
  SignedInr,
  SignedR,
  candidateOutcome,
} from "@/components/shadow/ShadowUI";
import {
  SHADOW_DECISIONS,
  SHADOW_STATUSES,
  fetchShadowCandidates,
  fetchShadowStatuses,
  fetchShadowSummary,
  humaniseCode,
  runCalibration,
  type CalibrateResult,
  type CandidatesPage,
  type DecisionStats,
  type ShadowSummary,
  type StrategyShadowStatus,
} from "@/components/shadow/shadowData";
import { getStoredAccessToken } from "@/lib/api";
import { formatInr, formatIstTime, formatNumber } from "@/lib/format";
import { usePolling } from "@/lib/polling";

/* ------------------------------------------------------------- panel state */

interface Panel<T> {
  data: T | null;
  error: string | null;
  updatedAt: number | null;
  loading: boolean;
}

function initialPanel<T>(): Panel<T> {
  return { data: null, error: null, updatedAt: null, loading: true };
}

function usePanel<T>(fetcher: () => Promise<T>, enabled: boolean) {
  const [panel, setPanel] = useState<Panel<T>>(initialPanel);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;
  const seqRef = useRef(0);
  const refresh = useCallback(async () => {
    if (!enabled) {
      setPanel((p) => ({ ...p, loading: false }));
      return;
    }
    const seq = ++seqRef.current;
    try {
      const data = await fetcherRef.current();
      if (seqRef.current !== seq) return; // superseded by a newer refresh
      setPanel({ data, error: null, updatedAt: Date.now(), loading: false });
    } catch (e) {
      if (seqRef.current !== seq) return;
      setPanel((p) => ({
        ...p,
        error: e instanceof Error ? e.message : "Request failed",
        loading: false,
      }));
    }
  }, [enabled]);
  return { panel, refresh };
}

/* ------------------------------------------------------------------ helpers */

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

function unmetGateNames(summary: ShadowSummary): string[] {
  const g = summary.validation.gates;
  const names: string[] = [];
  if (g.days.met !== true) names.push(`shadow days (${g.days.current ?? "—"}/${g.days.required})`);
  if (g.trades.met !== true)
    names.push(`settled paper trades (${g.trades.current ?? "—"}/${g.trades.required})`);
  if (g.expectancyPositive !== true) names.push("positive expectancy after costs");
  if (g.drawdownOk !== true) names.push("max drawdown under 8%");
  return names;
}

function verdict(summary: ShadowSummary): { tone: NoticeTone; message: string } {
  const v = summary.validation;
  const paperTrades = v.settledTrades;
  const settledTotal = v.settledTotal;
  if ((settledTotal === null || settledTotal === 0) && (paperTrades === null || paperTrades === 0)) {
    return {
      tone: "warning",
      message:
        "No settled shadow candidates yet — expectancy cannot be judged. Shadow sessions will populate this page as candidates settle.",
    };
  }
  if (paperTrades === null || paperTrades === 0) {
    return {
      tone: "warning",
      message: `${formatNumber(settledTotal ?? 0, 0)} candidates have settled counterfactually, but none were executed paper trades yet. The scaling gates judge executed paper trades only, so expectancy is still unproven for scaling.`,
    };
  }
  if (v.netExpectancyR === null) {
    return {
      tone: "warning",
      message: `${formatNumber(paperTrades, 0)} paper trades have settled, but R-multiple expectancy is unavailable in the payload — treat expectancy as unproven.`,
    };
  }
  const inrPart =
    v.netExpectancyInr !== null
      ? ` (${formatInr(v.netExpectancyInr, 0, { signed: true })} per paper trade)`
      : "";
  if (v.netExpectancyR > 0) {
    return {
      tone: "success",
      message: `Yes — expectancy is positive after costs: ▲ +${formatNumber(v.netExpectancyR, 3)}R per executed paper trade${inrPart}, across ${formatNumber(paperTrades, 0)} settled paper trades.`,
    };
  }
  return {
    tone: "error",
    message: `Not yet — expectancy is ▼ ${formatNumber(v.netExpectancyR, 3)}R per executed paper trade after costs${inrPart}, across ${formatNumber(paperTrades, 0)} settled paper trades. Scaling gates stay closed.`,
  };
}

function calibrateMessage(
  result: CalibrateResult,
  settledOutcomes: number | null,
  minRequired: number
): { tone: NoticeTone; message: string } {
  if (result.trained === false) {
    const reason = result.reason ? humaniseCode(result.reason) : "activation gates not met";
    const progress =
      settledOutcomes !== null
        ? ` Settled outcomes: ${formatNumber(settledOutcomes, 0)} of ${formatNumber(minRequired, 0)} required.`
        : "";
    return {
      tone: "warning",
      message: `Calibrator not trained: ${reason}.${progress} Calibrated probabilities stay off until the gates pass.`,
    };
  }
  if (result.trained === true) {
    const parts: string[] = [
      `Calibrator trained${result.method ? ` (${result.method})` : ""}`,
      result.active ? "active" : "inactive — did not pass activation gates",
    ];
    if (result.brierSkill !== null)
      parts.push(`Brier skill ${result.brierSkill > 0 ? "+" : ""}${formatNumber(result.brierSkill, 3)}`);
    if (result.nTrain !== null) parts.push(`trained on ${formatNumber(result.nTrain, 0)} outcomes`);
    if (result.nHoldout !== null)
      parts.push(`held out ${formatNumber(result.nHoldout, 0)} for validation`);
    return { tone: result.active ? "success" : "warning", message: `${parts.join(" · ")}.` };
  }
  if (result.message) return { tone: "info", message: result.message };
  return {
    tone: "info",
    message: "Calibration request completed — the calibration state above has been refreshed.",
  };
}

/* --------------------------------------------------------------------- page */

const PAGE_SIZE = 25;
const UNDERLYINGS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"] as const;

export default function ShadowEvidencePage() {
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const authed = authenticated === true;

  const summaryPanel = usePanel<ShadowSummary>(fetchShadowSummary, authed);
  const ladderPanel = usePanel<StrategyShadowStatus[]>(fetchShadowStatuses, authed);

  const [decisionFilter, setDecisionFilter] = useState("ALL");
  const [statusFilter, setStatusFilter] = useState("ALL");
  const [strategyFilter, setStrategyFilter] = useState("ALL");
  const [underlyingFilter, setUnderlyingFilter] = useState("ALL");
  const [offset, setOffset] = useState(0);

  const candidatesPanel = usePanel<CandidatesPage>(
    () =>
      fetchShadowCandidates({
        decision: decisionFilter,
        status: statusFilter,
        strategyCode: strategyFilter,
        underlying: underlyingFilter,
        limit: PAGE_SIZE,
        offset,
      }),
    authed
  );

  const [calibrating, setCalibrating] = useState(false);
  const [calibrateNotice, setCalibrateNotice] = useState<{ tone: NoticeTone; message: string } | null>(
    null
  );

  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
  }, []);

  const refreshSummary = useCallback(async () => {
    await Promise.allSettled([summaryPanel.refresh(), ladderPanel.refresh()]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authed]);

  usePolling(refreshSummary, 15000, { enabled: authenticated !== null, runImmediately: true });
  usePolling(candidatesPanel.refresh, 15000, { enabled: authed, runImmediately: false });

  // Refetch the drill-down immediately when filters or page change.
  const candidatesRefresh = candidatesPanel.refresh;
  useEffect(() => {
    if (authed) void candidatesRefresh();
  }, [authed, candidatesRefresh, decisionFilter, statusFilter, strategyFilter, underlyingFilter, offset]);

  const summary = summaryPanel.panel.data;
  const ladder = useMemo(() => ladderPanel.panel.data ?? [], [ladderPanel.panel.data]);
  const candidates = candidatesPanel.panel.data;

  // Group expectancy covers every settled candidate (counterfactual); the
  // scaling-gate expectancy above is stricter (executed paper trades only).
  const groupOverall = useMemo(() => {
    const weighted = (pick: (r: ShadowSummary["expectancy"][number]) => number | null) => {
      let total = 0;
      let weight = 0;
      for (const row of summary?.expectancy ?? []) {
        const v = pick(row);
        if (v !== null && row.nSettled !== null && row.nSettled > 0) {
          total += v * row.nSettled;
          weight += row.nSettled;
        }
      }
      return weight > 0 ? total / weight : null;
    };
    return {
      n: (summary?.expectancy ?? []).reduce((acc, r) => acc + (r.nSettled ?? 0), 0),
      expectancyR: weighted((r) => r.expectancyR),
      expectancyInr: weighted((r) => r.expectancyInr),
    };
  }, [summary]);

  const strategyOptions = useMemo(() => {
    const codes = new Set<string>();
    for (const row of summary?.expectancy ?? []) codes.add(row.strategyCode);
    for (const item of ladder) codes.add(item.strategyCode);
    for (const item of candidates?.items ?? []) codes.add(item.strategyCode);
    return [...codes].filter((c) => c && c !== "—").sort();
  }, [summary, ladder, candidates]);

  const byDecisionStats: DecisionStats[] = useMemo(() => {
    if (!summary) return [];
    if (summary.veto.byDecision.length > 0) return summary.veto.byDecision;
    return Object.entries(summary.byDecision).map(([decision, count]) => ({
      decision,
      nSettled: count,
      expectancyR: null,
      expectancyInr: null,
      winRate: null,
      profitFactorR: null,
    }));
  }, [summary]);

  const filtersActive =
    decisionFilter !== "ALL" ||
    statusFilter !== "ALL" ||
    strategyFilter !== "ALL" ||
    underlyingFilter !== "ALL";

  function clearFilters() {
    setDecisionFilter("ALL");
    setStatusFilter("ALL");
    setStrategyFilter("ALL");
    setUnderlyingFilter("ALL");
    setOffset(0);
  }

  async function handleCalibrate() {
    setCalibrating(true);
    setCalibrateNotice(null);
    try {
      const result = await runCalibration();
      setCalibrateNotice(
        calibrateMessage(
          result,
          summary?.calibration.settledOutcomes ?? null,
          summary?.calibration.minRequired ?? 200
        )
      );
      await summaryPanel.refresh();
    } catch (e) {
      setCalibrateNotice({
        tone: "error",
        message: `Calibration failed: ${e instanceof Error ? e.message : "request failed"}. The previous calibration state is unchanged.`,
      });
    } finally {
      setCalibrating(false);
    }
  }

  const pageStart = candidates && candidates.items.length > 0 ? candidates.offset + 1 : 0;
  const pageEnd = candidates ? candidates.offset + candidates.items.length : 0;
  const hasPrev = offset > 0;
  const hasNext = candidates !== null && candidates.offset + candidates.items.length < candidates.total;

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Shadow Evidence"
          subtitle="Counterfactual ledger: is expectancy positive after costs, and are the scaling gates met?"
          badge={<StatusPill tone="paper">SHADOW — counterfactual, no capital at risk</StatusPill>}
          actions={
            <span className="flex flex-wrap items-center gap-2">
              <StaleChip updatedAt={summaryPanel.panel.updatedAt} />
              <Button
                variant="outline"
                busy={summaryPanel.panel.loading}
                onClick={() => {
                  void refreshSummary();
                  void candidatesPanel.refresh();
                }}
              >
                <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
                Refresh
              </Button>
            </span>
          }
        />

        {authenticated === false && (
          <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-terminal-secondary max-w-xl">
              Sign in to view shadow evidence. No ledger data is shown while signed out.
            </p>
            <Link
              href="/login?next=/shadow-evidence"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel px-4 py-2 text-xs font-semibold text-terminal-text hover:bg-terminal-surface transition-colors"
            >
              <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
              Sign in to view shadow evidence
            </Link>
          </div>
        )}

        {authed && (
          <>
            {/* (a) Validation gates hero */}
            <section aria-label="Validation gates" className="space-y-2">
              <SectionHeader title="Validation gates — scaling decision" />
              {summaryPanel.panel.loading && !summary ? (
                <SkeletonRows rows={4} />
              ) : summaryPanel.panel.error && !summary ? (
                <PanelError
                  message={`Shadow summary unavailable: ${summaryPanel.panel.error}`}
                  onRetry={() => void summaryPanel.refresh()}
                />
              ) : summary ? (
                <div className={summaryPanel.panel.error ? "opacity-60 space-y-3" : "space-y-3"}>
                  {summaryPanel.panel.error && (
                    <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
                      <span>
                        Refresh failed ({summaryPanel.panel.error}) — showing last data from{" "}
                        {formatIstTime(summaryPanel.panel.updatedAt)}. Do not scale on stale
                        evidence.
                      </span>
                      <Button variant="outline" onClick={() => void summaryPanel.refresh()}>
                        Retry
                      </Button>
                    </div>
                  )}
                  <NoticeBanner {...verdict(summary)} />
                  <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                    <ProgressGateMeter label="Shadow days" gate={summary.validation.gates.days} unit="days" />
                    <ProgressGateMeter
                      label="Settled paper trades"
                      gate={summary.validation.gates.trades}
                      unit="trades"
                    />
                    <GateMeter
                      label="Net expectancy (after costs)"
                      valueText={
                        summary.validation.netExpectancyR === null
                          ? "Unavailable"
                          : `${summary.validation.netExpectancyR > 0 ? "▲ +" : summary.validation.netExpectancyR < 0 ? "▼ " : ""}${formatNumber(summary.validation.netExpectancyR, 3)}R`
                      }
                      detail={
                        summary.validation.netExpectancyInr !== null
                          ? `Requirement: > 0R over executed paper trades · ${formatInr(summary.validation.netExpectancyInr, 0, { signed: true })} per paper trade`
                          : "Requirement: > 0R over executed paper trades, after costs and slippage"
                      }
                      pct={
                        summary.validation.netExpectancyR === null
                          ? null
                          : summary.validation.netExpectancyR > 0
                            ? 100
                            : 0
                      }
                      met={summary.validation.gates.expectancyPositive}
                    />
                    <GateMeter
                      label="Max drawdown"
                      valueText={
                        summary.validation.maxDrawdownPct === null
                          ? "Unavailable"
                          : `${formatNumber(Math.abs(summary.validation.maxDrawdownPct), 2)}%`
                      }
                      detail={
                        summary.validation.maxDrawdownPct === null && summary.validation.drawdownNote
                          ? `Requirement: < 8% · ${summary.validation.drawdownNote} — gate fails closed`
                          : summary.validation.maxDrawdownR !== null
                            ? `Requirement: < 8% · ${formatNumber(Math.abs(summary.validation.maxDrawdownR), 2)}R peak-to-trough`
                            : "Requirement: max drawdown under 8%"
                      }
                      pct={
                        summary.validation.maxDrawdownPct === null
                          ? null
                          : (Math.abs(summary.validation.maxDrawdownPct) / 8) * 100
                      }
                      met={summary.validation.gates.drawdownOk}
                    />
                  </div>
                  {summary.validation.allGatesMet ? (
                    <NoticeBanner
                      tone="success"
                      message="All validation gates met (≥42 shadow days, ≥50 settled trades, positive expectancy, drawdown under 8%). Any move to live capital still needs your explicit decision — this page does not enable live trading."
                    />
                  ) : (
                    <NoticeBanner
                      tone="warning"
                      message={`Scaling gates not all met yet — still open: ${unmetGateNames(summary).join("; ")}. Live scaling stays closed until every gate passes.`}
                    />
                  )}
                  {summary.validation.derived && (
                    <p className="text-data text-terminal-muted">
                      The backend validation block was not in this payload, so gates above are
                      derived from settled ledger data. Shadow days and drawdown show Unavailable
                      until the backend reports them — they are not assumed to pass.
                    </p>
                  )}
                  <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
                    <StatCard
                      label="Total candidates recorded"
                      value={
                        summary.totalCandidates !== null ? (
                          formatNumber(summary.totalCandidates, 0)
                        ) : (
                          <span className="text-warn">Unavailable</span>
                        )
                      }
                      sub="Every generated candidate, taken or not"
                    />
                    <StatCard
                      label="Settled (counterfactual)"
                      value={
                        summary.validation.settledTotal !== null ? (
                          formatNumber(summary.validation.settledTotal, 0)
                        ) : (
                          <span className="text-warn">Unavailable</span>
                        )
                      }
                      sub={
                        summary.validation.settledTrades !== null
                          ? `${formatNumber(summary.validation.settledTrades, 0)} executed paper trades count toward the gates`
                          : "Counterfactual outcomes known"
                      }
                    />
                    <StatCard
                      label="Still open"
                      value={
                        summary.byStatus.OPEN !== undefined ? (
                          formatNumber(summary.byStatus.OPEN, 0)
                        ) : (
                          <span className="text-warn">Unavailable</span>
                        )
                      }
                      sub="Awaiting settlement"
                    />
                    <StatCard
                      label="Vetoed (settled)"
                      value={
                        summary.veto.vetoedN !== null ? (
                          formatNumber(summary.veto.vetoedN, 0)
                        ) : (
                          <span className="text-warn">Unavailable</span>
                        )
                      }
                      sub="Veto quality judged on these"
                    />
                  </div>
                </div>
              ) : null}
            </section>

            {/* (a2) Scalp / 0DTE unlock progress (small-account gate) */}
            {summary && summary.scalpGate.length > 0 ? (
              <section aria-label="Scalp and 0DTE unlock progress" className="space-y-2">
                <SectionHeader title="Scalp / 0DTE unlock — small-account gate" />
                <div className="terminal-card p-3.5 space-y-3">
                  <p className="text-data text-terminal-muted">
                    On the Small-account tier under ₹1,00,000, scalp and 0DTE candidates are
                    blocked until a strategy proves itself in shadow:{" "}
                    {formatNumber(summary.scalpGate[0]?.requiredSamples ?? 30, 0)} settled
                    shadow samples with positive expectancy after costs. Blocked candidates
                    still settle in this ledger, so the evidence builds every session — the
                    gate lifts automatically once a strategy is proven.
                  </p>
                  <div className="grid gap-3 md:grid-cols-2">
                    {summary.scalpGate.map((row) => (
                      <div key={row.strategyCode} className="space-y-1.5">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-data font-medium text-terminal-text">
                            {humaniseCode(row.strategyCode)}
                          </span>
                          <StatusPill
                            tone={row.proven === true ? "profit" : row.proven === false ? "warn" : "neutral"}
                          >
                            {row.proven === true
                              ? "Proven — gate lifted"
                              : row.proven === false
                                ? "Locked"
                                : "Unavailable"}
                          </StatusPill>
                        </div>
                        <ProgressGateMeter
                          label="Settled shadow samples"
                          gate={{
                            current: row.settledSamples,
                            required: row.requiredSamples,
                            met: row.proven === true,
                          }}
                          unit="samples"
                          compact
                        />
                        <p className="text-data text-terminal-muted">
                          Expectancy:{" "}
                          {row.netExpectancyPerLotInr !== null ? (
                            <span
                              className={
                                row.netExpectancyPerLotInr > 0 ? "text-profit" : "text-loss"
                              }
                            >
                              {formatInr(row.netExpectancyPerLotInr, 0, { signed: true })} per lot
                            </span>
                          ) : (
                            <span className="text-warn">Unavailable — no settled samples yet</span>
                          )}
                        </p>
                      </div>
                    ))}
                  </div>
                </div>
              </section>
            ) : null}

            {/* (b) Expectancy by strategy × regime */}
            <section aria-label="Expectancy by strategy and regime" className="space-y-2">
              <SectionHeader title="Expectancy by strategy × regime (settled, after costs)" />
              {summaryPanel.panel.loading && !summary ? (
                <SkeletonRows rows={3} />
              ) : !summary ? (
                <PanelError
                  message={`Expectancy unavailable: ${summaryPanel.panel.error ?? "summary not loaded"}`}
                  onRetry={() => void summaryPanel.refresh()}
                />
              ) : summary.expectancy.length === 0 ? (
                <EmptyState
                  icon={FlaskConical}
                  title="No settled candidates yet — shadow sessions populate this"
                  description="Once shadow candidates settle, expectancy per strategy and market regime appears here with sample sizes. Until then, no strategy has proven expectancy."
                />
              ) : (
                <div className="terminal-card overflow-x-auto">
                  <p className="px-3 pt-2 text-data text-terminal-muted sm:hidden">
                    Scroll horizontally to see all columns →
                  </p>
                  <Table
                    caption="Settled counterfactual expectancy grouped by strategy and market regime: sample size, expectancy in R and rupees, win rate and profit factor."
                    className="min-w-[760px]"
                  >
                    <TableHead>
                      <Tr>
                        <Th scope="col" className="">Strategy</Th>
                        <Th scope="col" className="">Regime</Th>
                        <Th scope="col" className="">Settled (n)</Th>
                        <Th scope="col" className="">Expectancy</Th>
                        <Th scope="col" className="">Expectancy ₹/trade</Th>
                        <Th scope="col" className="">Win rate</Th>
                        <Th scope="col" className="">Profit factor (R)</Th>
                      </Tr>
                    </TableHead>
                    <tbody className="divide-y divide-terminal-border">
                      {summary.expectancy.map((row) => (
                        <Tr
                          key={`${row.strategyCode}-${row.marketRegime}`}
                          className="hover:bg-terminal-surface/60 transition-colors"
                        >
                          <Th scope="row" className="font-semibold text-terminal-text">
                            {row.strategyCode}
                          </Th>
                          <Td className="text-terminal-secondary">{row.marketRegime}</Td>
                          <Td className="text-terminal-secondary">
                            {row.nSettled !== null ? formatNumber(row.nSettled, 0) : "Unavailable"}
                            {row.nSettled !== null && row.nSettled < 10 && (
                              <span className="block text-data text-warn">
                                Small sample — not conclusive
                              </span>
                            )}
                          </Td>
                          <Td className="">
                            <SignedR value={row.expectancyR} decimals={3} />
                          </Td>
                          <Td className="">
                            <SignedInr value={row.expectancyInr} />
                          </Td>
                          <Td className="text-terminal-secondary">
                            <PctOrUnavailable value={row.winRate} />
                          </Td>
                          <Td className="text-terminal-secondary">
                            {row.profitFactorR !== null ? (
                              formatNumber(row.profitFactorR, 2)
                            ) : (
                              <span className="text-warn font-semibold">Unavailable</span>
                            )}
                          </Td>
                        </Tr>
                      ))}
                    </tbody>
                    <tfoot>
                      <Tr className="border-t border-terminal-border-strong bg-terminal-surface/60">
                        <Th scope="row" className="font-semibold text-terminal-text" colSpan={2}>
                          Overall (all settled, counterfactual)
                        </Th>
                        <Td className="font-semibold text-terminal-text">
                          {groupOverall.n > 0 ? formatNumber(groupOverall.n, 0) : "Unavailable"}
                        </Td>
                        <Td className="">
                          <SignedR value={groupOverall.expectancyR} decimals={3} />
                        </Td>
                        <Td className="">
                          <SignedInr value={groupOverall.expectancyInr} />
                        </Td>
                        <Td className="text-terminal-muted" colSpan={2}>
                          n-weighted across groups
                        </Td>
                      </Tr>
                    </tfoot>
                  </Table>
                  <p className="px-3 py-2 text-data text-terminal-muted">
                    This table covers every settled candidate, including vetoed and
                    never-executed ones (counterfactual). The scaling-gate expectancy at the top
                    is stricter: executed paper trades only.
                  </p>
                </div>
              )}
            </section>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
              {/* (c) Veto quality */}
              <section aria-label="Veto quality" className="terminal-card p-3.5 space-y-3">
                <SectionHeader title="Veto quality — did the vetoes save money?" />
                {summaryPanel.panel.loading && !summary ? (
                  <SkeletonRows rows={3} />
                ) : !summary ? (
                  <PanelError
                    message={`Veto quality unavailable: ${summaryPanel.panel.error ?? "summary not loaded"}`}
                    onRetry={() => void summaryPanel.refresh()}
                  />
                ) : summary.veto.vetoedN === null && byDecisionStats.length === 0 ? (
                  <p className="text-xs text-terminal-muted">
                    No vetoed candidates have settled yet. Once they do, veto precision (how often a
                    vetoed candidate would have lost) and veto value appear here.
                  </p>
                ) : (
                  <div className="space-y-3">
                    <div className="grid grid-cols-2 gap-2">
                      <StatCard
                        label="Veto precision"
                        value={<PctOrUnavailable value={summary.veto.vetoPrecision} />}
                        tone={
                          summary.veto.vetoPrecision === null
                            ? "warn"
                            : summary.veto.vetoPrecision >= 0.5
                              ? "profit"
                              : "loss"
                        }
                        sub="Share of vetoed candidates that would have lost"
                      />
                      <StatCard
                        label="Veto value"
                        value={<SignedR value={summary.veto.vetoValueR} decimals={3} showWord={false} />}
                        tone={
                          summary.veto.vetoValueR === null
                            ? "warn"
                            : summary.veto.vetoValueR > 0
                              ? "profit"
                              : "loss"
                        }
                        sub="Positive = vetoes saved money on average"
                      />
                      <StatCard
                        label="Vetoed expectancy"
                        value={<SignedR value={summary.veto.vetoedExpectancyR} decimals={3} />}
                        sub="What vetoed candidates would have earned"
                      />
                      <StatCard
                        label="Vetoed settled (n)"
                        value={
                          summary.veto.vetoedN !== null ? (
                            formatNumber(summary.veto.vetoedN, 0)
                          ) : (
                            <span className="text-warn">Unavailable</span>
                          )
                        }
                        sub={
                          summary.veto.vetoedN !== null && summary.veto.vetoedN < 10
                            ? "Small sample — not conclusive yet"
                            : "Counterfactual outcomes judged"
                        }
                      />
                    </div>
                    {byDecisionStats.length > 0 && (
                      <div className="overflow-x-auto">
                        <Table
                          caption="Settled counterfactual expectancy by ledger decision: taken, vetoed, wait and capital-infeasible."
                          className="min-w-[520px]"
                        >
                          <TableHead>
                            <Tr>
                              <Th scope="col" className="">Decision</Th>
                              <Th scope="col" className="">Settled (n)</Th>
                              <Th scope="col" className="">Expectancy</Th>
                              <Th scope="col" className="">Win rate</Th>
                            </Tr>
                          </TableHead>
                          <tbody className="divide-y divide-terminal-border">
                            {byDecisionStats.map((row) => (
                              <Tr key={row.decision} className="hover:bg-terminal-surface/60 transition-colors">
                                <Th scope="row" className="">
                                  <DecisionPill decision={row.decision} />
                                </Th>
                                <Td className="text-terminal-secondary">
                                  {row.nSettled !== null ? formatNumber(row.nSettled, 0) : "Unavailable"}
                                </Td>
                                <Td className="">
                                  <SignedR value={row.expectancyR} decimals={3} />
                                </Td>
                                <Td className="text-terminal-secondary">
                                  <PctOrUnavailable value={row.winRate} />
                                </Td>
                              </Tr>
                            ))}
                          </tbody>
                        </Table>
                      </div>
                    )}
                  </div>
                )}
              </section>

              {/* (d) Calibration */}
              <section aria-label="Probability calibration" className="terminal-card p-3.5 space-y-3">
                <SectionHeader
                  title="Probability calibration"
                  actions={
                    summary ? (
                      summary.calibration.active === null ? (
                        <StatusPill tone="warn">State unavailable</StatusPill>
                      ) : summary.calibration.active ? (
                        <StatusPill tone="profit">Calibrator active</StatusPill>
                      ) : (
                        <StatusPill tone="warn">Calibrator inactive</StatusPill>
                      )
                    ) : undefined
                  }
                />
                {summaryPanel.panel.loading && !summary ? (
                  <SkeletonRows rows={3} />
                ) : !summary ? (
                  <PanelError
                    message={`Calibration state unavailable: ${summaryPanel.panel.error ?? "summary not loaded"}`}
                    onRetry={() => void summaryPanel.refresh()}
                  />
                ) : (
                  <div className="space-y-3">
                    <ProgressGateMeter
                      label="Settled outcomes for calibration"
                      gate={{
                        current: summary.calibration.settledOutcomes,
                        required: summary.calibration.minRequired,
                        met:
                          summary.calibration.settledOutcomes === null
                            ? null
                            : summary.calibration.settledOutcomes >= summary.calibration.minRequired,
                      }}
                      unit="outcomes"
                    />
                    <div className="grid grid-cols-3 gap-2">
                      <StatCard
                        label="Brier skill"
                        value={
                          summary.calibration.brierSkill !== null ? (
                            `${summary.calibration.brierSkill > 0 ? "▲ +" : summary.calibration.brierSkill < 0 ? "▼ " : ""}${formatNumber(summary.calibration.brierSkill, 3)}`
                          ) : (
                            <span className="text-warn">Unavailable</span>
                          )
                        }
                        tone={
                          summary.calibration.brierSkill === null
                            ? "warn"
                            : summary.calibration.brierSkill > 0
                              ? "profit"
                              : "loss"
                        }
                        sub="Above 0 beats the base rate"
                      />
                      <StatCard
                        label="Method"
                        value={summary.calibration.method ?? <span className="text-warn">Unavailable</span>}
                        sub="Calibration model in use"
                      />
                      <StatCard
                        label="Trained at"
                        value={
                          summary.calibration.trainedAt ? (
                            <span className="text-xs">{formatEntryIst(summary.calibration.trainedAt)}</span>
                          ) : (
                            <span className="text-warn">Not trained yet</span>
                          )
                        }
                        sub="Last successful training"
                      />
                    </div>
                    <div className="space-y-2">
                      <Button
                        variant="primary"
                        busy={calibrating}
                        busyLabel="Training calibrator…"
                        onClick={() => void handleCalibrate()}
                      >
                        <ShieldCheck className="w-3.5 h-3.5" aria-hidden="true" />
                        Train calibrator now
                      </Button>
                      <p className="text-data text-terminal-muted max-w-xl">
                        Trains the probability calibrator on settled shadow outcomes. It activates
                        only with at least {formatNumber(summary.calibration.minRequired, 0)} settled
                        outcomes and positive held-out Brier skill; otherwise probabilities stay
                        uncalibrated. This is an analytics action — it places no trades and changes
                        no live settings.
                      </p>
                      {calibrateNotice && <NoticeBanner {...calibrateNotice} />}
                    </div>
                  </div>
                )}
              </section>
            </div>

            {/* Per-strategy shadow ladder */}
            <section aria-label="Per-strategy shadow ladder" className="space-y-2">
              <SectionHeader
                title="Per-strategy shadow ladder"
                actions={<StaleChip updatedAt={ladderPanel.panel.updatedAt} />}
              />
              {ladderPanel.panel.loading && ladder.length === 0 ? (
                <SkeletonRows rows={3} />
              ) : ladderPanel.panel.error && ladder.length === 0 ? (
                <PanelError
                  message={`Strategy ladder unavailable: ${ladderPanel.panel.error}`}
                  onRetry={() => void ladderPanel.refresh()}
                />
              ) : ladder.length === 0 ? (
                <EmptyState
                  title="No strategy ladder data yet"
                  description="Per-strategy shadow promotion status appears here once strategies are registered for shadow evaluation."
                />
              ) : (
                <div className={`terminal-card overflow-x-auto ${ladderPanel.panel.error ? "opacity-60" : ""}`}>
                  <p className="px-3 pt-2 text-data text-terminal-muted sm:hidden">
                    Scroll horizontally to see all columns →
                  </p>
                  <Table
                    caption="Per-strategy shadow promotion ladder: lifecycle mode, shadow days and trades against requirements, net expectancy, live eligibility and blockers."
                    className="min-w-[860px]"
                  >
                    <TableHead>
                      <Tr>
                        <Th scope="col" className="">Strategy</Th>
                        <Th scope="col" className="">Mode</Th>
                        <Th scope="col" className="">Shadow days</Th>
                        <Th scope="col" className="">Shadow trades</Th>
                        <Th scope="col" className="">Net expectancy</Th>
                        <Th scope="col" className="">Live eligible</Th>
                        <Th scope="col" className="">Blockers</Th>
                      </Tr>
                    </TableHead>
                    <tbody className="divide-y divide-terminal-border">
                      {ladder.map((item) => (
                        <Tr key={item.strategyCode} className="hover:bg-terminal-surface/60 transition-colors">
                          <Th scope="row" className="font-semibold text-terminal-text">
                            {item.strategyCode}
                          </Th>
                          <Td className="">
                            {item.lifecycleMode ? (
                              <StatusPill tone={item.lifecycleMode === "LIVE_ELIGIBLE" ? "live" : "paper"}>
                                {item.lifecycleMode.replaceAll("_", " ")}
                              </StatusPill>
                            ) : (
                              <span className="text-warn font-semibold">Unavailable</span>
                            )}
                          </Td>
                          <Td className="text-terminal-secondary">
                            {item.shadowDays !== null
                              ? `${formatNumber(item.shadowDays, 0)}${item.requiredShadowDays !== null ? ` / ${formatNumber(item.requiredShadowDays, 0)}` : ""}`
                              : "Unavailable"}
                          </Td>
                          <Td className="text-terminal-secondary">
                            {item.shadowTrades !== null
                              ? `${formatNumber(item.shadowTrades, 0)}${item.requiredShadowTrades !== null ? ` / ${formatNumber(item.requiredShadowTrades, 0)}` : ""}`
                              : "Unavailable"}
                          </Td>
                          <Td className="">
                            <SignedInr value={item.shadowNetExpectancyInr} />
                          </Td>
                          <Td className="">
                            {item.eligible === null ? (
                              <StatusPill tone="warn">Unavailable</StatusPill>
                            ) : item.eligible ? (
                              <StatusPill tone="profit">✓ Eligible</StatusPill>
                            ) : (
                              <StatusPill tone="warn">Not yet</StatusPill>
                            )}
                          </Td>
                          <Td className="text-terminal-secondary font-sans">
                            <ReasonList reasons={item.blockers} emptyText="None" />
                          </Td>
                        </Tr>
                      ))}
                    </tbody>
                  </Table>
                </div>
              )}
            </section>

            {/* (e) Candidates drill-down */}
            <section aria-label="Shadow candidates drill-down" className="space-y-2">
              <SectionHeader
                title="Candidates drill-down"
                actions={
                  <span className="flex flex-wrap items-center gap-2">
                    <StaleChip updatedAt={candidatesPanel.panel.updatedAt} />
                    <Button
                      variant="outline"
                      busy={candidatesPanel.panel.loading}
                      onClick={() => void candidatesPanel.refresh()}
                    >
                      <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
                      Refresh
                    </Button>
                  </span>
                }
              />
              <div className="flex flex-wrap items-end gap-2">
                <label className="flex flex-col gap-1 text-data font-medium text-terminal-muted">
                  Decision
                  <select
                    aria-label="Filter by decision"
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
                <label className="flex flex-col gap-1 text-data font-medium text-terminal-muted">
                  Status
                  <select
                    aria-label="Filter by status"
                    value={statusFilter}
                    onChange={(e) => {
                      setStatusFilter(e.target.value);
                      setOffset(0);
                    }}
                    className="terminal-input text-xs min-h-[40px]"
                  >
                    <option value="ALL">All statuses</option>
                    {SHADOW_STATUSES.map((s) => (
                      <option key={s} value={s}>
                        {s.replaceAll("_", " ")}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="flex flex-col gap-1 text-data font-medium text-terminal-muted">
                  Strategy
                  <select
                    aria-label="Filter by strategy"
                    value={strategyFilter}
                    onChange={(e) => {
                      setStrategyFilter(e.target.value);
                      setOffset(0);
                    }}
                    className="terminal-input text-xs min-h-[40px]"
                  >
                    <option value="ALL">All strategies</option>
                    {strategyOptions.map((code) => (
                      <option key={code} value={code}>
                        {code}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="flex flex-col gap-1 text-data font-medium text-terminal-muted">
                  Underlying
                  <select
                    aria-label="Filter by underlying"
                    value={underlyingFilter}
                    onChange={(e) => {
                      setUnderlyingFilter(e.target.value);
                      setOffset(0);
                    }}
                    className="terminal-input text-xs min-h-[40px]"
                  >
                    <option value="ALL">All underlyings</option>
                    {UNDERLYINGS.map((u) => (
                      <option key={u} value={u}>
                        {u}
                      </option>
                    ))}
                  </select>
                </label>
                {filtersActive && (
                  <Button variant="ghost" onClick={clearFilters}>
                    Clear filters
                  </Button>
                )}
              </div>

              {candidatesPanel.panel.loading && !candidates ? (
                <SkeletonRows rows={6} />
              ) : candidatesPanel.panel.error && !candidates ? (
                <PanelError
                  message={`Shadow candidates unavailable: ${candidatesPanel.panel.error}`}
                  onRetry={() => void candidatesPanel.refresh()}
                />
              ) : candidates && candidates.items.length === 0 ? (
                <EmptyState
                  icon={FlaskConical}
                  title={filtersActive ? "No candidates match these filters" : "No shadow candidates recorded yet"}
                  description={
                    filtersActive
                      ? "Try widening the decision, status, strategy or underlying filters."
                      : "Candidates generated in Strategy Lab are recorded here automatically and settle counterfactually."
                  }
                  action={
                    filtersActive ? (
                      <Button variant="outline" onClick={clearFilters}>
                        Clear filters
                      </Button>
                    ) : (
                      <Link
                        href="/strategy-lab"
                        className="inline-flex min-h-[40px] items-center rounded-md border border-terminal-border-strong bg-terminal-panel px-3.5 py-2 text-xs font-semibold text-terminal-text hover:bg-terminal-surface transition-colors"
                      >
                        Open Strategy Lab
                      </Link>
                    )
                  }
                />
              ) : candidates ? (
                <>
                  {candidatesPanel.panel.error && (
                    <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
                      <span>
                        Refresh failed ({candidatesPanel.panel.error}) — showing last candidates
                        from {formatIstTime(candidatesPanel.panel.updatedAt)}.
                      </span>
                      <Button variant="outline" onClick={() => void candidatesPanel.refresh()}>
                        Retry
                      </Button>
                    </div>
                  )}
                  <div
                    className={`terminal-card overflow-x-auto ${candidatesPanel.panel.error ? "opacity-60" : ""}`}
                  >
                    <p className="px-3 pt-2 text-data text-terminal-muted sm:hidden">
                      Scroll horizontally to see all columns →
                    </p>
                    <Table
                      caption="Shadow ledger candidates with decision, status, counterfactual R-multiple and P&L, entry expected value, and veto or entry-rule reasons. Veto saves are labelled in words, not colour alone."
                      className="min-w-[1180px]"
                    >
                      <TableHead>
                        <Tr>
                          <Th scope="col" className="">Entry (IST)</Th>
                          <Th scope="col" className="">Underlying</Th>
                          <Th scope="col" className="">Strategy</Th>
                          <Th scope="col" className="">Regime</Th>
                          <Th scope="col" className="">Decision</Th>
                          <Th scope="col" className="">Status</Th>
                          <Th scope="col" className="">Outcome</Th>
                          <Th scope="col" className="">Counterfactual P&amp;L</Th>
                          <Th scope="col" className="">EV at entry</Th>
                          <Th scope="col" className="">POP</Th>
                          <Th scope="col" className="">Max loss / lot</Th>
                          <Th scope="col" className="">Veto / entry-rule reasons</Th>
                        </Tr>
                      </TableHead>
                      <tbody className="divide-y divide-terminal-border">
                        {candidates.items.map((c) => {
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
                                {c.executed && (
                                  <span className="block mt-1 text-data text-terminal-muted">
                                    Executed in paper/live
                                  </span>
                                )}
                              </Td>
                              <Td className="">
                                <CandidateStatusPill status={c.status} />
                              </Td>
                              <Td className="">
                                {c.status === "SETTLED" ? (
                                  <span className="space-y-1 block">
                                    <SignedR value={c.rMultiple} decimals={2} />
                                    {outcome && (
                                      <span className="block">
                                        <StatusPill tone={outcome.tone}>{outcome.label}</StatusPill>
                                      </span>
                                    )}
                                    {c.exitReason && (
                                      <span className="block text-data text-terminal-muted">
                                        Exit: {humaniseCode(c.exitReason)}
                                      </span>
                                    )}
                                  </span>
                                ) : (
                                  <span className="text-terminal-muted">Not settled yet</span>
                                )}
                              </Td>
                              <Td className="">
                                {c.status === "SETTLED" ? (
                                  <>
                                    <SignedInr value={c.netPnlInr} />
                                    {(c.chargesInr !== null || c.slippageInr !== null) && (
                                      <span className="block text-data text-terminal-muted">
                                        net of{" "}
                                        {[
                                          c.chargesInr !== null
                                            ? `charges ${formatInr(c.chargesInr)}`
                                            : null,
                                          c.slippageInr !== null
                                            ? `slippage ${formatInr(c.slippageInr)}`
                                            : null,
                                        ]
                                          .filter(Boolean)
                                          .join(" · ")}
                                      </span>
                                    )}
                                  </>
                                ) : (
                                  <span className="text-terminal-muted">—</span>
                                )}
                              </Td>
                              <Td className="">
                                <InrOrUnavailable value={c.expectedValueInr} />
                              </Td>
                              <Td className="text-terminal-secondary">
                                {c.probOfProfitPct !== null ? (
                                  `${formatNumber(c.probOfProfitPct, 1)}%`
                                ) : (
                                  <span className="text-warn font-semibold">Unavailable</span>
                                )}
                              </Td>
                              <Td className="">
                                <InrOrUnavailable value={c.maxLossPerLotInr} />
                                {c.suggestedLots !== null && c.suggestedLots > 0 && (
                                  <span className="block text-data text-terminal-muted">
                                    {formatNumber(c.suggestedLots, 0)} lot(s) suggested
                                  </span>
                                )}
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
                      {formatNumber(candidates.total, 0)} candidates
                    </span>
                    <span className="flex items-center gap-2">
                      <Button
                        variant="outline"
                        disabled={!hasPrev || candidatesPanel.panel.loading}
                        onClick={() => setOffset((o) => Math.max(0, o - PAGE_SIZE))}
                      >
                        Previous
                      </Button>
                      <Button
                        variant="outline"
                        disabled={!hasNext || candidatesPanel.panel.loading}
                        onClick={() => setOffset((o) => o + PAGE_SIZE)}
                      >
                        Next
                      </Button>
                    </span>
                  </div>
                  <p className="text-data text-terminal-muted">
                    Counterfactual P&amp;L is what the candidate would have made or lost at its
                    suggested size after modelled costs and slippage. Shadow candidates never
                    placed orders and never put capital at risk.
                  </p>
                </>
              ) : null}
            </section>
          </>
        )}
      </div>
    </AppShell>
  );
}
