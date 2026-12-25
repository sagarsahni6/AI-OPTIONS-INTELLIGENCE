"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { Gauge, LogIn, RefreshCw } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import {
  Button,
  PanelError,
  SectionHeader,
  SkeletonRows,
  StaleChip,
  StatCard,
  StatusPill,
  type PillTone,
} from "@/components/common/ui";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import { PctOrUnavailable, SignedInr, SignedR } from "@/components/shadow/ShadowUI";
import {
  REGIME_BUCKETS,
  bucketLabel,
  fetchRegimeCurrent,
  fetchRegimeHistory,
  fetchSuitability,
  type RegimeBucket,
  type RegimeCurrent,
  type RegimeHistory,
  type SuitabilityCell,
  type SuitabilityMatrix,
  type SuitabilityStrategy,
} from "@/components/tools/regimeData";
import { PredictorRegimeSection } from "@/components/predictor/PredictorRegimeSection";
import { getStoredAccessToken } from "@/lib/api";
import { formatIstDateTime, formatIstTime, formatNumber } from "@/lib/format";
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
      if (seqRef.current !== seq) return;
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

const UNDERLYINGS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"] as const;

const BUCKET_BAR: Record<string, string> = {
  TREND_UP: "bg-profit-solid",
  TREND_DOWN: "bg-loss-solid",
  RANGE: "bg-terminal-muted",
  HIGH_VOL: "bg-warn-solid",
  EVENT: "bg-warn-solid",
  INSUFFICIENT_DATA: "bg-terminal-surface",
};

const BUCKET_PILL: Record<string, PillTone> = {
  TREND_UP: "profit",
  TREND_DOWN: "loss",
  RANGE: "neutral",
  HIGH_VOL: "warn",
  EVENT: "warn",
  INSUFFICIENT_DATA: "warn",
};

function RegimePill({ regime }: { regime: string }) {
  return (
    <StatusPill tone={BUCKET_PILL[regime] ?? "neutral"}>
      {bucketLabel(regime)}
    </StatusPill>
  );
}

function ProbabilityBars({ current }: { current: RegimeCurrent }) {
  const rows = useMemo(
    () =>
      [...REGIME_BUCKETS]
        .map((bucket) => ({
          bucket,
          prob: current.probabilities[bucket],
          score: current.scores[bucket],
        }))
        .sort((a, b) => (b.prob ?? -1) - (a.prob ?? -1)),
    [current]
  );
  return (
    <div className="space-y-2" role="list" aria-label="Regime probabilities">
      {rows.map(({ bucket, prob, score }) => (
        <div key={bucket} role="listitem" className="flex items-center gap-2">
          <span className="w-24 shrink-0 text-xs font-medium text-terminal-text">
            {bucketLabel(bucket)}
          </span>
          <div
            className="h-4 flex-1 overflow-hidden rounded bg-terminal-surface"
            role="img"
            aria-label={
              prob === null
                ? `${bucketLabel(bucket)} probability unavailable`
                : `${bucketLabel(bucket)} probability ${formatNumber(prob * 100, 1)} percent`
            }
          >
            {prob !== null && (
              <div
                className={`h-full ${BUCKET_BAR[bucket]} ${bucket === current.labRegime ? "" : "opacity-60"}`}
                style={{ width: `${Math.max(1, prob * 100)}%` }}
              />
            )}
          </div>
          <span className="w-20 shrink-0 text-right text-xs tabular-nums text-terminal-text">
            {prob === null ? (
              <span className="font-semibold text-warn">Unavailable</span>
            ) : (
              `${formatNumber(prob * 100, 1)}%`
            )}
          </span>
          <span className="hidden w-16 shrink-0 text-right text-data tabular-nums text-terminal-muted sm:block">
            {score === null ? "" : `score ${formatNumber(score, 0)}`}
          </span>
        </div>
      ))}
      <p className="text-data text-terminal-muted">
        Tempered scores, not measured frequencies — v1 is rule-based and uncalibrated. Every
        bucket keeps at least a 3% floor so no regime reads as impossible.
      </p>
    </div>
  );
}

