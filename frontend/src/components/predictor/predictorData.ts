/**
 * Tomorrow Market Predictor data contracts + normalization.
 *
 * Fixed API contract (2026-12-24), base `/api/v1/predictor`:
 *   GET  /latest          -> { forecast, track_record, next_session_date,
 *                              market_open_today }
 *   GET  /history?limit=30 -> { items } newest first
 *   POST /run { kind }    -> Forecast
 *
 * Payloads are runtime-validated with zod (the dashboard money-path
 * convention in `@/lib/schemas`): a drifted field fails loudly as an
 * honest panel error instead of rendering as a fabricated probability.
 * Numeric fields may arrive as numbers or numeric strings (Decimal
 * serialization elsewhere in this API) and are normalized to numbers.
 * Probabilities are 0..1 on the wire. Unknown fields pass through, so
 * additive backend changes never break the UI.
 */

import { z } from "zod";
import { apiRequest } from "@/lib/api";
import { parseApiPayload } from "@/lib/schemas";

/* ------------------------------------------------------------------ types */

export type ForecastKind = "evening" | "morning";
export type DirectionKey = "up" | "flat" | "down";
export type FeatureStatus = "ok" | "unavailable" | "stale";

export interface ProbabilityTriple {
  up: number;
  flat: number;
  down: number;
}

export interface ForecastFeature {
  name: string;
  value: number | string | null;
  status: FeatureStatus;
  asOf: string | null;
}

export interface PredictorForecast {
  id: string;
  kind: ForecastKind;
  /** YYYY-MM-DD */
  targetDate: string;
  /** ISO timestamp */
  generatedAt: string;
  referenceClose: number | null;
  direction: ProbabilityTriple;
  range: { low: number; high: number; confidence: number };
  gap: ProbabilityTriple;
  regime: string;
  regimeProbabilities: Record<string, number> | null;
  drivers: string[];
  explanation: string | null;
  explanationSource: "nim" | "deterministic";
  modelVersion: string;
  calibrated: boolean;
  features: ForecastFeature[];
}

export interface ForecastScore {
  brierDirection: number;
  rangeHit: boolean;
  gapCorrect: boolean;
  brierGap: number;
  actual: {
    open: number;
    high: number;
    low: number;
    close: number;
    changePct: number;
    gapPct: number;
  };
}

export interface PredictorForecastWithScore extends PredictorForecast {
  score: ForecastScore | null;
}

export interface PredictorTrackRecord {
  scoredSessions: number;
  brierDirectionAvg: number | null;
  rangeHitRate: number | null;
  gapAccuracy: number | null;
  calibrated: boolean;
  calibrationThreshold: number;
}

export interface PredictorLatest {
  forecast: PredictorForecast | null;
  trackRecord: PredictorTrackRecord;
  nextSessionDate: string | null;
  marketOpenToday: boolean;
}

/* ------------------------------------------------------------ zod schemas */

const NUMERIC_STRING_RE = /^-?\d+(\.\d+)?([eE][+-]?\d+)?$/;

/** Number or numeric string on the wire, normalized to a finite number. */
const wireNumber = z
  .union([z.number().finite(), z.string().regex(NUMERIC_STRING_RE)])
  .transform((v) => Number(v));

/** Probability 0..1 (tiny float overshoot tolerated, then clamped). */
const wireProbability = wireNumber
  .refine((v) => v >= -1e-6 && v <= 1 + 1e-6, "expected a probability between 0 and 1")
  .transform((v) => Math.min(1, Math.max(0, v)));

const probabilityTripleSchema = z
  .object({
    up: wireProbability,
    flat: wireProbability,
    down: wireProbability,
  })
  .passthrough();

const featureSchema = z
  .object({
    name: z.string(),
    value: z.union([wireNumber, z.string()]).nullable(),
    status: z.enum(["ok", "unavailable", "stale"]),
    as_of: z.string().nullable(),
  })
  .passthrough();

