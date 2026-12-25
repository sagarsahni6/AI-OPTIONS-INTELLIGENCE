import { describe, expect, it } from "vitest";
import {
  calibrationLabel,
  calibrationProgressPct,
  emptyForecastMessage,
  formatSessionDate,
  gapCalibrationBins,
  headlineTargetDate,
  normalizePredictorForecast,
  normalizePredictorHistory,
  normalizePredictorLatest,
  topBucket,
  versionsForTargetDate,
} from "../predictorData";
import {
  forecast,
  latestEmpty,
  latestWithForecast,
  scoredHistory,
  wireForecast,
  wireLatestEmpty,
  wireLatestWithForecast,
} from "./predictorFixtures";

describe("normalizePredictorLatest", () => {
  it("maps the fixed contract to camelCase with numeric normalization", () => {
    const latest = normalizePredictorLatest(wireLatestWithForecast);
    expect(latest.forecast?.targetDate).toBe("2026-12-28");
    expect(latest.forecast?.direction).toEqual({ up: 0.46, flat: 0.32, down: 0.22 });
    expect(latest.forecast?.range).toEqual({ low: 25080, high: 25660, confidence: 0.8 });
    expect(latest.forecast?.features[1]).toEqual({
      name: "fii_flow_cr",
      value: null,
      status: "unavailable",
      asOf: null,
    });
    // Numeric-string feature values normalize to numbers.
    expect(latest.forecast?.features[2].value).toBe(62);
    expect(latest.trackRecord).toEqual({
      scoredSessions: 12,
      brierDirectionAvg: 0.58,
      rangeHitRate: 0.75,
      gapAccuracy: 0.5,
      calibrated: false,
      calibrationThreshold: 60,
    });
    expect(latest.nextSessionDate).toBe("2026-12-28");
    expect(latest.marketOpenToday).toBe(false);
  });

  it("keeps a null forecast and null track-record metrics null", () => {
    const latest = normalizePredictorLatest(wireLatestEmpty);
    expect(latest.forecast).toBeNull();
    expect(latest.trackRecord.brierDirectionAvg).toBeNull();
    expect(latest.trackRecord.rangeHitRate).toBeNull();
    expect(latest.trackRecord.gapAccuracy).toBeNull();
  });

  it("rejects drifted payloads instead of fabricating probabilities", () => {
    expect(() =>
      normalizePredictorLatest({
        ...wireLatestWithForecast,
        forecast: { ...wireForecast, direction: { up: 1.4, flat: 0.3, down: 0.2 } },
      })
    ).toThrow(/unexpected format/);
    expect(() =>
      normalizePredictorLatest({ forecast: null, track_record: null })
    ).toThrow(/unexpected format/);
  });

  it("accepts numeric-string money/probability fields (Decimal wire style)", () => {
    const latest = normalizePredictorLatest({
      ...wireLatestWithForecast,
      forecast: {
        ...wireForecast,
        reference_close: "25373.45",
        direction: { up: "0.46", flat: "0.32", down: "0.22" },
      },
    });
    expect(latest.forecast?.referenceClose).toBe(25373.45);
    expect(latest.forecast?.direction.up).toBe(0.46);
  });
});

describe("normalizePredictorHistory / forecast", () => {
  it("maps scored and unscored items", () => {
    const items = normalizePredictorHistory({
      items: [
        { ...wireForecast, id: "fc-1", score: null },
        {
          ...wireForecast,
          id: 7,
          target_date: "2026-12-24",
          score: {
            brier_direction: 0.61,
            range_hit: true,
            gap_correct: false,
            brier_gap: 0.72,
            actual: {
              open: 25410,
              high: 25520,
              low: 25290,
              close: 25373.45,
              change_pct: 0.18,
              gap_pct: 0.32,
            },
          },
        },
      ],
    });
    expect(items[0].score).toBeNull();
    expect(items[1].id).toBe("7");
    expect(items[1].score?.rangeHit).toBe(true);
    expect(items[1].score?.actual.changePct).toBe(0.18);
  });

  it("normalizes a POST /run forecast response", () => {
    const run = normalizePredictorForecast({ ...wireForecast, kind: "morning" });
    expect(run.kind).toBe("morning");
    expect(run.calibrated).toBe(false);
  });
});

describe("predictor helpers", () => {
  it("formats session dates without timezone shift", () => {
    expect(formatSessionDate("2026-12-28")).toBe("Mon 28 Dec 2026");
    expect(formatSessionDate(null)).toBe("—");
  });

  it("labels uncalibrated progress against the threshold", () => {
    expect(calibrationLabel(latestWithForecast.trackRecord)).toBe(
      "Uncalibrated — 12/60 sessions scored"
    );
    expect(calibrationProgressPct(latestWithForecast.trackRecord)).toBe(20);
    expect(
      calibrationLabel({ ...latestWithForecast.trackRecord, calibrated: true, scoredSessions: 64 })
    ).toBe("Calibrated — 64 sessions scored");
  });

  it("derives the empty-state message from API fields only", () => {
    expect(emptyForecastMessage(latestEmpty)).toBe(
      "No forecast yet. The first forecast runs after today's close; next session Mon 28 Dec 2026."
    );
    expect(
      emptyForecastMessage({ ...latestEmpty, marketOpenToday: false, nextSessionDate: null })
    ).toContain("next session date unavailable");
  });

  it("picks the top bucket with deterministic ties", () => {
    expect(topBucket({ up: 0.46, flat: 0.32, down: 0.22 })).toEqual({
      key: "up",
      probability: 0.46,
    });
    expect(topBucket({ up: 0.34, flat: 0.34, down: 0.32 }).key).toBe("up");
  });

  it("merges evening/morning versions for the headline target date", () => {
    const morning = { ...forecast, id: "fc-2", kind: "morning" as const };
    const history = [{ ...morning, score: null }, ...scoredHistory];
    expect(headlineTargetDate(latestWithForecast, history)).toBe("2026-12-28");
    const versions = versionsForTargetDate(latestWithForecast, history, "2026-12-28");
    expect(versions.evening?.id).toBe("fc-1");
    expect(versions.morning?.id).toBe("fc-2");
    expect(versionsForTargetDate(null, [], null)).toEqual({
      evening: null,
      morning: null,
    });
  });

  it("bins gap-call reliability from scored history only", () => {
    const bins = gapCalibrationBins(scoredHistory);
    // One scored item, top gap prob 0.41 -> 40-50% bin, gap_correct false.
    const bin = bins.find((b) => b.label === "40–50%");
    expect(bin).toEqual({ label: "40–50%", n: 1, meanStated: 0.41, observedRate: 0 });
    expect(bins.filter((b) => b.n === 0).every((b) => b.observedRate === null)).toBe(true);
  });
});
