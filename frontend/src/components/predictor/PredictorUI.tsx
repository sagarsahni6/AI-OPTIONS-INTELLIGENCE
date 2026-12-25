"use client";

/**
 * Shared Tomorrow Market Predictor presentation primitives.
 *
 * Probabilities and ranges only — nothing here renders a point target as
 * certainty. Semantic tones only (profit/loss/terminal), matching the
 * Regime Lab probability bars; colour is never the only signal, every
 * bar carries its label and percentage.
 */

import React from "react";
import { StatusPill, type PillTone } from "@/components/common/ui";
import { bucketLabel } from "@/components/tools/regimeData";
import { formatIstDateTime, formatNumber } from "@/lib/format";
import {
  DIRECTION_KEYS,
  DIRECTION_LABELS,
  GAP_LABELS,
  calibrationLabel,
  formatSessionDate,
  topBucket,
  type DirectionKey,
  type PredictorForecast,
  type PredictorTrackRecord,
  type ProbabilityTriple,
} from "./predictorData";

export function pct(probability: number, decimals = 0): string {
  return `${formatNumber(probability * 100, decimals)}%`;
}

const BUCKET_BAR: Record<DirectionKey, string> = {
  up: "bg-profit-solid",
  flat: "bg-terminal-muted",
  down: "bg-loss-solid",
};

const REGIME_PILL: Record<string, PillTone> = {
  TREND_UP: "profit",
  TREND_DOWN: "loss",
  RANGE: "neutral",
  HIGH_VOL: "warn",
  EVENT: "warn",
  INSUFFICIENT_DATA: "warn",
};

export function RegimeBadge({ regime }: { regime: string }) {
  return (
    <StatusPill tone={REGIME_PILL[regime] ?? "neutral"}>
      Regime: {bucketLabel(regime)}
    </StatusPill>
  );
}

/** "Uncalibrated — N/60 sessions scored" until the threshold is met. */
export function CalibrationBadge({ track }: { track: PredictorTrackRecord }) {
  return (
    <StatusPill tone={track.calibrated ? "profit" : "warn"}>
      {calibrationLabel(track)}
    </StatusPill>
  );
}