export const PredictorForecastSchema = z
  .object({
    id: z.union([z.string(), z.number()]).transform((v) => String(v)),
    kind: z.enum(["evening", "morning"]),
    target_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/, "expected YYYY-MM-DD"),
    generated_at: z.string(),
    reference_close: wireNumber.nullable().optional(),
    direction: probabilityTripleSchema,
    range: z
      .object({
        low: wireNumber,
        high: wireNumber,
        confidence: wireProbability,
      })
      .passthrough(),
    gap: probabilityTripleSchema,
    regime: z.string(),
    regime_probabilities: z.record(z.string(), wireProbability).nullable(),
    drivers: z.array(z.string()),
    explanation: z.string().nullable(),
    explanation_source: z.enum(["nim", "deterministic"]),
    model_version: z.string(),
    calibrated: z.boolean(),
    features: z.array(featureSchema),
  })
  .passthrough();

const scoreSchema = z
  .object({
    brier_direction: wireNumber,
    range_hit: z.boolean(),
    gap_correct: z.boolean(),
    brier_gap: wireNumber,
    actual: z
      .object({
        open: wireNumber,
        high: wireNumber,
        low: wireNumber,
        close: wireNumber,
        change_pct: wireNumber,
        gap_pct: wireNumber,
      })
      .passthrough(),
  })
  .passthrough();

export const PredictorForecastWithScoreSchema = PredictorForecastSchema.extend({
  score: scoreSchema.nullable().optional(),
}).passthrough();

export const PredictorTrackRecordSchema = z
  .object({
    scored_sessions: wireNumber,
    brier_direction_avg: wireNumber.nullable(),
    range_hit_rate: wireProbability.nullable(),
    gap_accuracy: wireProbability.nullable(),
    calibrated: z.boolean(),
    calibration_threshold: wireNumber,
  })
  .passthrough();

export const PredictorLatestSchema = z
  .object({
    forecast: PredictorForecastSchema.nullable(),
    track_record: PredictorTrackRecordSchema,
    next_session_date: z
      .string()
      .regex(/^\d{4}-\d{2}-\d{2}$/, "expected YYYY-MM-DD")
      .nullable(),
    market_open_today: z.boolean(),
  })
  .passthrough();

export const PredictorHistorySchema = z
  .object({
    items: z.array(PredictorForecastWithScoreSchema),
  })
  .passthrough();

type WireForecast = z.infer<typeof PredictorForecastSchema>;
type WireForecastWithScore = z.infer<typeof PredictorForecastWithScoreSchema>;

/* ------------------------------------------------------------ normalization */

function normalizeForecast(raw: WireForecast): PredictorForecast {
  return {
    id: raw.id,
    kind: raw.kind,
    targetDate: raw.target_date,
    generatedAt: raw.generated_at,
    referenceClose: raw.reference_close ?? null,
    direction: raw.direction,
    range: raw.range,
    gap: raw.gap,
    regime: raw.regime,
    regimeProbabilities: raw.regime_probabilities,
    drivers: raw.drivers,
    explanation: raw.explanation,
    explanationSource: raw.explanation_source,
    modelVersion: raw.model_version,
    calibrated: raw.calibrated,
    features: raw.features.map((f) => ({
      name: f.name,
      value: f.value,
      status: f.status,
      asOf: f.as_of,
    })),
  };
}

function normalizeForecastWithScore(
  raw: WireForecastWithScore
): PredictorForecastWithScore {
  return {
    ...normalizeForecast(raw),
    score: raw.score
      ? {
          brierDirection: raw.score.brier_direction,
          rangeHit: raw.score.range_hit,
          gapCorrect: raw.score.gap_correct,
          brierGap: raw.score.brier_gap,
          actual: {
            open: raw.score.actual.open,
            high: raw.score.actual.high,
            low: raw.score.actual.low,
            close: raw.score.actual.close,
            changePct: raw.score.actual.change_pct,
            gapPct: raw.score.actual.gap_pct,
          },
        }
      : null,
  };
}