function cellToneClass(cell: SuitabilityCell, source: "shadow" | "backtest"): string {
  if (cell.dataStatus !== "OK") return "bg-terminal-surface/40 text-terminal-muted";
  const metric = source === "shadow" ? cell.expectancyR : cell.expectancyInr;
  if (metric === null) return "bg-terminal-surface/40";
  return metric > 0 ? "bg-profit-bg" : metric < 0 ? "bg-loss-bg" : "bg-terminal-surface/40";
}

function SuitabilityCellView({
  cell,
  source,
  minCellN,
}: {
  cell: SuitabilityCell;
  source: "shadow" | "backtest";
  minCellN: number;
}) {
  if (cell.n === null || cell.n === 0) {
    return (
      <span className="text-terminal-muted">
        no data<span className="block text-data">n=0</span>
      </span>
    );
  }
  return (
    <span className="tabular-nums">
      {source === "shadow" ? (
        <SignedR value={cell.expectancyR} decimals={2} showWord={false} />
      ) : (
        <SignedInr value={cell.expectancyInr} />
      )}
      <span className="block text-data text-terminal-secondary">
        n={formatNumber(cell.n, 0)}
        {source === "backtest" && (cell.nSynthetic ?? 0) > 0
          ? ` · ${formatNumber(cell.nSynthetic ?? 0, 0)} synthetic`
          : ""}
      </span>
      {cell.dataStatus !== "OK" && (
        <span className="block text-data font-semibold text-warn">n&lt;{minCellN} — insufficient</span>
      )}
    </span>
  );
}

/* --------------------------------------------------------------------- page */

