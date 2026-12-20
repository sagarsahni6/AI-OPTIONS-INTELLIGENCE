"use client";

/**
 * AI Trade Review Coach UI (Tool 2).
 *
 * TradeReviewPanel: per-trade plan-adherence review — deterministic rule
 * checklist, mistake tags and next action, plus the NIM narrative only
 * when the backend grounded it. Degraded reviews say so plainly.
 *
 * WeeklyCoachSection: trailing-window aggregates (costliest habits,
 * per-setup expectancy, adherence trend) from deterministic reviews.
 */

import React, { useCallback, useEffect, useState } from "react";
import { ClipboardCheck, RefreshCw, Sparkles } from "lucide-react";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import { EmptyState, pnlTone } from "@/components/common/TerminalUI";
import {
  Button,
  PanelError,
  SectionHeader,
  SkeletonRows,
  StatCard,
  StatusPill,
} from "@/components/common/ui";
import { formatInr, formatIstDateTime, formatNumber } from "@/lib/format";
import {
  fetchTradeReview,
  fetchWeeklyCoach,
  formatR,
  generateTradeReview,
  tagLabel,
  type CoachRule,
  type TradeReview,
  type WeeklyCoach,
} from "./coachData";

function ruleTone(status: CoachRule["status"]): "profit" | "loss" | "warn" {
  if (status === "PASS") return "profit";
  if (status === "FAIL") return "loss";
  return "warn";
}

function priceLabel(value: number | null): string {
  return value === null ? "Unavailable" : formatInr(value, 2);
}

function narrativeSummary(review: TradeReview): string | null {
  if (!review.narrative) return null;
  // Backend stores summary + appended observation bullets; observations are
  // rendered separately below, so show only the summary paragraph here.
  return review.narrative.split("\n\n- ")[0].trim() || null;
}

