"use client";

/**
 * Dashboard "Tomorrow's Market" card (no new page — Sagar, 2026-12-24).
 * Self-fetching like the other dashboard panels; signed-out, loading,
 * error and no-forecast-yet states are all honest, matching the
 * neighbouring dashboard cards.
 */

import React from "react";
import Link from "next/link";
import { ArrowRight, CalendarClock, LogIn } from "lucide-react";
import { EmptyState } from "@/components/common/TerminalUI";
import {
  Button,
  PanelError,
  SectionHeader,
  SkeletonRows,
  StaleChip,
} from "@/components/common/ui";
import { formatIstTime } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import {
  emptyForecastMessage,
  fetchPredictorLatest,
  formatSessionDate,
  type PredictorLatest,
} from "./predictorData";
import {
  CalibrationBadge,
  EDUCATIONAL_NOTE,
  ForecastSummary,
  TrackRecordStats,
  usePredictorPanel,
} from "./PredictorUI";

export function TomorrowMarketCard({
  authenticated,
}: {
  /** null while the dashboard is still resolving the session. */
  authenticated: boolean | null;
}) {
  const authed = authenticated === true;
  const { panel, refresh } = usePredictorPanel<PredictorLatest>(
    fetchPredictorLatest,
    authed
  );
  // Slow-panel cadence, same as the dashboard's other reference panels.
  usePolling(refresh, 60_000, {
    enabled: authenticated !== null,
    runImmediately: true,
  });

  const latest = panel.data;

  return (
    <section aria-label="Tomorrow's market forecast" className="space-y-2">
      <SectionHeader
        title="Tomorrow's Market"
        actions={
          <span className="flex flex-wrap items-center gap-2">
            {latest && <CalibrationBadge track={latest.trackRecord} />}
            <StaleChip updatedAt={panel.updatedAt} />
            <Link
              href="/regime-lab#tomorrow-forecast"
              className="inline-flex min-h-[40px] items-center gap-1.5 px-3 py-2 rounded-md border border-terminal-border bg-terminal-panel hover:bg-terminal-surface text-xs font-semibold text-terminal-text transition-colors shadow-panel"
            >
              Full forecast in Regime Lab
              <ArrowRight className="w-3 h-3 text-terminal-muted" aria-hidden="true" />
            </Link>
          </span>
        }
      />

      {authenticated === false ? (
        <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
          <p className="text-xs text-terminal-secondary max-w-xl">
            Sign in to view tomorrow&apos;s market forecast. No forecast is shown
            while signed out.
          </p>
          <Link
            href="/login?next=/dashboard"
            className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel px-4 py-2 text-xs font-semibold text-terminal-text hover:bg-terminal-surface transition-colors"
          >
            <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
            Sign in to view forecast
          </Link>
        </div>
      ) : authenticated === null || (panel.loading && !latest) ? (
        <SkeletonRows rows={4} />
      ) : panel.error && !latest ? (
        <PanelError
          message={`Tomorrow's market forecast unavailable: ${panel.error}`}
          onRetry={() => void refresh()}
        />
      ) : latest ? (
        <div
          className={`terminal-card p-4 space-y-3 ${panel.error ? "opacity-60" : ""}`}
        >
          {panel.error && (
            <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
              <span>
                Refresh failed ({panel.error}) — showing last forecast data from{" "}
                {formatIstTime(panel.updatedAt)}.
              </span>
              <Button variant="outline" onClick={() => void refresh()}>
                Retry
              </Button>
            </div>
          )}

          {latest.forecast ? (
            <ForecastSummary forecast={latest.forecast} />
          ) : (
            <EmptyState
              icon={CalendarClock}
              title="No forecast yet"
              description={emptyForecastMessage(latest)}
            />
          )}

          <div className="border-t border-terminal-border pt-3 space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-data font-medium text-terminal-muted">
                Track record
                {latest.nextSessionDate
                  ? ` · next session ${formatSessionDate(latest.nextSessionDate)}`
                  : ""}
              </span>
              <CalibrationBadge track={latest.trackRecord} />
            </div>
            <TrackRecordStats track={latest.trackRecord} />
          </div>

          <p className="text-data text-terminal-muted">{EDUCATIONAL_NOTE}</p>
        </div>
      ) : null}
    </section>
  );
}
