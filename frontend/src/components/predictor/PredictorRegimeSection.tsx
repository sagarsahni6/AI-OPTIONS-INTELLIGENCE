"use client";

/**
 * Regime Lab "Tomorrow forecast" section (no new page — Sagar,
 * 2026-12-24). Full detail behind the dashboard card: both
 * evening/morning versions for the target date, the feature snapshot,
 * scoring history, and calibration progress. Manual run buttons POST
 * /predictor/run, disable while in flight, and surface errors
 * truthfully — success is only claimed after the POST resolves.
 */

import React, { useCallback, useState } from "react";
import { CalendarClock, Play } from "lucide-react";
import { EmptyState, NoticeBanner } from "@/components/common/TerminalUI";
import {
  Button,
  PanelError,
  SectionHeader,
  SkeletonRows,
  StaleChip,
  StatusPill,
} from "@/components/common/ui";
import { Table, TableHead, Td, Th, Tr } from "@/components/common/Table";
import { formatIstDateTime, formatIstTime, formatNumber } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import {
  DIRECTION_LABELS,
  GAP_LABELS,
  calibrationProgressPct,
  emptyForecastMessage,
  fetchPredictorHistory,
  fetchPredictorLatest,
  formatSessionDate,
  gapCalibrationBins,
  headlineTargetDate,
  runPredictorForecast,
  topBucket,
  versionsForTargetDate,
  type ForecastKind,
  type PredictorForecast,
  type PredictorForecastWithScore,
  type PredictorLatest,
} from "./predictorData";
import {
  CalibrationBadge,
  EDUCATIONAL_NOTE,
  ForecastSummary,
  TrackRecordStats,
  pct,
  usePredictorPanel,
} from "./PredictorUI";

function signedPct(value: number): string {
  const sign = value > 0 ? "+" : "";
  return `${sign}${formatNumber(value, 2)}%`;
}

function VersionCard({
  kind,
  forecast,
  targetDate,
}: {
  kind: ForecastKind;
  forecast: PredictorForecast | null;
  targetDate: string | null;
}) {
  const label = kind === "evening" ? "Evening" : "Morning";
  return (
    <div className="terminal-card p-3.5 space-y-3">
      <SectionHeader
        title={`${label} version${targetDate ? ` — ${formatSessionDate(targetDate)}` : ""}`}
      />
      {forecast ? (
        <ForecastSummary forecast={forecast} detailed />
      ) : (
        <p className="text-xs text-terminal-muted">
          No {kind} forecast for this target date yet.
          {kind === "morning"
            ? " The morning version refreshes the evening call before the open."
            : " The evening version runs after the close before the session."}
        </p>
      )}
    </div>
  );
}

function FeatureSnapshotTable({ forecast }: { forecast: PredictorForecast }) {
  return (
    <div className="terminal-card overflow-x-auto">
      <Table
        caption={`Feature snapshot for the ${forecast.kind} forecast targeting ${formatSessionDate(forecast.targetDate)}, with availability status and as-of timestamps. Unavailable features are shown honestly, never assumed.`}
        className="min-w-[560px]"
        mobileCards
      >
        <TableHead>
          <Tr>
            <Th scope="col" className="">Feature</Th>
            <Th scope="col" className="">Value</Th>
            <Th scope="col" className="">Status</Th>
            <Th scope="col" className="">As of</Th>
          </Tr>
        </TableHead>
        <tbody className="divide-y divide-terminal-border">
          {forecast.features.length === 0 ? (
            <Tr>
              <Td label="Feature" className="text-terminal-muted" colSpan={4}>
                No feature snapshot was recorded for this forecast.
              </Td>
            </Tr>
          ) : (
            forecast.features.map((feature) => (
              <Tr
                key={feature.name}
                className="hover:bg-terminal-surface/60 transition-colors"
              >
                <Th scope="row" className="font-medium text-terminal-text">
                  {feature.name}
                </Th>
                <Td label="Value" className="tabular-nums">
                  {feature.status === "unavailable" || feature.value === null ? (
                    <span className="font-semibold text-warn">Unavailable</span>
                  ) : typeof feature.value === "number" ? (
                    formatNumber(feature.value, 4)
                  ) : (
                    feature.value
                  )}
                </Td>
                <Td label="Status" className="">
                  {feature.status === "ok" ? (
                    <StatusPill tone="profit">OK</StatusPill>
                  ) : feature.status === "stale" ? (
                    <StatusPill tone="warn">Stale</StatusPill>
                  ) : (
                    <StatusPill tone="warn">Unavailable</StatusPill>
                  )}
                </Td>
                <Td label="As of" className="tabular-nums text-terminal-secondary">
                  {feature.asOf ? formatIstDateTime(feature.asOf) : "—"}
                </Td>
              </Tr>
            ))
          )}
        </tbody>
      </Table>
    </div>
  );
}

