"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { BookOpen, LogIn } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { EmptyState, NoticeBanner, PageHeader, pnlTone } from "@/components/common/TerminalUI";
import { Button, PanelError, SectionHeader, SkeletonRows, StatusPill } from "@/components/common/ui";
import { ShadowJournalSection } from "@/components/shadow/ShadowJournalSection";
import { TradeReviewPanel, WeeklyCoachSection } from "@/components/journal/TradeReviewPanel";
import { apiRequest, getApiBase, getStoredAccessToken, refreshAccessToken } from "@/lib/api";
import { formatInr, formatIstTime, formatNumber } from "@/lib/format";
import type { FnoTaxExportResponse, JournalAnalyticsResponse } from "@/types/v2";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";

interface JournalRow {
  id: string;
  execution_mode: string;
  trading_symbol: string;
  strategy_code: string;
  market_regime: string;
  outcome_status: string;
  net_pnl_inr: string;
  charges_inr: string;
  exit_ts: string | null;
  notes: string | null;
}

interface PerformanceReview {
  run_id: string;
  metrics: {
    closed_trades: number;
    win_rate_pct: number;
    net_pnl_inr: string;
    expectancy_per_trade_inr: string;
    total_charges_inr: string;
    total_slippage_inr: string;
    strategy_attribution: Record<string, { trades: number; win_rate_pct: number; net_pnl_inr: string }>;
  };
  agent_output: {
    summary: string;
    observations?: string[];
    warnings?: string[];
  };
  generated_at?: string;
  model?: string;
  model_version?: string;
}

interface Panel<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
}

function signedPnlLabel(value: string | number | null | undefined): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return formatInr(value, 2, { fallback: "—" });
  const base = formatInr(n, 2, { signed: true });
  return n > 0 ? `${base} (profit)` : n < 0 ? `${base} (loss)` : `${base} (flat)`;
}