/** Up/flat/down (or gap) probability bars with accessible labels. */
export function ProbabilityBars({
  title,
  triple,
  labels,
}: {
  title: string;
  triple: ProbabilityTriple;
  labels: Record<DirectionKey, string>;
}) {
  const top = topBucket(triple);
  return (
    <div className="space-y-2">
      <div className="text-data font-medium text-terminal-muted">{title}</div>
      <div className="space-y-1.5" role="list" aria-label={title}>
        {DIRECTION_KEYS.map((key) => (
          <div key={key} role="listitem" className="flex items-center gap-2">
            <span className="w-20 shrink-0 text-xs font-medium text-terminal-text">
              {labels[key]}
            </span>
            <div
              className="h-4 flex-1 overflow-hidden rounded bg-terminal-surface"
              role="img"
              aria-label={`${labels[key]} probability ${pct(triple[key], 1)}`}
            >
              <div
                className={`h-full ${BUCKET_BAR[key]} ${key === top.key ? "" : "opacity-60"}`}
                style={{ width: `${Math.max(1, triple[key] * 100)}%` }}
              />
            </div>
            <span className="w-14 shrink-0 text-right text-xs tabular-nums text-terminal-text">
              {pct(triple[key], 1)}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}

/**
 * Expected range band: low—reference close—high, with the stated
 * confidence. The reference marker is clamped into the band for display
 * and called out when it actually sits outside it.
 */
export function RangeBand({ forecast }: { forecast: PredictorForecast }) {
  const { low, high, confidence } = forecast.range;
  const reference = forecast.referenceClose;
  const width = high - low;
  const referencePct =
    reference !== null && width > 0
      ? Math.min(100, Math.max(0, ((reference - low) / width) * 100))
      : null;
  const referenceOutside =
    reference !== null && (reference < low || reference > high);
  return (
    <div className="space-y-2">
      <div className="text-data font-medium text-terminal-muted">
        Expected range ({pct(confidence)} band)
      </div>
      <div
        className="relative h-4 rounded bg-terminal-surface"
        role="img"
        aria-label={`Expected range ${formatNumber(low, 2)} to ${formatNumber(high, 2)} at ${pct(confidence)} confidence${
          reference !== null
            ? `, reference close ${formatNumber(reference, 2)}`
            : ", reference close unavailable"
        }`}
      >
        <div className="absolute inset-y-0 left-0 right-0 rounded bg-info-solid/40" />
        {referencePct !== null && (
          <div
            className="absolute inset-y-0 w-0.5 bg-terminal-text"
            style={{ left: `${referencePct}%` }}
            aria-hidden="true"
          />
        )}
      </div>
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 text-xs tabular-nums">
        <span className="text-terminal-text">
          {formatNumber(low, 2)} – {formatNumber(high, 2)}
        </span>
        <span className="text-terminal-muted">
          width {formatNumber(width, 2)} pts
          {reference !== null && reference !== 0
            ? ` (${formatNumber((width / Math.abs(reference)) * 100, 2)}% of reference)`
            : ""}
        </span>
      </div>
      <p className="text-data text-terminal-muted">
        {reference === null ? (
          <span className="font-semibold text-warn">
            Reference close unavailable
          </span>
        ) : (
          <>
            Reference close {formatNumber(reference, 2)}
            {referenceOutside
              ? " — outside the band (marker clamped to the edge)"
              : " (marker)"}
            . A {pct(confidence)} band is expected to miss about{" "}
            {pct(1 - confidence)} of sessions.
          </>
        )}
      </p>
    </div>
  );
}

/** One-line gap call: most likely bucket + its probability, never certain. */
export function GapCall({ forecast }: { forecast: PredictorForecast }) {
  const top = topBucket(forecast.gap);
  return (
    <p className="text-xs text-terminal-secondary">
      Gap call:{" "}
      <span className="font-semibold text-terminal-text">
        {GAP_LABELS[top.key]} most likely ({pct(top.probability, 1)})
      </span>{" "}
      · gap up {pct(forecast.gap.up, 1)} / flat {pct(forecast.gap.flat, 1)} /
      gap down {pct(forecast.gap.down, 1)}
    </p>
  );
}

function MiniStat({
  label,
  value,
}: {
  label: string;
  value: React.ReactNode;
}) {
  return (
    <div className="min-w-0">
      <div className="text-data font-medium text-terminal-muted">{label}</div>
      <div className="mt-0.5 text-sm font-semibold tabular-nums text-terminal-text">
        {value}
      </div>
    </div>
  );
}

/** Track-record mini-stats; null metrics render "Unavailable", never 0. */
export function TrackRecordStats({ track }: { track: PredictorTrackRecord }) {
  const unavailable = <span className="font-semibold text-warn">Unavailable</span>;
  return (
    <div
      className="grid grid-cols-2 gap-3 sm:grid-cols-4"
      aria-label="Forecast track record"
    >
      <MiniStat
        label="Scored sessions"
        value={formatNumber(track.scoredSessions, 0)}
      />
      <MiniStat
        label="Brier (direction, avg)"
        value={
          track.brierDirectionAvg === null
            ? unavailable
            : formatNumber(track.brierDirectionAvg, 3)
        }
      />
      <MiniStat
        label="Range hit-rate"
        value={
          track.rangeHitRate === null ? unavailable : pct(track.rangeHitRate, 1)
        }
      />
      <MiniStat
        label="Gap accuracy"
        value={
          track.gapAccuracy === null ? unavailable : pct(track.gapAccuracy, 1)
        }
      />
    </div>
  );
}

/** Top drivers list (capped), honest when the model reported none. */
export function DriversList({
  drivers,
  max = 4,
}: {
  drivers: string[];
  max?: number;
}) {
  if (drivers.length === 0) {
    return (
      <p className="text-xs text-terminal-muted">
        No drivers reported for this forecast.
      </p>
    );
  }
  return (
    <ul className="list-disc space-y-1 pl-4 text-xs text-terminal-secondary">
      {drivers.slice(0, max).map((driver, i) => (
        <li key={`${driver}-${i}`}>{driver}</li>
      ))}
    </ul>
  );
}

/** Meta line: target date, kind, generated-at, model + explanation source. */
export function ForecastMeta({ forecast }: { forecast: PredictorForecast }) {
  return (
    <p className="text-data text-terminal-muted">
      Target {formatSessionDate(forecast.targetDate)} · {forecast.kind}{" "}
      forecast generated {formatIstDateTime(forecast.generatedAt)} · model{" "}
      {forecast.modelVersion} · explanation:{" "}
      {forecast.explanationSource === "nim" ? "NIM" : "deterministic"}
    </p>
  );
}

export const EDUCATIONAL_NOTE =
  "Educational, probabilistic forecast — probabilities and ranges only, not a point target, not certainty, and not trading advice. Verify on your broker before acting.";

/**
 * Core forecast summary shared by the dashboard card and the Regime Lab
 * version cards. `detailed` adds the explanation text.
 */
export function ForecastSummary({
  forecast,
  detailed = false,
}: {
  forecast: PredictorForecast;
  detailed?: boolean;
}) {
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <RegimeBadge regime={forecast.regime} />
        <StatusPill tone={forecast.calibrated ? "profit" : "warn"}>
          {forecast.calibrated ? "Calibrated" : "Uncalibrated"}
        </StatusPill>
        <StatusPill tone="neutral">
          {forecast.kind === "evening" ? "Evening" : "Morning"} forecast
        </StatusPill>
      </div>
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <ProbabilityBars
          title="Direction probabilities"
          triple={forecast.direction}
          labels={DIRECTION_LABELS}
        />
        <div className="space-y-3">
          <RangeBand forecast={forecast} />
          <GapCall forecast={forecast} />
        </div>
      </div>
      <div className="space-y-1.5">
        <div className="text-data font-medium text-terminal-muted">
          Top drivers
        </div>
        <DriversList drivers={forecast.drivers} max={detailed ? 8 : 4} />
      </div>
      {detailed &&
        (forecast.explanation ? (
          <p className="text-xs text-terminal-secondary">{forecast.explanation}</p>
        ) : (
          <p className="text-xs text-terminal-muted">
            No explanation text for this forecast.
          </p>
        ))}
      {detailed && forecast.regimeProbabilities && (
        <p className="text-data text-terminal-muted">
          Regime probabilities:{" "}
          {Object.entries(forecast.regimeProbabilities)
            .sort((a, b) => b[1] - a[1])
            .map(([bucket, prob]) => `${bucketLabel(bucket)} ${pct(prob, 1)}`)
            .join(" · ")}
        </p>
      )}
      <ForecastMeta forecast={forecast} />
    </div>
  );
}

/* ------------------------------------------------------------- panel state */

/**
 * Per-panel fetch state, mirroring the dashboard/regime-lab usePanel:
 * last good data is kept (dimmed by callers) when a refresh fails, and a
 * superseded refresh never overwrites a newer one.
 */
export interface PredictorPanel<T> {
  data: T | null;
  error: string | null;
  updatedAt: number | null;
  loading: boolean;
}

export function usePredictorPanel<T>(fetcher: () => Promise<T>, enabled: boolean) {
  const [panel, setPanel] = React.useState<PredictorPanel<T>>({
    data: null,
    error: null,
    updatedAt: null,
    loading: true,
  });
  const fetcherRef = React.useRef(fetcher);
  fetcherRef.current = fetcher;
  const seqRef = React.useRef(0);
  const refresh = React.useCallback(async () => {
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