function ScoringHistoryTable({
  history,
}: {
  history: PredictorForecastWithScore[];
}) {
  if (history.length === 0) {
    return (
      <EmptyState
        icon={CalendarClock}
        title="No forecasts recorded yet"
        description="Forecasts appear here as evening and morning runs complete, and each is scored against the actual session once it closes."
      />
    );
  }
  return (
    <div className="terminal-card overflow-x-auto">
      <Table
        caption="Forecast scoring history, newest first: predicted direction and gap calls against the actual session, with Brier score, range hit and gap correctness. Unscored forecasts are marked pending."
        className="min-w-[820px]"
        mobileCards
      >
        <TableHead>
          <Tr>
            <Th scope="col" className="">Target date</Th>
            <Th scope="col" className="">Kind</Th>
            <Th scope="col" className="">Predicted</Th>
            <Th scope="col" className="">Actual</Th>
            <Th scope="col" className="">Brier</Th>
            <Th scope="col" className="">Range hit</Th>
            <Th scope="col" className="">Gap correct</Th>
          </Tr>
        </TableHead>
        <tbody className="divide-y divide-terminal-border">
          {history.map((item) => {
            const dir = topBucket(item.direction);
            const gap = topBucket(item.gap);
            const score = item.score;
            return (
              <Tr
                key={item.id}
                className="hover:bg-terminal-surface/60 transition-colors"
              >
                <Th scope="row" className="font-medium text-terminal-text">
                  {formatSessionDate(item.targetDate)}
                </Th>
                <Td label="Kind" className="text-terminal-secondary">
                  {item.kind}
                </Td>
                <Td label="Predicted" className="tabular-nums text-terminal-secondary">
                  {DIRECTION_LABELS[dir.key]} {pct(dir.probability, 1)}
                  <span className="block text-data text-terminal-muted">
                    {GAP_LABELS[gap.key]} {pct(gap.probability, 1)} · range{" "}
                    {formatNumber(item.range.low, 0)}–
                    {formatNumber(item.range.high, 0)}
                  </span>
                </Td>
                <Td label="Actual" className="tabular-nums">
                  {score ? (
                    <>
                      <span
                        className={
                          score.actual.changePct > 0
                            ? "text-profit"
                            : score.actual.changePct < 0
                              ? "text-loss"
                              : "text-terminal-text"
                        }
                      >
                        {signedPct(score.actual.changePct)}
                      </span>
                      <span className="block text-data text-terminal-muted">
                        close {formatNumber(score.actual.close, 2)} · gap{" "}
                        {signedPct(score.actual.gapPct)} · H{" "}
                        {formatNumber(score.actual.high, 0)} / L{" "}
                        {formatNumber(score.actual.low, 0)}
                      </span>
                    </>
                  ) : (
                    <span className="text-terminal-muted">Pending — not scored yet</span>
                  )}
                </Td>
                <Td label="Brier" className="tabular-nums text-terminal-secondary">
                  {score ? (
                    <>
                      {formatNumber(score.brierDirection, 3)}
                      <span className="block text-data text-terminal-muted">
                        gap {formatNumber(score.brierGap, 3)}
                      </span>
                    </>
                  ) : (
                    "—"
                  )}
                </Td>
                <Td label="Range hit" className="">
                  {score ? (
                    score.rangeHit ? (
                      <StatusPill tone="profit">Hit</StatusPill>
                    ) : (
                      <StatusPill tone="loss">Miss</StatusPill>
                    )
                  ) : (
                    "—"
                  )}
                </Td>
                <Td label="Gap correct" className="">
                  {score ? (
                    score.gapCorrect ? (
                      <StatusPill tone="profit">Correct</StatusPill>
                    ) : (
                      <StatusPill tone="loss">Wrong</StatusPill>
                    )
                  ) : (
                    "—"
                  )}
                </Td>
              </Tr>
            );
          })}
        </tbody>
      </Table>
    </div>
  );
}