export function normalizePredictorLatest(value: unknown): PredictorLatest {
  const raw = parseApiPayload<z.infer<typeof PredictorLatestSchema>>(
    PredictorLatestSchema,
    value,
    "/predictor/latest"
  );
  return {
    forecast: raw.forecast ? normalizeForecast(raw.forecast) : null,
    trackRecord: {
      scoredSessions: raw.track_record.scored_sessions,
      brierDirectionAvg: raw.track_record.brier_direction_avg,
      rangeHitRate: raw.track_record.range_hit_rate,
      gapAccuracy: raw.track_record.gap_accuracy,
      calibrated: raw.track_record.calibrated,
      calibrationThreshold: raw.track_record.calibration_threshold,
    },
    nextSessionDate: raw.next_session_date,
    marketOpenToday: raw.market_open_today,
  };
}

export function normalizePredictorHistory(
  value: unknown
): PredictorForecastWithScore[] {
  const raw = parseApiPayload<z.infer<typeof PredictorHistorySchema>>(
    PredictorHistorySchema,
    value,
    "/predictor/history"
  );
  return raw.items.map(normalizeForecastWithScore);
}

export function normalizePredictorForecast(value: unknown): PredictorForecast {
  const raw = parseApiPayload<WireForecast>(
    PredictorForecastSchema,
    value,
    "/predictor/run"
  );
  return normalizeForecast(raw);
}

/* ------------------------------------------------------------------- fetch */

export async function fetchPredictorLatest(): Promise<PredictorLatest> {
  const data = await apiRequest<unknown>("/predictor/latest");
  return normalizePredictorLatest(data);
}

export async function fetchPredictorHistory(
  limit = 30
): Promise<PredictorForecastWithScore[]> {
  const qs = new URLSearchParams({ limit: String(limit) });
  const data = await apiRequest<unknown>(`/predictor/history?${qs.toString()}`);
  return normalizePredictorHistory(data);
}

export async function runPredictorForecast(
  kind: ForecastKind
): Promise<PredictorForecast> {
  const data = await apiRequest<unknown>("/predictor/run", {
    method: "POST",
    body: JSON.stringify({ kind }),
    // A forecast run reads features and may call NIM for the explanation;
    // give it more room than a plain read without hanging forever.
    timeoutMs: 120_000,
  });
  return normalizePredictorForecast(data);
}

/* ----------------------------------------------------------------- helpers */

export const DIRECTION_KEYS: DirectionKey[] = ["up", "flat", "down"];

export const DIRECTION_LABELS: Record<DirectionKey, string> = {
  up: "Up",
  flat: "Flat",
  down: "Down",
};

export const GAP_LABELS: Record<DirectionKey, string> = {
  up: "Gap up",
  flat: "Flat open",
  down: "Gap down",
};

/** Highest-probability bucket of a triple (ties resolve up → flat → down). */
export function topBucket(triple: ProbabilityTriple): {
  key: DirectionKey;
  probability: number;
} {
  let best: DirectionKey = "up";
  for (const key of DIRECTION_KEYS) {
    if (triple[key] > triple[best]) best = key;
  }
  return { key: best, probability: triple[best] };
}

/** "Mon 28 Dec 2026" for a YYYY-MM-DD session date; input echoed if invalid. */
export function formatSessionDate(isoDate: string | null | undefined): string {
  if (!isoDate) return "—";
  const ms = Date.parse(`${isoDate}T00:00:00Z`);
  if (!Number.isFinite(ms)) return isoDate;
  // Compose from parts: a single en-IN format inserts commas
  // ("Mon, 28 Dec, 2026"), which reads badly in forecast copy.
  const parts = new Intl.DateTimeFormat("en-IN", {
    timeZone: "UTC",
    weekday: "short",
    day: "numeric",
    month: "short",
    year: "numeric",
  }).formatToParts(new Date(ms));
  const part = (type: string) =>
    parts.find((p) => p.type === type)?.value ?? "";
  return `${part("weekday")} ${part("day")} ${part("month")} ${part("year")}`;
}

