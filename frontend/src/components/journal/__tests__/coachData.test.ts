import { describe, expect, it } from "vitest";
import {
  formatR,
  normalizeTradeReview,
  normalizeWeeklyCoach,
  ruleLabel,
  tagLabel,
} from "../coachData";

const degradedReview = {
  id: "rev-1",
  journal_id: "journal-1",
  user_id: "user-1",
  status: "DEGRADED",
  tags: ["OVERSIZED", "CHASED_ENTRY"],
  tags_known: true,
  narrative: null,
  observations: [],
  next_action: "Cut size to plan: actual risk ₹600.00 exceeded planned ₹500.00.",
  grounding_status: "NOT_CHECKED",
  model_id: null,
  prompt_version: "coach-v1",
  generated_at: "2026-12-19T10:00:00Z",
  cached: false,
  metrics: {
    facts: {
      is_basket: false,
      leg_count: 1,
      side: "BUY",
      entry_price: "102.0000",
      exit_price: "90.0000",
      quantity: 50,
      planned_entry: "100.0000",
      planned_risk_inr: "500.00",
      planned_rr: "3.0000",
      entry_deviation_pct: "2.0000",
      mfe_r: "0.6667",
      mfe_unavailable_reason: null,
      mae_unavailable_reason: "MAE (maximum adverse excursion) is not recorded by the platform.",
      slippage_vs_mid_inr: "5.00",
      slippage_approx: true,
      charges_inr: "40.00",
      cost_total_inr: "45.00",
      net_pnl_inr: "-640.00",
      r_multiple: "-1.2800",
      market_regime: "BULLISH_TREND",
      eligible_regimes: ["BULLISH_TREND"],
      match_quality: "EXACT_BASKET",
      legs: [],
    },
    rules: [
      { rule: "ENTRY_WITHIN_PLAN", status: "FAIL", detail: "chased", evidence: {} },
      { rule: "STOP_RESPECTED", status: "PASS", detail: "stop fired", evidence: {} },
      { rule: "TARGET_DISCIPLINE", status: "SOMETHING_ELSE", detail: "?", evidence: {} },
    ],
    logical_trade: {},
    data_gaps: ["MAE (maximum adverse excursion) is not recorded by the platform."],
    match_quality: "EXACT_BASKET",
    grounding: {},
  },
};

describe("normalizeTradeReview", () => {
  it("normalizes a degraded deterministic review", () => {
    const review = normalizeTradeReview(degradedReview);
    expect(review).not.toBeNull();
    expect(review?.degraded).toBe(true);
    expect(review?.narrative).toBeNull();
    expect(review?.tags).toEqual(["OVERSIZED", "CHASED_ENTRY"]);
    expect(review?.facts.entryPrice).toBe(102);
    expect(review?.facts.rMultiple).toBe(-1.28);
    expect(review?.facts.entryDeviationPct).toBe(2);
    expect(review?.facts.slippageApprox).toBe(true);
    expect(review?.rules[0].label).toBe("Entry within plan");
    expect(review?.rules[0].status).toBe("FAIL");
    // Unknown backend statuses collapse to UNKNOWN, never PASS.
    expect(review?.rules[2].status).toBe("UNKNOWN");
    expect(review?.dataGaps).toHaveLength(1);
  });

  it("unwraps the { review: null } cached-miss envelope", () => {
    expect(normalizeTradeReview({ review: null })).toBeNull();
    expect(normalizeTradeReview(null)).toBeNull();
    expect(normalizeTradeReview({})).toBeNull();
  });

  it("keeps missing facts null instead of fabricating defaults", () => {
    const review = normalizeTradeReview({
      ...degradedReview,
      status: "COMPLETED",
      narrative: "Clean trade.",
      metrics: { facts: {}, rules: [], data_gaps: [] },
    });
    expect(review?.degraded).toBe(false);
    expect(review?.facts.entryPrice).toBeNull();
    expect(review?.facts.rMultiple).toBeNull();
    expect(review?.facts.mfeR).toBeNull();
    expect(review?.rules).toEqual([]);
  });
});

describe("normalizeWeeklyCoach", () => {
  it("normalizes habits, setups and trend", () => {
    const weekly = normalizeWeeklyCoach({
      days: 28,
      headline: {
        trades_reviewed: 3,
        overall_pass_rate: 0.7143,
        net_pnl_inr: "-640.00",
        total_r: "-1.2800",
      },
      costliest_habits: [
        {
          tag: "CHASED_ENTRY",
          trades: 1,
          total_r: "-1.2800",
          total_pnl_inr: "-640.00",
          avoidable_cost_inr: "640.00",
        },
      ],
      per_setup: [
        {
          strategy_code: "LONG_CALL_MOMENTUM",
          n: 1,
          win_rate: 0,
          expectancy_inr: "-640.00",
          avg_r: "-1.2800",
        },
      ],
      adherence_trend: [
        { week_start: "2026-12-14", trades: 1, pass_rate: 0.7143 },
        { week_start: "2026-12-07", trades: 2, pass_rate: null },
      ],
    });
    expect(weekly.tradesReviewed).toBe(3);
    expect(weekly.overallPassRate).toBeCloseTo(0.7143);
    expect(weekly.habits[0].label).toBe("Chased entry");
    expect(weekly.habits[0].avoidableCostInr).toBe(640);
    expect(weekly.setups[0].avgR).toBe(-1.28);
    expect(weekly.trend[1].passRate).toBeNull();
  });

  it("honest empty state", () => {
    const weekly = normalizeWeeklyCoach({});
    expect(weekly.tradesReviewed).toBe(0);
    expect(weekly.overallPassRate).toBeNull();
    expect(weekly.habits).toEqual([]);
    expect(weekly.setups).toEqual([]);
    expect(weekly.trend).toEqual([]);
  });
});

describe("labels and R formatting", () => {
  it("labels tags and rules, title-casing unknown codes", () => {
    expect(tagLabel("STOP_NOT_RESPECTED")).toBe("Stop not respected");
    expect(tagLabel("NONE")).toBe("No mistakes found");
    expect(tagLabel("SOME_NEW_TAG")).toBe("Some new tag");
    expect(ruleLabel("COST_DRAG")).toBe("Cost drag");
  });

  it("formats signed R and unavailable honestly", () => {
    expect(formatR(1.5)).toBe("+1.50R");
    expect(formatR(-1.28)).toBe("−1.28R");
    expect(formatR(0)).toBe("0.00R");
    expect(formatR(null)).toBe("Unavailable");
  });
});