function CalibrationSummary({
  latest,
  history,
}: {
  latest: PredictorLatest;
  history: PredictorForecastWithScore[];
}) {
  const track = latest.trackRecord;
  const progress = calibrationProgressPct(track);
  const bins = gapCalibrationBins(history);
  const scoredInHistory = history.filter((item) => item.score !== null).length;
  return (
    <div className="terminal-card p-3.5 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-semibold text-terminal-text">
          Calibration
        </span>
        <CalibrationBadge track={track} />
      </div>
      <div
        role="progressbar"
        aria-label="Sessions scored toward the calibration threshold"
        aria-valuemin={0}
        aria-valuemax={track.calibrationThreshold}
        aria-valuenow={Math.min(track.scoredSessions, track.calibrationThreshold)}
        aria-valuetext={`${track.scoredSessions} of ${track.calibrationThreshold} sessions scored`}
        className="h-2.5 w-full overflow-hidden rounded-full bg-terminal-surface"
      >
        <div
          className={`h-full rounded-full ${track.calibrated ? "bg-profit-solid" : "bg-warn-solid"}`}
          style={{ width: `${Math.max(2, progress)}%` }}
        />
      </div>
      <p className="text-data text-terminal-muted">
        {track.scoredSessions}/{track.calibrationThreshold} sessions scored
        {track.calibrated
          ? " — calibration threshold met."
          : ` — probabilities stay labelled uncalibrated until ${track.calibrationThreshold} sessions are scored.`}
      </p>
      <TrackRecordStats track={track} />
      {!track.calibrated ? (
        <p className="text-xs text-terminal-muted">
          Insufficient data for a calibration curve:{" "}
          {Math.max(0, track.calibrationThreshold - track.scoredSessions)} more
          scored session
          {track.calibrationThreshold - track.scoredSessions === 1 ? "" : "s"}{" "}
          needed. The curve appears here once the threshold is met — it is not
          drawn from a handful of sessions.
        </p>
      ) : scoredInHistory === 0 ? (
        <p className="text-xs text-terminal-muted">
          Calibration threshold met, but the loaded history window contains no
          scored forecasts, so no reliability bins can be drawn from it.
        </p>
      ) : (
        <div className="space-y-2">
          <p className="text-xs text-terminal-secondary">
            Gap-call reliability — stated top-gap probability vs how often the
            gap call was correct, over the {scoredInHistory} scored forecasts
            in the loaded history window:
          </p>
          <div className="overflow-x-auto">
            <Table
              caption="Gap-call calibration bins: stated probability band, number of scored forecasts, mean stated probability and observed correctness rate."
              className="min-w-[480px]"
              mobileCards
            >
              <TableHead>
                <Tr>
                  <Th scope="col" className="">Stated probability</Th>
                  <Th scope="col" className="">Forecasts</Th>
                  <Th scope="col" className="">Mean stated</Th>
                  <Th scope="col" className="">Observed correct</Th>
                </Tr>
              </TableHead>
              <tbody className="divide-y divide-terminal-border">
                {bins.map((bin) => (
                  <Tr key={bin.label} className="hover:bg-terminal-surface/60 transition-colors">
                    <Th scope="row" className="font-medium text-terminal-text">
                      {bin.label}
                    </Th>
                    <Td label="Forecasts" className="tabular-nums text-terminal-secondary">
                      {formatNumber(bin.n, 0)}
                    </Td>
                    <Td label="Mean stated" className="tabular-nums text-terminal-secondary">
                      {bin.meanStated === null ? "—" : pct(bin.meanStated, 1)}
                    </Td>
                    <Td label="Observed correct" className="tabular-nums text-terminal-secondary">
                      {bin.observedRate === null ? "—" : pct(bin.observedRate, 1)}
                    </Td>
                  </Tr>
                ))}
              </tbody>
            </Table>
          </div>
        </div>
      )}
    </div>
  );
}