/** "Uncalibrated — 12/60 sessions scored" until the threshold is met. */
export function calibrationLabel(track: PredictorTrackRecord): string {
  if (track.calibrated) {
    return `Calibrated — ${track.scoredSessions} sessions scored`;
  }
  return `Uncalibrated — ${track.scoredSessions}/${track.calibrationThreshold} sessions scored`;
}

/** 0..100 progress toward the calibration threshold. */
export function calibrationProgressPct(track: PredictorTrackRecord): number {
  if (track.calibrationThreshold <= 0) return 100;
  return Math.min(
    100,
    Math.max(0, (track.scoredSessions / track.calibrationThreshold) * 100)
  );
}

/**
 * Honest empty-state copy when no forecast exists yet, derived only from
 * the API fields — never a hardcoded date.
 */
export function emptyForecastMessage(latest: PredictorLatest): string {
  const next = latest.nextSessionDate
    ? `next session ${formatSessionDate(latest.nextSessionDate)}`
    : "next session date unavailable";
  if (latest.marketOpenToday) {
    return `No forecast yet. The first forecast runs after today's close; ${next}.`;
  }
  return `No forecast yet. The evening forecast runs after the close before the next session; ${next}.`;
}

/**
 * Both versions (evening + morning) for one target date, merged from the
 * latest forecast and history (history is newest first; latest wins on
 * duplicate kind so a just-run forecast shows immediately).
 */
export function versionsForTargetDate(
  latest: PredictorLatest | null,
  history: PredictorForecastWithScore[],
  targetDate: string | null
): { evening: PredictorForecast | null; morning: PredictorForecast | null } {
  const out: { evening: PredictorForecast | null; morning: PredictorForecast | null } = {
    evening: null,
    morning: null,
  };
  if (!targetDate) return out;
  for (const item of history) {
    if (item.targetDate === targetDate && out[item.kind] === null) {
      out[item.kind] = item;
    }
  }
  const forecast = latest?.forecast;
  if (forecast && forecast.targetDate === targetDate) {
    out[forecast.kind] = forecast;
  }
  return out;
}

/** Target date the Regime Lab section should headline. */
export function headlineTargetDate(
  latest: PredictorLatest | null,
  history: PredictorForecastWithScore[]
): string | null {
  return (
    latest?.forecast?.targetDate ??
    latest?.nextSessionDate ??
    history[0]?.targetDate ??
    null
  );
}

export interface CalibrationBin {
  label: string;
  /** Forecasts whose top gap probability fell in this bin. */
  n: number;
  /** Mean stated top-gap probability in the bin (0..1). */
  meanStated: number | null;
  /** Fraction of those forecasts whose gap call was correct (0..1). */
  observedRate: number | null;
}

const CALIBRATION_BIN_EDGES: Array<[number, number]> = [
  [0, 0.4],
  [0.4, 0.5],
  [0.5, 0.6],
  [0.6, 0.8],
  [0.8, 1.000001],
];

/**
 * Gap-call reliability bins: stated top-gap probability vs how often the
 * gap call was actually correct. This is the one calibration curve the
 * contract supports directly (`gap_correct` is a scored boolean); the
 * direction classes have no actual-class field, so no direction curve is
 * fabricated from change_pct sign alone.
 */
export function gapCalibrationBins(
  history: PredictorForecastWithScore[]
): CalibrationBin[] {
  const scored = history.filter((item) => item.score !== null);
  return CALIBRATION_BIN_EDGES.map(([lo, hi]) => {
    const inBin = scored.filter((item) => {
      const p = topBucket(item.gap).probability;
      return p >= lo && p < hi;
    });
    const label =
      hi > 1
        ? `${Math.round(lo * 100)}–100%`
        : `${Math.round(lo * 100)}–${Math.round(hi * 100)}%`;
    if (inBin.length === 0) {
      return { label, n: 0, meanStated: null, observedRate: null };
    }
    const meanStated =
      inBin.reduce((acc, item) => acc + topBucket(item.gap).probability, 0) /
      inBin.length;
    const observedRate =
      inBin.filter((item) => item.score?.gapCorrect).length / inBin.length;
    return { label, n: inBin.length, meanStated, observedRate };
  });
}
