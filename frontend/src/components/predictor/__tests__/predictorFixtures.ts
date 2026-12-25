import type {
  PredictorForecast,
  PredictorForecastWithScore,
  PredictorLatest,
} from "../predictorData";

/** Wire-format forecast exactly as the fixed contract specifies. */
export const wireForecast = {
  id: "fc-1",
  kind: "evening",
  target_date: "2026-12-28",
  generated_at: "2026-12-24T10:15:00Z",
  reference_close: 25373.45,
  direction: { up: 0.46, flat: 0.32, down: 0.22 },
  range: { low: 25080, high: 25660, confidence: 0.8 },
  gap: { up: 0.41, flat: 0.38, down: 0.21 },
  regime: "TREND_UP",
  regime_probabilities: { TREND_UP: 0.55, RANGE: 0.25, TREND_DOWN: 0.1, HIGH_VOL: 0.06, EVENT: 0.04 },
  drivers: ["ADX rising with +DI above -DI", "India VIX below its 20-day median"],
  explanation: "Trend inputs lean up, but the band stays wide.",
  explanation_source: "deterministic",
  model_version: "predictor-v1",
  calibrated: false,
  features: [
    { name: "adx_14", value: 28.4, status: "ok", as_of: "2026-12-24T10:00:00Z" },
    { name: "fii_flow_cr", value: null, status: "unavailable", as_of: null },
    { name: "iv_percentile", value: "62", status: "stale", as_of: "2026-12-23T10:00:00Z" },
  ],
};

export const wireLatestWithForecast = {
  forecast: wireForecast,
  track_record: {
    scored_sessions: 12,
    brier_direction_avg: 0.58,
    range_hit_rate: 0.75,
    gap_accuracy: 0.5,
    calibrated: false,
    calibration_threshold: 60,
  },
  next_session_date: "2026-12-28",
  market_open_today: false,
};

export const wireLatestEmpty = {
  forecast: null,
  track_record: {
    scored_sessions: 0,
    brier_direction_avg: null,
    range_hit_rate: null,
    gap_accuracy: null,
    calibrated: false,
    calibration_threshold: 60,
  },
  next_session_date: "2026-12-28",
  market_open_today: true,
};

export const forecast: PredictorForecast = {
  id: "fc-1",
  kind: "evening",
  targetDate: "2026-12-28",
  generatedAt: "2026-12-24T10:15:00Z",
  referenceClose: 25373.45,
  direction: { up: 0.46, flat: 0.32, down: 0.22 },
  range: { low: 25080, high: 25660, confidence: 0.8 },
  gap: { up: 0.41, flat: 0.38, down: 0.21 },
  regime: "TREND_UP",
  regimeProbabilities: { TREND_UP: 0.55, RANGE: 0.25 },
  drivers: ["ADX rising with +DI above -DI", "India VIX below its 20-day median"],
  explanation: "Trend inputs lean up, but the band stays wide.",
  explanationSource: "deterministic",
  modelVersion: "predictor-v1",
  calibrated: false,
  features: [
    { name: "adx_14", value: 28.4, status: "ok", asOf: "2026-12-24T10:00:00Z" },
    { name: "fii_flow_cr", value: null, status: "unavailable", asOf: null },
    { name: "iv_percentile", value: 62, status: "stale", asOf: "2026-12-23T10:00:00Z" },
  ],
};

export const latestWithForecast: PredictorLatest = {
  forecast,
  trackRecord: {
    scoredSessions: 12,
    brierDirectionAvg: 0.58,
    rangeHitRate: 0.75,
    gapAccuracy: 0.5,
    calibrated: false,
    calibrationThreshold: 60,
  },
  nextSessionDate: "2026-12-28",
  marketOpenToday: false,
};

export const latestEmpty: PredictorLatest = {
  forecast: null,
  trackRecord: {
    scoredSessions: 0,
    brierDirectionAvg: null,
    rangeHitRate: null,
    gapAccuracy: null,
    calibrated: false,
    calibrationThreshold: 60,
  },
  nextSessionDate: "2026-12-28",
  marketOpenToday: true,
};

export const scoredHistory: PredictorForecastWithScore[] = [
  { ...forecast, id: "fc-1", score: null },
  {
    ...forecast,
    id: "fc-0",
    targetDate: "2026-12-24",
    generatedAt: "2026-12-23T10:15:00Z",
    score: {
      brierDirection: 0.61,
      rangeHit: true,
      gapCorrect: false,
      brierGap: 0.72,
      actual: {
        open: 25410,
        high: 25520,
        low: 25290,
        close: 25373.45,
        changePct: 0.18,
        gapPct: 0.32,
      },
    },
  },
];