export default function RegimeLabPage() {
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const authed = authenticated === true;
  const [underlying, setUnderlying] = useState<string>("NIFTY");
  const [source, setSource] = useState<"shadow" | "backtest">("shadow");
  const [selectedStrategy, setSelectedStrategy] = useState<string | null>(null);

  const currentPanel = usePanel<RegimeCurrent>(() => fetchRegimeCurrent(underlying), authed);
  const historyPanel = usePanel<RegimeHistory>(() => fetchRegimeHistory(underlying, 7), authed);
  const suitabilityPanel = usePanel<SuitabilityMatrix>(fetchSuitability, authed);

  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
  }, []);

  const refreshCurrent = useCallback(async () => {
    await Promise.allSettled([currentPanel.refresh(), historyPanel.refresh()]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authed, underlying]);

  usePolling(refreshCurrent, 30_000, { enabled: authenticated !== null, runImmediately: true });
  usePolling(suitabilityPanel.refresh, 180_000, { enabled: authed, runImmediately: true });

  useEffect(() => {
    if (authed) void refreshCurrent();
  }, [authed, underlying, refreshCurrent]);

  const current = currentPanel.panel.data;
  const history = historyPanel.panel.data;
  const matrix = suitabilityPanel.panel.data;

  const selected: SuitabilityStrategy | null = useMemo(
    () => matrix?.strategies.find((s) => s.strategyCode === selectedStrategy) ?? null,
    [matrix, selectedStrategy]
  );

  const historyStrip = useMemo(
    () => (history ? [...history.snapshots].reverse().slice(-60) : []),
    [history]
  );

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Regime Lab"
          subtitle="Which market regime are we in — and which strategies have actually made money in it?"
          badge={<StatusPill tone="paper">READ-ONLY ANALYTICS — never gates trades</StatusPill>}
          actions={
            <span className="flex flex-wrap items-center gap-2">
              <StaleChip
                updatedAt={currentPanel.panel.updatedAt}
                warnAfterMs={35_000}
                staleAfterMs={45_000}
              />
              <Button
                variant="outline"
                busy={currentPanel.panel.loading}
                onClick={() => {
                  void refreshCurrent();
                  void suitabilityPanel.refresh();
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
              Sign in to view Regime Lab. No regime data is shown while signed out.
            </p>
            <Link
              href="/login?next=/regime-lab"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel px-4 py-2 text-xs font-semibold text-terminal-text hover:bg-terminal-surface transition-colors"
            >
              <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
              Sign in to view Regime Lab
            </Link>
          </div>
        )}

        {authed && (
          <>
            <NoticeBanner
              tone="warning"
              message="Regime Lab v1 is rule-based and NOT calibrated: probabilities are tempered scores from documented rules (base regime, ADX/DI, choppiness, ATR & IV percentiles, VRP, breadth, VIX, dealer GEX, event calendar), not measured frequencies. Treat them as a structured second opinion — they never gate or alter a trade."
            />

            <div className="flex flex-wrap items-end gap-2">
              <label className="flex flex-col gap-1 text-data font-medium text-terminal-muted">
                Underlying
                <select
                  aria-label="Select underlying"
                  value={underlying}
                  onChange={(e) => setUnderlying(e.target.value)}
                  className="terminal-input text-xs min-h-[40px]"
                >
                  {UNDERLYINGS.map((u) => (
                    <option key={u} value={u}>
                      {u}
                    </option>
                  ))}
                </select>
              </label>
              <p className="text-data text-terminal-muted">
                5-minute read, refreshed every 30s. Each visit records a throttled snapshot for
                the history below.
              </p>
            </div>

            {/* Current regime */}
            <section aria-label="Current regime" className="space-y-2">
              <SectionHeader
                title={`Current regime — ${underlying}`}
                actions={
                  <StaleChip
                    updatedAt={currentPanel.panel.updatedAt}
                    warnAfterMs={35_000}
                    staleAfterMs={45_000}
                  />
                }
              />
              {currentPanel.panel.loading && !current ? (
                <SkeletonRows rows={5} />
              ) : currentPanel.panel.error && !current ? (
                <PanelError
                  message={`Regime read unavailable: ${currentPanel.panel.error}`}
                  onRetry={() => void currentPanel.refresh()}
                />
              ) : current ? (
                <div className={currentPanel.panel.error ? "opacity-60 space-y-3" : "space-y-3"}>
                  {currentPanel.panel.error && (
                    <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
                      <span>
                        Refresh failed ({currentPanel.panel.error}) — showing last data from{" "}
                        {formatIstTime(currentPanel.panel.updatedAt)}.
                      </span>
                      <Button variant="outline" onClick={() => void currentPanel.refresh()}>
                        Retry
                      </Button>
                    </div>
                  )}
                  {current.status === "INSUFFICIENT_DATA" ? (
                    <NoticeBanner
                      tone="warning"
                      message="Insufficient data: the platform classifier has too few candles and fewer than 3 lab inputs could be read, so no probabilities are shown rather than invented. The inputs table below shows exactly what is missing."
                    />
                  ) : (
                    <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
                      <StatCard
                        label="Lab regime"
                        value={<RegimePill regime={current.labRegime} />}
                        sub={
                          current.labRegime === "EVENT" && current.directionalLean
                            ? `overlay on a ${bucketLabel(current.directionalLean)} lean`
                            : `bias ${current.bias.toLowerCase()}`
                        }
                      />
                      <StatCard
                        label="Top probability"
                        value={
                          current.probabilities[current.labRegime as RegimeBucket] !== null &&
                          current.probabilities[current.labRegime as RegimeBucket] !== undefined
                            ? `${formatNumber((current.probabilities[current.labRegime as RegimeBucket] ?? 0) * 100, 1)}%`
                            : "Unavailable"
                        }
                        sub={`${bucketLabel(current.labRegime)} · uncalibrated score`}
                      />
                      <StatCard
                        label="Platform regime (join key)"
                        value={current.platformRegime.replaceAll("_", " ")}
                        sub={`base classifier: ${current.baseRegime.replaceAll("_", " ")}`}
                      />
                      <StatCard
                        label="Snapshot recorded"
                        value={
                          current.snapshotTs ? (
                            <span className="text-xs">{formatIstDateTime(current.snapshotTs)}</span>
                          ) : (
                            <span className="text-warn">Unavailable</span>
                          )
                        }
                        sub={`${current.modelVersion} · calibrated: ${current.calibrated === true ? "yes" : "no"}`}
                      />
                    </div>
                  )}

                  <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                    <div className="terminal-card p-3.5 space-y-3">
                      <SectionHeader title="Bucket probabilities" />
                      <ProbabilityBars current={current} />
                      {current.unavailableInputs.length > 0 && (
                        <p className="text-data text-terminal-muted">
                          Not scored (unavailable):{" "}
                          {current.unavailableInputs
                            .map((i) => i.replaceAll("_", " "))
                            .join(", ")}
                          . Missing inputs contribute nothing — they are never assumed neutral.
                        </p>
                      )}
                    </div>

                    <div className="terminal-card p-3.5 space-y-3">
                      <SectionHeader title="Why — score drivers" />
                      {current.drivers.length === 0 ? (
                        <p className="text-xs text-terminal-muted">
                          No input contributed a score yet. Drivers appear here as soon as any
                          input can be read.
                        </p>
                      ) : (
                        <ul className="space-y-1.5">
                          {current.drivers.map((d, i) => (
                            <li
                              key={`${d.input}-${d.effect}-${i}`}
                              className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-xs"
                            >
                              <StatusPill tone="info">{d.effect}</StatusPill>
                              <span className="font-mono text-terminal-secondary">
                                {d.input}={d.value}
                              </span>
                              <span className="text-terminal-muted">{d.note}</span>
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>
                  </div>

                  <div className="terminal-card overflow-x-auto">
                    <Table
                      caption="Regime Lab inputs for the current read, with provenance and unavailable states."
                      className="min-w-[560px]"
                    >
                      <TableHead>
                        <Tr>
                          <Th scope="col" className="">Input</Th>
                          <Th scope="col" className="">Value</Th>
                          <Th scope="col" className="">Detail</Th>
                        </Tr>
                      </TableHead>
                      <tbody className="divide-y divide-terminal-border">
                        {current.inputRows.map((row) => (
                          <Tr key={row.key} className="hover:bg-terminal-surface/60 transition-colors">
                            <Th scope="row" className="font-medium text-terminal-text">
                              {row.label}
                            </Th>
                            <Td className="tabular-nums">
                              {row.display ?? (
                                <span className="font-semibold text-warn">Unavailable</span>
                              )}
                            </Td>
                            <Td className="text-terminal-muted font-sans">{row.detail ?? "—"}</Td>
                          </Tr>
                        ))}
                      </tbody>
                    </Table>
                  </div>
                </div>
              ) : null}
            </section>

            {/* History */}
            <section aria-label="Regime history" className="space-y-2">
              <SectionHeader
                title="Recorded regime history (7 days)"
                actions={
                  <StaleChip
                    updatedAt={historyPanel.panel.updatedAt}
                    warnAfterMs={35_000}
                    staleAfterMs={45_000}
                  />
                }
              />
              {historyPanel.panel.loading && !history ? (
                <SkeletonRows rows={3} />
              ) : historyPanel.panel.error && !history ? (
                <PanelError
                  message={`Regime history unavailable: ${historyPanel.panel.error}`}
                  onRetry={() => void historyPanel.refresh()}
                />
              ) : history && history.snapshots.length === 0 ? (
                <EmptyState
                  icon={Gauge}
                  title="No recorded snapshots yet"
                  description={
                    history.note ??
                    "Snapshots accrue from scans and Regime Lab visits — this strip fills in as sessions run."
                  }
                />
              ) : history ? (
                <div className="terminal-card p-3.5 space-y-3">
                  <div>
                    <div
                      className="flex h-6 w-full overflow-hidden rounded border border-terminal-border"
                      role="img"
                      aria-label={`Regime history strip: ${historyStrip.length} snapshots, oldest to newest`}
                    >
                      {historyStrip.map((snap) => (
                        <div
                          key={snap.id}
                          className={`h-full flex-1 ${BUCKET_BAR[snap.labRegime] ?? "bg-terminal-surface"} border-r border-terminal-bg/40 last:border-r-0`}
                          title={`${snap.snapshotTs ? formatIstDateTime(snap.snapshotTs) : "—"} · ${bucketLabel(snap.labRegime)}${snap.topProbability !== null ? ` ${formatNumber(snap.topProbability * 100, 0)}%` : ""} · ${snap.source}`}
                        />
                      ))}
                    </div>
                    <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-1">
                      {REGIME_BUCKETS.map((bucket) => (
                        <span key={bucket} className="inline-flex items-center gap-1 text-data text-terminal-muted">
                          <span className={`inline-block h-2.5 w-2.5 rounded-sm ${BUCKET_BAR[bucket]}`} aria-hidden="true" />
                          {bucketLabel(bucket)}
                        </span>
                      ))}
                      <span className="text-data text-terminal-muted">
                        oldest → newest · {formatNumber(history.count, 0)} snapshots in 7 days
                      </span>
                    </div>
                  </div>
                  <div className="overflow-x-auto">
                    <Table
                      caption="Most recent Regime Lab snapshots with timestamps, lab and platform regimes, bias and top probability."
                      className="min-w-[640px]"
                    >
                      <TableHead>
                        <Tr>
                          <Th scope="col" className="">Time (IST)</Th>
                          <Th scope="col" className="">Lab regime</Th>
                          <Th scope="col" className="">Platform regime</Th>
                          <Th scope="col" className="">Bias</Th>
                          <Th scope="col" className="">Top prob.</Th>
                          <Th scope="col" className="">Source</Th>
                        </Tr>
                      </TableHead>
                      <tbody className="divide-y divide-terminal-border">
                        {history.snapshots.slice(0, 12).map((snap) => (
                          <Tr key={snap.id} className="hover:bg-terminal-surface/60 transition-colors">
                            <Td className="tabular-nums text-terminal-secondary">
                              {snap.snapshotTs ? formatIstDateTime(snap.snapshotTs) : "—"}
                            </Td>
                            <Td className="">
                              <RegimePill regime={snap.labRegime} />
                            </Td>
                            <Td className="text-terminal-secondary">
                              {snap.platformRegime.replaceAll("_", " ")}
                            </Td>
                            <Td className="text-terminal-secondary">{snap.bias}</Td>
                            <Td className="tabular-nums">
                              {snap.topProbability === null ? (
                                <span className="font-semibold text-warn">Unavailable</span>
                              ) : (
                                `${formatNumber(snap.topProbability * 100, 1)}%`
                              )}
                            </Td>
                            <Td className="text-terminal-muted">{snap.source}</Td>
                          </Tr>
                        ))}
                      </tbody>
                    </Table>
                  </div>
                </div>
              ) : null}
            </section>

            {/* Suitability matrix */}
            <section aria-label="Strategy suitability by regime" className="space-y-2">
              <SectionHeader
                title="Strategy suitability — expectancy by regime bucket"
                actions={
                  <span className="flex flex-wrap items-center gap-2">
                    <StaleChip
                      updatedAt={suitabilityPanel.panel.updatedAt}
                      warnAfterMs={190_000}
                      staleAfterMs={210_000}
                    />
                    <span role="group" aria-label="Evidence source" className="inline-flex overflow-hidden rounded-md border border-terminal-border-strong">
                      <button
                        type="button"
                        aria-pressed={source === "shadow"}
                        onClick={() => setSource("shadow")}
                        className={`min-h-[40px] px-3 text-xs font-semibold transition-colors ${source === "shadow" ? "bg-terminal-surface text-terminal-text" : "text-terminal-muted hover:text-terminal-text"}`}
                      >
                        Shadow (settled)
                      </button>
                      <button
                        type="button"
                        aria-pressed={source === "backtest"}
                        onClick={() => setSource("backtest")}
                        className={`min-h-[40px] px-3 text-xs font-semibold transition-colors ${source === "backtest" ? "bg-terminal-surface text-terminal-text" : "text-terminal-muted hover:text-terminal-text"}`}
                      >
                        Backtest
                      </button>
                    </span>
                  </span>
                }
              />
              {suitabilityPanel.panel.loading && !matrix ? (
                <SkeletonRows rows={4} />
              ) : suitabilityPanel.panel.error && !matrix ? (
                <PanelError
                  message={`Suitability matrix unavailable: ${suitabilityPanel.panel.error}`}
                  onRetry={() => void suitabilityPanel.refresh()}
                />
              ) : matrix ? (
                <div className="space-y-3">
                  <p className="text-data text-terminal-muted max-w-3xl">
                    {source === "shadow"
                      ? `Settled counterfactual shadow evidence after costs: ${formatNumber(matrix.shadowSettledTotal ?? 0, 0)} settled rows bucketed by generation-time regime (EVENT when event risk was active). Cells show expectancy in R with sample size; cells under n=${matrix.minCellN} are muted and flagged — shown, but not proven.`
                      : `Backtest trades: ${formatNumber(matrix.backtestTradesTotal ?? 0, 0)} trades (${formatNumber(matrix.backtestSyntheticTrades ?? 0, 0)} from synthetic runs, counted per cell). Backtest trades record no R multiple, so cells show expectancy in ₹; EVENT cells are empty because backtests carry no event feature.`}
                    {matrix.excludedUnknownRegime !== null && matrix.excludedUnknownRegime > 0
                      ? ` ${formatNumber(matrix.excludedUnknownRegime, 0)} shadow rows had an unmapped regime and were excluded rather than guessed into a bucket.`
                      : ""}
                    {source === "backtest" &&
                    matrix.backtestUnknownStrategyTrades !== null &&
                    matrix.backtestUnknownStrategyTrades > 0
                      ? ` ${formatNumber(matrix.backtestUnknownStrategyTrades, 0)} backtest trades could not be linked to a strategy and sit under UNKNOWN_STRATEGY.`
                      : ""}{" "}
                    Click a strategy row for full cell detail. Colour is never the only signal —
                    every cell carries its numbers.
                  </p>
                  <div className="terminal-card overflow-x-auto">
                    <p className="px-3 pt-2 text-data text-terminal-muted sm:hidden">
                      Scroll horizontally to see all buckets →
                    </p>
                    <Table
                      caption={`Strategy by regime bucket ${source === "shadow" ? "settled shadow" : "backtest"} expectancy with sample sizes. Cells under the minimum sample are flagged insufficient.`}
                      className="min-w-[820px]"
                    >
                      <TableHead>
                        <Tr>
                          <Th scope="col" className="">Strategy</Th>
                          {REGIME_BUCKETS.map((bucket) => (
                            <Th key={bucket} scope="col" className="">
                              {bucketLabel(bucket)}
                            </Th>
                          ))}
                        </Tr>
                      </TableHead>
                      <tbody className="divide-y divide-terminal-border">
                        {matrix.strategies.map((strat) => {
                          const cells = source === "shadow" ? strat.cells : strat.backtestCells;
                          const isSelected = selectedStrategy === strat.strategyCode;
                          return (
                            <Tr
                              key={strat.strategyCode}
                              className={`cursor-pointer transition-colors hover:bg-terminal-surface/60 ${isSelected ? "bg-terminal-surface/80" : ""}`}
                              onClick={() =>
                                setSelectedStrategy(isSelected ? null : strat.strategyCode)
                              }
                              aria-selected={isSelected}
                            >
                              <Th scope="row" className="font-semibold text-terminal-text">
                                <button
                                  type="button"
                                  className="text-left font-semibold hover:underline"
                                  aria-expanded={isSelected}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    setSelectedStrategy(isSelected ? null : strat.strategyCode);
                                  }}
                                >
                                  {strat.strategyCode}
                                </button>
                                <span className="block text-data font-normal text-terminal-muted">
                                  {source === "shadow"
                                    ? `${formatNumber(strat.shadowTotal, 0)} settled`
                                    : `${formatNumber(REGIME_BUCKETS.reduce((acc, b) => acc + (strat.backtestCells[b].n ?? 0), 0), 0)} trades`}
                                </span>
                              </Th>
                              {REGIME_BUCKETS.map((bucket) => (
                                <Td key={bucket} className={cellToneClass(cells[bucket], source)}>
                                  <SuitabilityCellView
                                    cell={cells[bucket]}
                                    source={source}
                                    minCellN={matrix.minCellN}
                                  />
                                </Td>
                              ))}
                            </Tr>
                          );
                        })}
                      </tbody>
                    </Table>
                  </div>

                  {selected && (
                    <div className="terminal-card p-3.5 space-y-3" aria-label={`Detail for ${selected.strategyCode}`}>
                      <SectionHeader
                        title={`${selected.strategyCode} — ${source === "shadow" ? "shadow" : "backtest"} detail`}
                        actions={
                          <Button variant="ghost" onClick={() => setSelectedStrategy(null)}>
                            Close
                          </Button>
                        }
                      />
                      <div className="overflow-x-auto">
                        <Table
                          caption={`Per-bucket detail for ${selected.strategyCode}: sample sizes, expectancy in R and rupees, win rate, profit factor and data status.`}
                          className="min-w-[720px]"
                        >
                          <TableHead>
                            <Tr>
                              <Th scope="col" className="">Bucket</Th>
                              <Th scope="col" className="">n (with R)</Th>
                              <Th scope="col" className="">Expectancy R</Th>
                              <Th scope="col" className="">Expectancy ₹/trade</Th>
                              <Th scope="col" className="">Win rate</Th>
                              <Th scope="col" className="">Profit factor (R)</Th>
                              <Th scope="col" className="">Data status</Th>
                            </Tr>
                          </TableHead>
                          <tbody className="divide-y divide-terminal-border">
                            {REGIME_BUCKETS.map((bucket) => {
                              const cell =
                                source === "shadow"
                                  ? selected.cells[bucket]
                                  : selected.backtestCells[bucket];
                              return (
                                <Tr key={bucket} className="hover:bg-terminal-surface/60 transition-colors">
                                  <Th scope="row" className="">
                                    <RegimePill regime={bucket} />
                                  </Th>
                                  <Td className="tabular-nums text-terminal-secondary">
                                    {cell.n === null ? "Unavailable" : formatNumber(cell.n, 0)}
                                    {cell.nWithR !== null ? ` (${formatNumber(cell.nWithR, 0)} with R)` : ""}
                                    {source === "backtest" && (cell.nSynthetic ?? 0) > 0
                                      ? ` · ${formatNumber(cell.nSynthetic ?? 0, 0)} synthetic`
                                      : ""}
                                  </Td>
                                  <Td className="">
                                    <SignedR value={cell.expectancyR} decimals={3} />
                                  </Td>
                                  <Td className="">
                                    <SignedInr value={cell.expectancyInr} />
                                  </Td>
                                  <Td className="text-terminal-secondary">
                                    <PctOrUnavailable value={cell.winRate} />
                                  </Td>
                                  <Td className="tabular-nums text-terminal-secondary">
                                    {cell.profitFactorR !== null ? (
                                      formatNumber(cell.profitFactorR, 2)
                                    ) : (
                                      <span className="font-semibold text-warn">Unavailable</span>
                                    )}
                                  </Td>
                                  <Td className="">
                                    {cell.dataStatus === "OK" ? (
                                      <StatusPill tone="profit">OK · n≥{matrix.minCellN}</StatusPill>
                                    ) : (
                                      <StatusPill tone="warn">
                                        Insufficient · n&lt;{matrix.minCellN}
                                      </StatusPill>
                                    )}
                                  </Td>
                                </Tr>
                              );
                            })}
                          </tbody>
                        </Table>
                      </div>
                      {matrix.mappingNote && (
                        <p className="text-data text-terminal-muted">{matrix.mappingNote}</p>
                      )}
                    </div>
                  )}
                </div>
              ) : null}
            </section>

            {/* Tomorrow Market Predictor (2026-12-24): section on the
                existing Regime Lab page — no new page. */}
            <PredictorRegimeSection authenticated={authenticated} />
          </>
        )}
      </div>
    </AppShell>
  );
}