export function PredictorRegimeSection({
  authenticated,
}: {
  /** null while the page is still resolving the session. */
  authenticated: boolean | null;
}) {
  const authed = authenticated === true;
  const latestPanel = usePredictorPanel<PredictorLatest>(
    fetchPredictorLatest,
    authed
  );
  const historyPanel = usePredictorPanel<PredictorForecastWithScore[]>(
    () => fetchPredictorHistory(30),
    authed
  );
  const [runningKind, setRunningKind] = useState<ForecastKind | null>(null);
  const [runError, setRunError] = useState<string | null>(null);
  const [runMessage, setRunMessage] = useState<string | null>(null);

  const refreshAll = useCallback(async () => {
    await Promise.allSettled([latestPanel.refresh(), historyPanel.refresh()]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authed]);

  // Forecast data changes a few times a day; a 60s poll keeps a manual
  // run from another tab visible without hammering the API.
  usePolling(refreshAll, 60_000, {
    enabled: authenticated !== null,
    runImmediately: true,
  });

  const runForecast = useCallback(
    async (kind: ForecastKind) => {
      if (runningKind !== null) return;
      setRunningKind(kind);
      setRunError(null);
      setRunMessage(null);
      try {
        const forecast = await runPredictorForecast(kind);
        setRunMessage(
          `${kind === "evening" ? "Evening" : "Morning"} forecast generated for ${formatSessionDate(forecast.targetDate)} at ${formatIstDateTime(forecast.generatedAt)}.`
        );
        await refreshAll();
      } catch (e) {
        setRunError(
          e instanceof Error
            ? e.message
            : "The forecast run failed. No forecast was generated."
        );
      } finally {
        setRunningKind(null);
      }
    },
    [runningKind, refreshAll]
  );

  const latest = latestPanel.panel.data;
  const history = historyPanel.panel.data ?? [];
  const targetDate = headlineTargetDate(latest, history);
  const versions = versionsForTargetDate(latest, history, targetDate);
  const featureForecast = latest?.forecast ?? versions.morning ?? versions.evening;
  const loading =
    authenticated === null ||
    ((latestPanel.panel.loading || historyPanel.panel.loading) && !latest);

  return (
    <section
      id="tomorrow-forecast"
      aria-label="Tomorrow forecast"
      className="scroll-mt-20 space-y-2"
    >
      <SectionHeader
        title="Tomorrow forecast"
        actions={
          <span className="flex flex-wrap items-center gap-2">
            {latest && <CalibrationBadge track={latest.trackRecord} />}
            <StaleChip
              updatedAt={latestPanel.panel.updatedAt}
              warnAfterMs={65_000}
              staleAfterMs={90_000}
            />
            <Button
              variant="outline"
              busy={runningKind === "evening"}
              busyLabel="Running evening…"
              disabled={!authed || runningKind !== null}
              onClick={() => void runForecast("evening")}
            >
              <Play className="w-3.5 h-3.5" aria-hidden="true" />
              Run evening forecast
            </Button>
            <Button
              variant="outline"
              busy={runningKind === "morning"}
              busyLabel="Running morning…"
              disabled={!authed || runningKind !== null}
              onClick={() => void runForecast("morning")}
            >
              <Play className="w-3.5 h-3.5" aria-hidden="true" />
              Run morning forecast
            </Button>
          </span>
        }
      />

      <p className="text-data text-terminal-muted max-w-3xl">
        {EDUCATIONAL_NOTE} The evening version runs after the close, the
        morning version refreshes it before the open; both are scored against
        the actual session.
      </p>

      {runError && (
        <NoticeBanner
          tone="error"
          message={`Forecast run failed: ${runError} No new forecast was generated.`}
        />
      )}
      {runMessage && <NoticeBanner tone="success" message={runMessage} />}

      {loading ? (
        <SkeletonRows rows={5} />
      ) : latestPanel.panel.error && !latest ? (
        <PanelError
          message={`Tomorrow forecast unavailable: ${latestPanel.panel.error}`}
          onRetry={() => void refreshAll()}
        />
      ) : latest ? (
        <div
          className={`space-y-3 ${latestPanel.panel.error ? "opacity-60" : ""}`}
        >
          {latestPanel.panel.error && (
            <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
              <span>
                Refresh failed ({latestPanel.panel.error}) — showing last data
                from {formatIstTime(latestPanel.panel.updatedAt)}.
              </span>
              <Button variant="outline" onClick={() => void refreshAll()}>
                Retry
              </Button>
            </div>
          )}

          {!latest.forecast && versions.evening === null && versions.morning === null ? (
            <EmptyState
              icon={CalendarClock}
              title="No forecast yet"
              description={emptyForecastMessage(latest)}
            />
          ) : (
            <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
              <VersionCard
                kind="evening"
                forecast={versions.evening}
                targetDate={targetDate}
              />
              <VersionCard
                kind="morning"
                forecast={versions.morning}
                targetDate={targetDate}
              />
            </div>
          )}

          {featureForecast && (
            <div className="space-y-2">
              <SectionHeader
                title={`Feature snapshot — ${featureForecast.kind} forecast for ${formatSessionDate(featureForecast.targetDate)}`}
              />
              <FeatureSnapshotTable forecast={featureForecast} />
              <p className="text-data text-terminal-muted">
                Unavailable or stale features are shown as they are — they are
                never silently assumed neutral.
              </p>
            </div>
          )}

          <div className="space-y-2">
            <SectionHeader title="Scoring history" />
            {historyPanel.panel.loading && historyPanel.panel.data === null ? (
              <SkeletonRows rows={4} />
            ) : historyPanel.panel.error && historyPanel.panel.data === null ? (
              <PanelError
                message={`Scoring history unavailable: ${historyPanel.panel.error}`}
                onRetry={() => void historyPanel.refresh()}
              />
            ) : (
              <>
                {historyPanel.panel.error && (
                  <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
                    <span>
                      History refresh failed ({historyPanel.panel.error}) —
                      showing last data from{" "}
                      {formatIstTime(historyPanel.panel.updatedAt)}.
                    </span>
                    <Button
                      variant="outline"
                      onClick={() => void historyPanel.refresh()}
                    >
                      Retry
                    </Button>
                  </div>
                )}
                <ScoringHistoryTable history={history} />
              </>
            )}
          </div>

          <CalibrationSummary latest={latest} history={history} />
        </div>
      ) : null}
    </section>
  );
}