export function TradeReviewPanel({ journalId }: { journalId: string }) {
  const [review, setReview] = useState<TradeReview | null>(null);
  const [loading, setLoading] = useState(true);
  const [generating, setGenerating] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setReview(await fetchTradeReview(journalId));
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load coach review");
    } finally {
      setLoading(false);
    }
  }, [journalId]);

  useEffect(() => {
    void load();
  }, [load]);

  const generate = useCallback(
    async (regenerate: boolean) => {
      setGenerating(true);
      setError(null);
      try {
        setReview(await generateTradeReview(journalId, regenerate));
      } catch (e) {
        setError(e instanceof Error ? e.message : "Coach review generation failed");
      } finally {
        setGenerating(false);
      }
    },
    [journalId]
  );

  if (loading && !review) {
    return (
      <div className="space-y-2" aria-label="Trade review loading">
        <SkeletonRows rows={4} />
      </div>
    );
  }

  if (!review) {
    return (
      <div className="space-y-3 py-1">
        {error && <PanelError message={`Coach review unavailable: ${error}`} onRetry={() => void load()} />}
        <div className="flex flex-wrap items-center gap-3">
          <p className="text-xs text-terminal-secondary max-w-xl">
            No coach review yet for this trade. The coach checks the recorded plan
            (entry, size, stop, target, time stop, regime, costs) against what
            actually happened and names the costliest mistake, if any.
          </p>
          <Button variant="primary" busy={generating} onClick={() => void generate(false)}>
            <Sparkles className="w-3.5 h-3.5" aria-hidden="true" />
            {generating ? "Reviewing..." : "Generate coach review"}
          </Button>
        </div>
      </div>
    );
  }

  const facts = review.facts;
  const summary = narrativeSummary(review);
  const withheldForGrounding =
    review.groundingStatus === "PARTIAL" || review.groundingStatus === "UNGROUNDED";

  return (
    <div className="space-y-3 py-1 text-xs" aria-label="Trade coach review">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="flex flex-wrap items-center gap-2">
          <span className="font-semibold text-terminal-text">Trade Review Coach</span>
          {review.degraded ? (
            <StatusPill tone="warn">Deterministic review</StatusPill>
          ) : (
            <StatusPill tone="profit">AI narrative (grounded)</StatusPill>
          )}
          {facts.matchQuality === "FUZZY" && (
            <StatusPill tone="warn">Position matched by symbol + time</StatusPill>
          )}
          {facts.isBasket && (
            <StatusPill tone="neutral">
              Basket · {facts.legCount ?? facts.legs.length} legs
            </StatusPill>
          )}
        </span>
        <span className="flex flex-wrap items-center gap-2">
          {review.generatedAt && (
            <span className="text-data text-terminal-muted font-mono">
              Generated {formatIstDateTime(review.generatedAt)}
              {review.modelId ? ` · ${review.modelId}` : ""}
            </span>
          )}
          <Button variant="outline" busy={generating} onClick={() => void generate(true)}>
            <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
            {generating ? "Regenerating..." : "Regenerate"}
          </Button>
        </span>
      </div>

      {error && (
        <p className="text-warn">
          Refresh failed ({error}) — showing the last generated review.
        </p>
      )}

      <div className="flex flex-wrap items-center gap-1.5" aria-label="Mistake tags">
        {review.tags.length > 0 ? (
          review.tags.map((tag) => (
            <StatusPill key={tag} tone={tag === "NONE" ? "profit" : "loss"}>
              {tagLabel(tag)}
            </StatusPill>
          ))
        ) : (
          <StatusPill tone="warn">
            Tags incomplete — some checks could not be judged from recorded data
          </StatusPill>
        )}
      </div>

      <div className="grid grid-cols-2 lg:grid-cols-4 gap-2">
        <StatCard
          label="R-multiple"
          value={formatR(facts.rMultiple)}
          tone={facts.rMultiple === null ? "neutral" : facts.rMultiple >= 0 ? "profit" : "loss"}
          sub={
            facts.plannedRiskInr !== null
              ? `vs planned risk ${formatInr(facts.plannedRiskInr)}`
              : "Planned risk unavailable"
          }
        />
        <StatCard
          label="Net P&L"
          value={
            facts.netPnlInr === null ? (
              "Unavailable"
            ) : (
              <span className={pnlTone(facts.netPnlInr)}>
                {formatInr(facts.netPnlInr, 2, { signed: true })}
              </span>
            )
          }
          sub={
            facts.grossPnlInr !== null
              ? `Gross ${formatInr(facts.grossPnlInr, 2, { signed: true })}`
              : undefined
          }
        />
        <StatCard
          label="Entry vs plan"
          value={
            facts.entryDeviationPct === null
              ? "Unavailable"
              : `${facts.entryDeviationPct > 0 ? "+" : ""}${formatNumber(facts.entryDeviationPct, 2)}% adverse`
          }
          sub={
            facts.plannedEntry !== null
              ? `Planned ${priceLabel(facts.plannedEntry)} · filled ${priceLabel(facts.entryPrice)}`
              : "Planned entry unavailable"
          }
        />
        <StatCard
          label="Holding time"
          value={
            facts.holdMinutes === null
              ? "Unavailable"
              : `${formatNumber(facts.holdMinutes, 0)} min`
          }
          sub={
            facts.maxHoldingMinutes !== null
              ? `Max ${formatNumber(facts.maxHoldingMinutes, 0)} min`
              : "Max holding unavailable"
          }
        />
        <StatCard
          label="Exit"
          value={priceLabel(facts.exitPrice)}
          sub={facts.exitReason ? `Reason: ${facts.exitReason.replaceAll("_", " ")}` : undefined}
        />
        <StatCard
          label="Favourable excursion (MFE)"
          value={facts.mfeR === null ? "Unavailable" : formatR(facts.mfeR)}
          sub={facts.mfeUnavailableReason ?? "Peak favourable move in R"}
        />
        <StatCard
          label="Slippage vs mid"
          value={
            facts.slippageVsMidInr === null
              ? "Unavailable"
              : formatInr(facts.slippageVsMidInr, 2, { signed: true })
          }
          sub={facts.slippageApprox ? "Approximate (paper fill slippage)" : undefined}
        />
        <StatCard
          label="Costs (charges + slippage)"
          value={facts.costTotalInr === null ? "Unavailable" : formatInr(facts.costTotalInr)}
          sub={
            facts.chargesInr !== null ? `Charges ${formatInr(facts.chargesInr)}` : undefined
          }
        />
      </div>

      {facts.isBasket && facts.legs.length > 0 && (
        <div className="rounded border border-terminal-border bg-terminal-bg p-2.5 space-y-1 font-mono text-data">
          <div className="text-terminal-muted">LEGS</div>
          {facts.legs.map((leg, i) => (
            <div key={`${leg.symbol}-${i}`} className="flex flex-wrap gap-x-3 text-terminal-secondary">
              <span className="font-semibold text-terminal-text">{leg.symbol}</span>
              <span>
                {leg.side} × {leg.quantity ?? "—"}
              </span>
              <span>
                {priceLabel(leg.entryPrice)} → {priceLabel(leg.exitPrice)}
              </span>
            </div>
          ))}
        </div>
      )}

      <div className="space-y-1.5" aria-label="Plan adherence checks">
        <h3 className="font-semibold text-terminal-text">Plan-adherence checks</h3>
        <ul className="space-y-1.5">
          {review.rules.map((rule) => (
            <li
              key={rule.rule}
              className="flex flex-wrap items-start gap-2 rounded border border-terminal-border bg-terminal-bg px-2.5 py-1.5"
            >
              <StatusPill tone={ruleTone(rule.status)}>{rule.status}</StatusPill>
              <span className="min-w-0">
                <span className="font-semibold text-terminal-text">{rule.label}: </span>
                <span className="text-terminal-secondary">{rule.detail}</span>
              </span>
            </li>
          ))}
        </ul>
      </div>

      {summary ? (
        <div className="space-y-1.5" aria-label="Coach narrative">
          <h3 className="font-semibold text-terminal-text">Coach narrative</h3>
          <p className="text-terminal-secondary">{summary}</p>
          {review.observations.length > 0 && (
            <ul className="list-disc pl-4 space-y-1 text-terminal-secondary">
              {review.observations.map((item, i) => (
                <li key={i}>{item}</li>
              ))}
            </ul>
          )}
        </div>
      ) : (
        <p className="rounded border border-warn-border bg-warn-bg px-2.5 py-1.5 text-warn">
          AI narrative unavailable — deterministic review shown.
          {withheldForGrounding
            ? " The AI draft was withheld because it cited numbers that are not in the recorded trade facts."
            : ""}
        </p>
      )}

      {review.nextAction && (
        <div
          className="rounded border border-info-border bg-info-bg px-3 py-2"
          aria-label="Next action"
        >
          <span className="font-semibold text-info">Next action: </span>
          <span className="text-terminal-text">{review.nextAction}</span>
        </div>
      )}

      {review.dataGaps.length > 0 && (
        <details className="text-terminal-muted">
          <summary className="cursor-pointer font-medium">
            Not recorded / unavailable ({review.dataGaps.length})
          </summary>
          <ul className="list-disc pl-4 mt-1 space-y-0.5">
            {review.dataGaps.map((gap, i) => (
              <li key={i}>{gap}</li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

/* ------------------------------------------------------------- weekly view */

function weekLabel(weekStart: string): string {
  const ms = Date.parse(weekStart);
  if (!Number.isFinite(ms)) return weekStart;
  return new Intl.DateTimeFormat("en-IN", {
    timeZone: "Asia/Kolkata",
    day: "2-digit",
    month: "short",
  }).format(new Date(ms));
}

export function WeeklyCoachSection() {
  const [weekly, setWeekly] = useState<WeeklyCoach | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setWeekly(await fetchWeeklyCoach(28));
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load weekly coach report");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <section aria-label="Trade Review Coach weekly report" className="terminal-card p-3.5 space-y-3">
      <SectionHeader
        title="Trade Review Coach — last 28 days"
        actions={
          <Button variant="outline" busy={loading} onClick={() => void load()}>
            <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
            Refresh
          </Button>
        }
      />
      {loading && !weekly ? (
        <SkeletonRows rows={4} />
      ) : error && !weekly ? (
        <PanelError message={`Weekly coach report unavailable: ${error}`} onRetry={() => void load()} />
      ) : weekly && weekly.tradesReviewed === 0 ? (
        <EmptyState
          icon={ClipboardCheck}
          title="No closed trades to coach yet"
          description="Once paper or live trades close, the coach aggregates your costliest habits, per-setup expectancy and plan-adherence trend here."
        />
      ) : weekly ? (
        <div className={`space-y-3 text-xs ${error ? "opacity-60" : ""}`}>
          {error && (
            <p className="text-warn">Refresh failed ({error}) — showing the last weekly report.</p>
          )}
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-2">
            <StatCard label="Trades reviewed" value={formatNumber(weekly.tradesReviewed, 0)} />
            <StatCard
              label="Plan adherence"
              value={
                weekly.overallPassRate === null
                  ? "Unavailable"
                  : `${formatNumber(weekly.overallPassRate * 100, 1)}%`
              }
              sub="Passed checks / judged checks"
            />
            <StatCard
              label="Net P&L (28d)"
              value={
                weekly.netPnlInr === null ? (
                  "Unavailable"
                ) : (
                  <span className={pnlTone(weekly.netPnlInr)}>
                    {formatInr(weekly.netPnlInr, 2, { signed: true })}
                  </span>
                )
              }
            />
            <StatCard
              label="Total R"
              value={formatR(weekly.totalR)}
              tone={weekly.totalR === null ? "neutral" : weekly.totalR >= 0 ? "profit" : "loss"}
              sub="Sum of R where planned risk is known"
            />
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
            <div className="space-y-1.5">
              <h3 className="font-semibold text-terminal-text">Costliest habits</h3>
              {weekly.habits.length === 0 ? (
                <p className="text-terminal-muted">
                  No mistake tags in this window — keep the process unchanged.
                </p>
              ) : (
                <div className="overflow-x-auto">
                  <Table caption="Costliest mistake habits in the last 28 days, ranked by avoidable cost (losses on tagged trades).">
                    <TableHead>
                      <Tr>
                        <Th scope="col">Habit</Th>
                        <Th scope="col">Trades</Th>
                        <Th scope="col">Total R</Th>
                        <Th scope="col">Avoidable cost</Th>
                      </Tr>
                    </TableHead>
                    <tbody className="divide-y divide-terminal-border">
                      {weekly.habits.map((habit) => (
                        <Tr key={habit.tag}>
                          <Th scope="row" className="font-semibold text-terminal-text">
                            {habit.label}
                          </Th>
                          <Td label="Trades">{habit.trades}</Td>
                          <Td label="Total R">{formatR(habit.totalR)}</Td>
                          <Td label="Avoidable cost" className="font-semibold text-loss">
                            {habit.avoidableCostInr === null
                              ? "Unavailable"
                              : formatInr(habit.avoidableCostInr)}
                          </Td>
                        </Tr>
                      ))}
                    </tbody>
                  </Table>
                </div>
              )}
            </div>

            <div className="space-y-1.5">
              <h3 className="font-semibold text-terminal-text">Per-setup expectancy</h3>
              {weekly.setups.length === 0 ? (
                <p className="text-terminal-muted">No setups reviewed yet.</p>
              ) : (
                <div className="overflow-x-auto">
                  <Table caption="Per-strategy expectancy over the last 28 days.">
                    <TableHead>
                      <Tr>
                        <Th scope="col">Setup</Th>
                        <Th scope="col">n</Th>
                        <Th scope="col">Win rate</Th>
                        <Th scope="col">Expectancy</Th>
                        <Th scope="col">Avg R</Th>
                      </Tr>
                    </TableHead>
                    <tbody className="divide-y divide-terminal-border">
                      {weekly.setups.map((setup) => (
                        <Tr key={setup.strategyCode}>
                          <Th scope="row" className="font-semibold text-terminal-text">
                            {setup.strategyCode}
                          </Th>
                          <Td label="n">{setup.n}</Td>
                          <Td label="Win rate">
                            {setup.winRate === null
                              ? "Unavailable"
                              : `${formatNumber(setup.winRate * 100, 1)}%`}
                          </Td>
                          <Td
                            label="Expectancy"
                            className={setup.expectancyInr !== null ? pnlTone(setup.expectancyInr) : ""}
                          >
                            {setup.expectancyInr === null
                              ? "Unavailable"
                              : formatInr(setup.expectancyInr, 2, { signed: true })}
                          </Td>
                          <Td label="Avg R">{formatR(setup.avgR)}</Td>
                        </Tr>
                      ))}
                    </tbody>
                  </Table>
                </div>
              )}
            </div>
          </div>

          <div className="space-y-1.5">
            <h3 className="font-semibold text-terminal-text">Plan-adherence trend (weekly)</h3>
            {weekly.trend.length === 0 ? (
              <p className="text-terminal-muted">No weekly buckets yet.</p>
            ) : (
              <ul className="space-y-1.5">
                {weekly.trend.map((bucket) => (
                  <li key={bucket.weekStart} className="flex flex-wrap items-center gap-2 font-mono text-data">
                    <span className="w-24 shrink-0 text-terminal-muted">
                      Wk of {weekLabel(bucket.weekStart)}
                    </span>
                    <span className="w-16 shrink-0 text-terminal-secondary">
                      {bucket.trades} trade{bucket.trades === 1 ? "" : "s"}
                    </span>
                    {bucket.passRate === null ? (
                      <span className="text-warn">Adherence unavailable</span>
                    ) : (
                      <>
                        <span
                          className="h-2.5 min-w-24 flex-1 rounded bg-terminal-surface overflow-hidden"
                          role="img"
                          aria-label={`Plan adherence ${formatNumber(bucket.passRate * 100, 0)} percent`}
                        >
                          <span
                            className="block h-full bg-profit"
                            style={{ width: `${Math.round(bucket.passRate * 100)}%` }}
                          />
                        </span>
                        <span className="w-14 shrink-0 text-terminal-text">
                          {formatNumber(bucket.passRate * 100, 0)}%
                        </span>
                      </>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      ) : null}
    </section>
  );
}