export default function JournalPage() {
  const [rowsPanel, setRowsPanel] = useState<Panel<JournalRow[]>>({ data: null, error: null, loading: true });
  const [modeFilter, setModeFilter] = useState<string>("ALL");
  const [analyticsPanel, setAnalyticsPanel] = useState<Panel<JournalAnalyticsResponse>>({ data: null, error: null, loading: true });
  const [taxPanel, setTaxPanel] = useState<Panel<FnoTaxExportResponse>>({ data: null, error: null, loading: true });
  const [fy, setFy] = useState("2026-27");
  const [review, setReview] = useState<PerformanceReview | null>(null);
  const [reviewAt, setReviewAt] = useState<number | null>(null);
  const [reviewing, setReviewing] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const [activeTab, setActiveTab] = useState<"journal" | "shadow">("journal");
  const [selectedReviewId, setSelectedReviewId] = useState<string | null>(null);

  const loadRows = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setAuthenticated(false);
      setRowsPanel({ data: null, error: null, loading: false });
      return;
    }
    setAuthenticated(true);
    setRowsPanel((p) => ({ ...p, loading: true }));
    try {
      const data = await apiRequest<JournalRow[]>("/journal");
      setRowsPanel({ data, error: null, loading: false });
    } catch (e) {
      setRowsPanel((p) => ({
        ...p,
        error: e instanceof Error ? e.message : "Failed to load journal",
        loading: false,
      }));
    }
  }, []);

  const loadReports = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setAnalyticsPanel({ data: null, error: null, loading: false });
      setTaxPanel({ data: null, error: null, loading: false });
      return;
    }
    const modeQs = modeFilter !== "ALL" ? `&execution_mode=${encodeURIComponent(modeFilter)}` : "";
    setAnalyticsPanel((p) => ({ ...p, loading: true }));
    setTaxPanel((p) => ({ ...p, loading: true }));
    try {
      const data = await apiRequest<JournalAnalyticsResponse>(`/reports/journal-analytics?days=90${modeQs}`);
      setAnalyticsPanel({ data, error: null, loading: false });
    } catch (e) {
      setAnalyticsPanel((p) => ({
        ...p,
        error: e instanceof Error ? e.message : "Failed to load journal analytics",
        loading: false,
      }));
    }
    try {
      const data = await apiRequest<FnoTaxExportResponse>(
        `/reports/tax-export?financial_year=${encodeURIComponent(fy)}&reconcile_broker=true${modeQs}`
      );
      setTaxPanel({ data, error: null, loading: false });
    } catch (e) {
      setTaxPanel((p) => ({
        ...p,
        error: e instanceof Error ? e.message : "Failed to load tax export",
        loading: false,
      }));
    }
  }, [modeFilter, fy]);

  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
    void loadRows();
  }, [loadRows]);

  useEffect(() => {
    void loadReports();
  }, [loadReports]);

  async function runAgent9Review() {
    setReviewing(true);
    setNotice(null);
    try {
      const res = await apiRequest<PerformanceReview>("/ai/performance-review", { method: "POST" });
      setReview(res);
      setReviewAt(Date.now());
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Performance review failed");
    } finally {
      setReviewing(false);
    }
  }

  async function downloadTaxCsv() {
    setNotice(null);
    if (!getStoredAccessToken()) {
      setNotice("Sign in to download the tax CSV.");
      return;
    }
    try {
      const modeQs = modeFilter !== "ALL" ? `&execution_mode=${encodeURIComponent(modeFilter)}` : "";
      const exportUrl = `${getApiBase()}/reports/tax-export?financial_year=${encodeURIComponent(fy)}&reconcile_broker=true&format=csv${modeQs}`;
      // Go through the same refresh path as the API layer: an expired
      // access token refreshes once instead of failing the export (L6).
      const fetchCsv = (bearer: string) =>
        fetch(exportUrl, {
          headers: { Authorization: `Bearer ${bearer}` },
          signal: AbortSignal.timeout(60_000),
        });
      let res = await fetchCsv(getStoredAccessToken() ?? "");
      if (res.status === 401) {
        const refreshed = await refreshAccessToken();
        if (refreshed) res = await fetchCsv(refreshed);
      }
      if (!res.ok) {
        throw new Error(
          res.status === 401
            ? "Session expired — sign in again to download the tax CSV."
            : `Export failed (${res.status})`
        );
      }
      const csvText = await res.text();
      const blob = new Blob([csvText], { type: "text/csv;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `fno_tax_sec43_5_fy_${fy}.csv`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Tax CSV download failed");
    }
  }

  const rows = rowsPanel.data ?? [];
  const filtered =
    modeFilter === "ALL" ? rows : rows.filter((r) => r.execution_mode === modeFilter);
  const analytics = analyticsPanel.data;
  const taxPack = taxPanel.data;

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Trade Journal"
          subtitle="Immutable record of closed paper/live executions, rejections, expiries, charges, and slippage"
          badge={
            modeFilter === "LIVE" ? (
              <StatusPill tone="live">LIVE — real money</StatusPill>
            ) : modeFilter === "PAPER" ? (
              <StatusPill tone="paper">PAPER</StatusPill>
            ) : (
              <StatusPill tone="neutral">ALL MODES</StatusPill>
            )
          }
          actions={
            <div className="flex flex-wrap items-center gap-2">
              <Button variant="primary" busy={reviewing} onClick={() => void runAgent9Review()}>
                {reviewing ? "Analyzing..." : "Run Agent 9 Attribution"}
              </Button>
              <select
                aria-label="Filter by execution mode"
                value={modeFilter}
                onChange={(e) => setModeFilter(e.target.value)}
                className="terminal-input text-xs font-mono min-h-[40px]"
              >
                <option value="ALL">ALL MODES</option>
                <option value="PAPER">PAPER</option>
                <option value="LIVE">LIVE</option>
              </select>
            </div>
          }
        />

        {authenticated === false && (
          <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-terminal-secondary max-w-xl">
              Sign in to review Trade Journal entries. No journal data is shown while signed out.
            </p>
            <Link
              href="/login?next=/journal"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md bg-info-solid hover:bg-info-solid-hover px-4 py-2 text-xs font-semibold text-white transition-colors"
            >
              <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
              Sign in to view journal
            </Link>
          </div>
        )}

        {notice && <NoticeBanner message={notice} tone="warning" />}

        <div role="group" aria-label="Journal views" className="flex flex-wrap items-center gap-2">
          <Button
            variant={activeTab === "journal" ? "primary" : "outline"}
            aria-pressed={activeTab === "journal"}
            onClick={() => setActiveTab("journal")}
          >
            Trade journal (real trades)
          </Button>
          <Button
            variant={activeTab === "shadow" ? "primary" : "outline"}
            aria-pressed={activeTab === "shadow"}
            onClick={() => setActiveTab("shadow")}
          >
            Shadow (counterfactual)
          </Button>
          <span className="text-data text-terminal-muted">
            Shadow outcomes are counterfactual — no orders placed, no capital at risk.
          </span>
        </div>

        {activeTab === "shadow" && authenticated ? (
          <ShadowJournalSection />
        ) : activeTab === "shadow" ? null : (
          <>
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 text-xs">
          <section aria-label="Expectancy analytics" className="terminal-card p-3.5 space-y-2.5">
            <SectionHeader title="Expectancy analytics (90d)" />
            {analyticsPanel.loading && !analytics ? (
              <SkeletonRows rows={3} />
            ) : analyticsPanel.error && !analytics ? (
              <PanelError
                message={`Journal analytics unavailable: ${analyticsPanel.error}`}
                onRetry={() => void loadReports()}
              />
            ) : analytics ? (
              <div className={analyticsPanel.error ? "opacity-60 space-y-2.5" : "space-y-2.5"}>
                {analyticsPanel.error && (
                  <p className="text-warn">
                    Refresh failed ({analyticsPanel.error}) — showing last analytics.
                  </p>
                )}
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-mono font-semibold text-terminal-text">
                    {analytics.total_trades} trades · {modeFilter} filter
                  </span>
                  <StatusPill tone={analytics.within_cost_target ? "profit" : "loss"}>
                    Cost ratio: {formatNumber(analytics.cost_ratio_pct, 2)}% (target &lt;
                    {formatNumber(analytics.cost_ratio_target_pct, 2)}%)
                  </StatusPill>
                </div>
                <div className="grid grid-cols-3 gap-2 font-mono text-data tabular-nums">
                  <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                    <div className="text-meta text-terminal-muted">EXPECTANCY / TRADE</div>
                    <div className={`font-semibold break-words ${pnlTone(analytics.expectancy_inr)}`}>
                      {signedPnlLabel(analytics.expectancy_inr)}
                    </div>
                  </div>
                  <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                    <div className="text-meta text-terminal-muted">WIN RATE</div>
                    <div className="font-semibold text-terminal-text">
                      {formatNumber(analytics.win_rate_pct, 1)}% (n={analytics.total_trades})
                    </div>
                  </div>
                  <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                    <div className="text-meta text-terminal-muted">TOTAL COSTS</div>
                    <div className="font-semibold text-terminal-text break-words">
                      {formatInr(analytics.total_costs_inr)}
                    </div>
                  </div>
                </div>
                {analytics.by_ist_hour.length > 0 && (
                  <div className="space-y-1 font-mono text-data">
                    <div className="text-terminal-muted">IST HOUR-OF-DAY EXPECTANCY</div>
                    <div className="grid grid-cols-2 sm:grid-cols-4 gap-1.5">
                      {analytics.by_ist_hour.map((h) => (
                        <div
                          key={h.ist_hour}
                          className="rounded border border-terminal-border bg-terminal-bg px-2 py-1"
                        >
                          <div className="text-terminal-muted">{h.window_label}</div>
                          <div className={`font-semibold break-words ${pnlTone(h.expectancy_inr)}`}>
                            {formatInr(h.expectancy_inr, 2, { signed: true })}/t (n={h.trades})
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            ) : (
              <p className="text-terminal-muted">Analytics unavailable.</p>
            )}
          </section>

          <section aria-label="Tax export" className="terminal-card p-3.5 space-y-2.5">
            <SectionHeader
              title="India Sec 43(5) F&O tax export"
              actions={
                <span className="flex flex-wrap items-center gap-1.5 font-mono">
                  <select
                    aria-label="Financial Year"
                    value={fy}
                    onChange={(e) => setFy(e.target.value)}
                    className="terminal-input text-data min-h-[40px]"
                  >
                    <option value="2026-27">FY 2026-27</option>
                    <option value="2025-26">FY 2025-26</option>
                  </select>
                  <Button variant="primary" onClick={() => void downloadTaxCsv()}>
                    Download CSV
                  </Button>
                </span>
              }
            />
            {taxPanel.loading && !taxPack ? (
              <SkeletonRows rows={3} />
            ) : taxPanel.error && !taxPack ? (
              <PanelError
                message={`Tax export unavailable: ${taxPanel.error}`}
                onRetry={() => void loadReports()}
              />
            ) : taxPack ? (
              <div className={taxPanel.error ? "opacity-60 space-y-2.5" : "space-y-2.5"}>
                {taxPanel.error && (
                  <p className="text-warn">Refresh failed ({taxPanel.error}) — showing last tax pack.</p>
                )}
                <p className="font-mono text-terminal-muted">FY {taxPack.financial_year}</p>
                <div className="grid grid-cols-3 gap-2 font-mono text-data tabular-nums">
                  <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                    <div className="text-meta text-terminal-muted">ICAI F&amp;O TURNOVER</div>
                    <div className="font-semibold text-terminal-text break-words">
                      {formatInr(taxPack.icai_fno_turnover_inr)}
                    </div>
                  </div>
                  <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                    <div className="text-meta text-terminal-muted">NET SEC 43(5) P&amp;L</div>
                    <div className={`font-semibold break-words ${pnlTone(taxPack.net_non_speculative_business_income_inr)}`}>
                      {signedPnlLabel(taxPack.net_non_speculative_business_income_inr)}
                    </div>
                  </div>
                  <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                    <div className="text-meta text-terminal-muted">CHARGES + SLIPPAGE</div>
                    <div className="font-semibold text-terminal-text break-words">
                      {formatInr(taxPack.total_charges_inr)} + {formatInr(taxPack.total_slippage_inr)}
                    </div>
                  </div>
                </div>
                {taxPack.broker_reconciliation && (
                  <div
                    className={`rounded border px-2.5 py-1.5 text-data font-mono ${
                      taxPack.broker_reconciliation.reconciled
                        ? "border-profit-border bg-profit-bg text-profit"
                        : "border-warn-border bg-warn-bg text-warn"
                    }`}
                  >
                    Broker Reconciliation ({taxPack.broker_reconciliation.status}): Live Fills{" "}
                    {taxPack.broker_reconciliation.broker_executions_count} · Journal Live{" "}
                    {taxPack.broker_reconciliation.journal_live_trades} · Charges Δ{" "}
                    {formatInr(taxPack.broker_reconciliation.charges_delta_inr, 2, { signed: true })}
                  </div>
                )}
              </div>
            ) : (
              <p className="text-terminal-muted">Tax pack unavailable.</p>
            )}
          </section>
        </div>

        {review && (
          <section aria-label="Agent 9 performance attribution" className="terminal-card p-4 space-y-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2 font-mono">
              <span className="font-semibold text-info">
                Agent 9 Performance Attribution ({review.metrics.closed_trades} closed trades)
              </span>
              <span className="text-terminal-secondary break-words">
                Win Rate {formatNumber(review.metrics.win_rate_pct, 1)}% · Expectancy{" "}
                {signedPnlLabel(review.metrics.expectancy_per_trade_inr)} · Charges{" "}
                {formatInr(review.metrics.total_charges_inr)} · Slippage{" "}
                {formatInr(review.metrics.total_slippage_inr)}
              </span>
            </div>
            {/* M24: run provenance */}
            <p className="text-data text-terminal-muted font-mono break-words">
              Run ID: {review.run_id} · Generated:{" "}
              {review.generated_at
                ? review.generated_at
                : reviewAt
                  ? formatIstTime(reviewAt)
                  : "time unavailable"}
              {review.model || review.model_version
                ? ` · Model: ${review.model ?? review.model_version}`
                : " · Model version: not provided by payload"}
              {" "}· Sample: {review.metrics.closed_trades} closed trades
            </p>
            <p className="text-terminal-secondary">{review.agent_output.summary}</p>

            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1.5">
                <h3 className="font-semibold text-terminal-text">Observations</h3>
                {review.agent_output.observations && review.agent_output.observations.length > 0 ? (
                  <ul className="list-disc pl-4 space-y-1 text-terminal-secondary">
                    {review.agent_output.observations.map((o, i) => (
                      <li key={i}>{o}</li>
                    ))}
                  </ul>
                ) : (
                  <p className="text-terminal-muted">No observations returned by Agent 9 for this run.</p>
                )}
              </div>
              <div className="rounded border border-warn-border bg-warn-bg p-3 space-y-1.5">
                <h3 className="font-semibold text-warn">Warnings</h3>
                {review.agent_output.warnings && review.agent_output.warnings.length > 0 ? (
                  <ul className="list-disc pl-4 space-y-1 text-warn">
                    {review.agent_output.warnings.map((w, i) => (
                      <li key={i}>{w}</li>
                    ))}
                  </ul>
                ) : (
                  <p className="text-warn">No warnings returned by Agent 9 for this run.</p>
                )}
              </div>
            </div>

            {Object.keys(review.metrics.strategy_attribution || {}).length > 0 && (
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 pt-2 border-t border-terminal-border font-mono">
                {Object.entries(review.metrics.strategy_attribution).map(([strat, st]) => (
                  <div
                    key={strat}
                    className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 flex flex-wrap items-center justify-between gap-2"
                  >
                    <div>
                      <div className="font-semibold text-terminal-text">{strat}</div>
                      <div className="text-data text-terminal-muted">
                        {st.trades} trades · Win {formatNumber(st.win_rate_pct, 1)}%
                      </div>
                    </div>
                    <div className={`font-semibold ${pnlTone(st.net_pnl_inr)}`}>
                      {signedPnlLabel(st.net_pnl_inr)}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>
        )}

        {authenticated && <WeeklyCoachSection />}

        <section aria-label="Journal entries" className="space-y-2">
          <SectionHeader
            title="Journal entries"
            actions={
              <Button variant="outline" busy={rowsPanel.loading} onClick={() => void loadRows()}>
                Refresh
              </Button>
            }
          />
          {rowsPanel.loading && rows.length === 0 && authenticated ? (
            <SkeletonRows rows={6} />
          ) : rowsPanel.error && rows.length === 0 && authenticated ? (
            <PanelError message={`Journal unavailable: ${rowsPanel.error}`} onRetry={() => void loadRows()} />
          ) : authenticated && rows.length === 0 ? (
            <EmptyState
              icon={BookOpen}
              title="No journal entries recorded yet"
              description="Closed paper or live trades will appear here with charges and outcomes."
            />
          ) : authenticated && filtered.length === 0 ? (
            <EmptyState
              icon={BookOpen}
              title={`No ${modeFilter} entries`}
              description={`The journal has ${rows.length} entries, but none in ${modeFilter} mode.`}
              action={
                <Button variant="outline" onClick={() => setModeFilter("ALL")}>
                  Show all modes
                </Button>
              }
            />
          ) : authenticated ? (
            <>
              {rowsPanel.error && (
                <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
                  <span>Refresh failed ({rowsPanel.error}) — showing last loaded entries.</span>
                  <Button variant="outline" onClick={() => void loadRows()}>
                    Retry
                  </Button>
                </div>
              )}
              <div className={`terminal-card overflow-x-auto ${rowsPanel.error ? "opacity-60" : ""}`}>
                <p className="px-3 pt-2 text-data text-terminal-muted sm:hidden">
                  Scroll horizontally to see all columns →
                </p>
                <Table caption="Closed trade journal entries with execution mode, symbol, strategy, outcome,
                    signed net P&amp;L, charges, exit time and notes. Live rows are marked LIVE." className="" mobileCards>
                  
                  <TableHead>
                    <Tr>
                      <Th scope="col" className="sticky left-0 bg-terminal-panel z-10">Mode</Th>
                      <Th scope="col" className="">Symbol</Th>
                      <Th scope="col" className="">Strategy</Th>
                      <Th scope="col" className="">Outcome</Th>
                      <Th scope="col" className="">Net P&amp;L</Th>
                      <Th scope="col" className="">Charges</Th>
                      <Th scope="col" className="">Exit (IST)</Th>
                      <Th scope="col" className="">Notes</Th>
                      <Th scope="col" className="">Coach</Th>
                    </Tr>
                  </TableHead>
                  <tbody className="divide-y divide-terminal-border">
                    {filtered.map((r) => {
                      const isLive = r.execution_mode === "LIVE";
                      const exitMs = r.exit_ts ? Date.parse(r.exit_ts) : NaN;
                      const reviewOpen = selectedReviewId === r.id;
                      return (
                        <React.Fragment key={r.id}>
                        <Tr
                          className={`hover:bg-terminal-surface/60 transition-colors ${
                            isLive ? "border-l-4 border-l-loss-solid bg-loss/40" : ""
                          }`}
                        >
                          <Td label="Mode" className="sticky left-0 bg-terminal-panel">
                            {isLive ? (
                              <StatusPill tone="live">LIVE — real money</StatusPill>
                            ) : (
                              <StatusPill tone="paper">{r.execution_mode}</StatusPill>
                            )}
                          </Td>
                          <Th scope="row" className="font-semibold text-terminal-text">
                            {r.trading_symbol}
                          </Th>
                          <Td label="Strategy" className="text-terminal-secondary">{r.strategy_code}</Td>
                          <Td label="Outcome" className="text-terminal-secondary">{r.outcome_status}</Td>
                          <Td label="Net P&L" className={`font-semibold ${pnlTone(r.net_pnl_inr)}`}>
                            {signedPnlLabel(r.net_pnl_inr)}
                          </Td>
                          <Td label="Charges" className="text-terminal-secondary">{formatInr(r.charges_inr)}</Td>
                          <Td label="Exit (IST)" className="text-terminal-secondary">
                            {Number.isFinite(exitMs) ? formatIstTime(exitMs) : "—"}
                          </Td>
                          <Td label="Notes" className="text-terminal-muted font-sans">{r.notes || "—"}</Td>
                          <Td label="Coach" className="">
                            <Button
                              variant={reviewOpen ? "primary" : "outline"}
                              aria-expanded={reviewOpen}
                              aria-controls={`coach-review-${r.id}`}
                              aria-label={`${reviewOpen ? "Hide" : "Show"} coach review for ${r.trading_symbol}`}
                              onClick={() => setSelectedReviewId(reviewOpen ? null : r.id)}
                            >
                              {reviewOpen ? "Hide review" : "Review"}
                            </Button>
                          </Td>
                        </Tr>
                        {reviewOpen && (
                          <Tr className="bg-terminal-bg/60">
                            <Td label="Trade review" colSpan={9} className="">
                              <div id={`coach-review-${r.id}`}>
                                <TradeReviewPanel journalId={r.id} />
                              </div>
                            </Td>
                          </Tr>
                        )}
                        </React.Fragment>
                      );
                    })}
                  </tbody>
                </Table>
              </div>
            </>
          ) : null}
        </section>
          </>
        )}
      </div>
    </AppShell>
  );
}
