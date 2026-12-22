import { describe, expect, it } from "vitest";
import {
  PRESETS,
  applyPreset,
  buildGenerateBody,
  normalizeCandidate,
  normalizeRun,
  paretoScale,
  popBadgeText,
  validateGeneratorForm,
  vetoLabel,
  type GeneratorFormState,
  type ParetoPointModel,
} from "../generatorData";

const BASE_FORM: GeneratorFormState = {
  popTargetPct: 50,
  profitTargetPct: "",
  maxLossPct: "",
  capitalInr: "",
  underlying: "NIFTY",
  source: "LIVE",
  presetCode: null,
};

describe("validateGeneratorForm", () => {
  it("accepts a valid form with optional fields blank", () => {
    expect(validateGeneratorForm(BASE_FORM)).toEqual({});
  });

  it("rejects POP targets outside 5–95", () => {
    expect(validateGeneratorForm({ ...BASE_FORM, popTargetPct: 4 }).popTargetPct).toBeTruthy();
    expect(validateGeneratorForm({ ...BASE_FORM, popTargetPct: 96 }).popTargetPct).toBeTruthy();
    expect(validateGeneratorForm({ ...BASE_FORM, popTargetPct: Number.NaN }).popTargetPct).toBeTruthy();
    expect(validateGeneratorForm({ ...BASE_FORM, popTargetPct: 5 }).popTargetPct).toBeUndefined();
    expect(validateGeneratorForm({ ...BASE_FORM, popTargetPct: 95 }).popTargetPct).toBeUndefined();
  });

  it("rejects negative or zero capital but allows blank (profile capital)", () => {
    expect(validateGeneratorForm({ ...BASE_FORM, capitalInr: "-1000" }).capitalInr).toBeTruthy();
    expect(validateGeneratorForm({ ...BASE_FORM, capitalInr: "0" }).capitalInr).toBeTruthy();
    expect(validateGeneratorForm({ ...BASE_FORM, capitalInr: "abc" }).capitalInr).toBeTruthy();
    expect(validateGeneratorForm({ ...BASE_FORM, capitalInr: "" }).capitalInr).toBeUndefined();
    expect(validateGeneratorForm({ ...BASE_FORM, capitalInr: "50000" }).capitalInr).toBeUndefined();
  });

  it("rejects a profit target of zero or less", () => {
    expect(validateGeneratorForm({ ...BASE_FORM, profitTargetPct: "0" }).profitTargetPct).toBeTruthy();
    expect(validateGeneratorForm({ ...BASE_FORM, profitTargetPct: "-2" }).profitTargetPct).toBeTruthy();
    expect(validateGeneratorForm({ ...BASE_FORM, profitTargetPct: "8" }).profitTargetPct).toBeUndefined();
  });

  it("rejects a max loss above 100%", () => {
    expect(validateGeneratorForm({ ...BASE_FORM, maxLossPct: "101" }).maxLossPct).toBeTruthy();
    expect(validateGeneratorForm({ ...BASE_FORM, maxLossPct: "100" }).maxLossPct).toBeUndefined();
    expect(validateGeneratorForm({ ...BASE_FORM, maxLossPct: "3" }).maxLossPct).toBeUndefined();
  });
});

describe("preset mapping", () => {
  it("Sagar 50k fills capital 50000, max loss 3, profit 8, POP 30", () => {
    const preset = PRESETS.find((p) => p.code === "SAGAR_50K");
    expect(preset).toBeTruthy();
    const form = applyPreset(BASE_FORM, preset!);
    expect(form.capitalInr).toBe("50000");
    expect(form.maxLossPct).toBe("3");
    expect(form.profitTargetPct).toBe("8");
    expect(form.popTargetPct).toBe(30);
    expect(form.presetCode).toBe("SAGAR_50K");
    expect(validateGeneratorForm(form)).toEqual({});
  });

  it("Sagar 10L fills capital 1000000", () => {
    const preset = PRESETS.find((p) => p.code === "SAGAR_10L");
    const form = applyPreset(BASE_FORM, preset!);
    expect(form.capitalInr).toBe("1000000");
    expect(form.popTargetPct).toBe(30);
  });

  it("buildGenerateBody omits blank optionals and includes the preset", () => {
    const preset = PRESETS.find((p) => p.code === "HIGH_POP_INCOME");
    const form = applyPreset(BASE_FORM, preset!);
    const body = buildGenerateBody(form);
    expect(body.pop_target_pct).toBe(80);
    expect(body.max_loss_pct).toBe(2);
    expect(body.preset).toBe("HIGH_POP_INCOME");
    expect(body).not.toHaveProperty("profit_target_pct");
    expect(body).not.toHaveProperty("capital_inr");
  });
});

describe("vetoLabel", () => {
  it("explains EV_GATE_FAILED in plain language", () => {
    const label = vetoLabel("EV_GATE_FAILED");
    expect(label).toContain("Expected value");
    expect(label).not.toContain("EV_GATE_FAILED");
  });

  it("humanises unknown codes instead of showing raw enums", () => {
    expect(vetoLabel("SOME_NEW_REASON")).toBe("Some New Reason");
  });
});

describe("normalizeCandidate", () => {
  const wire = {
    candidate_id: "cand-1",
    rank: 1,
    label: "Iron Condor 25350/25150 + 25750/25950",
    family: "IRON_CONDOR",
    catalog_code: "IRON_CONDOR",
    direction: "NEUTRAL",
    actionable: false,
    veto_reasons: ["EV_GATE_FAILED"],
    legs: [
      {
        trading_symbol: "NIFTY26DEC25350PE",
        option_type: "PE",
        side: "SELL",
        strike: "25350",
        ratio: 1,
        lots: 2,
        lot_size: 65,
        entry_price: "42.50",
        iv_pct: "13.6",
        liquidity_score: "82",
      },
    ],
    payoff: {
      net_debit_credit_inr: "-2100.00",
      max_loss_per_lot_inr: "10900.00",
      max_profit_per_lot_inr: "2100.00",
      breakevens: ["25217.69", 25882.31],
      reward_to_risk: "0.1927",
    },
    pop: {
      pop_rn_pct: "74.98",
      pop_physical_pct: null,
      pop_rank_pct: 74.98,
      pop_calibrated_pct: null,
      density_method: "BL_SVI",
      mc_pop_pct: 75.4,
      mc_agreement_pp: "0.42",
      pop_iv_plus2_pct: 73.1,
      pop_iv_minus2_pct: 76.8,
      stability_pp: 1.9,
      managed_pop_pct: 71.2,
    },
    ev: {
      ev_per_lot_inr: "-11.00",
      ev_ratio: "-0.001",
      ev_ratio_required: 0.15,
      cost_ratio: 0.08,
      charges_per_lot_inr: "180.50",
      slippage_per_lot_inr: "65.00",
      expiry_ev_inr: "40.00",
      tp_hit_pct: 55,
      sl_hit_pct: 12,
    },
    sizing: {
      lots: 1,
      capital_feasible: true,
      max_loss_total_inr: "10900.00",
      max_profit_total_inr: "2100.00",
      profit_pct_of_capital: 4.2,
      loss_pct_of_capital: "21.8",
      margin_estimate_per_lot_inr: "42000.00",
      margin_is_estimated: true,
    },
    constraint_results: {
      pop: { required: 80, actual: 74.98, passed: false },
    },
    score: "61.5",
    scenarios: [
      { spot_shock_pct: -3, iv_shock_pts: -3, pnl_inr: "-3200.00", expiry_pnl_inr: "-10900.00" },
      { spot_shock_pct: "bad", iv_shock_pts: 0, pnl_inr: "0" },
    ],
    explanation: { summary: "Deterministic summary.", status: "DEGRADED" },
    action_status: "NONE",
    chain_snapshot_ts_utc: "2026-12-22T04:00:00Z",
  };

  it("parses string-number money fields to numbers", () => {
    const c = normalizeCandidate(wire);
    expect(c.payoff.maxLossPerLotInr).toBe(10900);
    expect(c.payoff.netDebitCreditInr).toBe(-2100);
    expect(c.ev.evPerLotInr).toBe(-11);
    expect(c.legs[0].entryPrice).toBe(42.5);
    expect(c.legs[0].strike).toBe(25350);
    expect(c.payoff.breakevens).toEqual([25217.69, 25882.31]);
    expect(c.score).toBe(61.5);
  });

  it("keeps a missing physical POP null instead of fabricating one", () => {
    const c = normalizeCandidate(wire);
    expect(c.pop.popPhysicalPct).toBeNull();
    expect(c.pop.popCalibratedPct).toBeNull();
    expect(c.pop.popRankPct).toBe(74.98);
  });

  it("preserves veto reasons and derives the EV gate outcome", () => {
    const c = normalizeCandidate(wire);
    expect(c.vetoReasons).toEqual(["EV_GATE_FAILED"]);
    expect(c.actionable).toBe(false);
    expect(c.ev.gatePassed).toBe(false);
    expect(c.constraintResults).toEqual([
      { name: "pop", required: "80", actual: "74.98", passed: false },
    ]);
  });

  it("drops scenario rows with non-finite shocks", () => {
    const c = normalizeCandidate(wire);
    expect(c.scenarios).toHaveLength(1);
    expect(c.scenarios[0].pnlInr).toBe(-3200);
  });

  it("defaults honestly on an empty payload", () => {
    const c = normalizeCandidate({});
    expect(c.actionable).toBe(false);
    expect(c.pop.popRankPct).toBeNull();
    expect(c.payoff.maxLossPerLotInr).toBeNull();
    expect(c.legs).toEqual([]);
    expect(c.ev.gatePassed).toBeNull();
  });
});

describe("normalizeRun", () => {
  it("filters pareto points to finite coordinates", () => {
    const run = normalizeRun({
      run_id: "run-1",
      status: "COMPLETED",
      underlying: "NIFTY",
      candidates: [],
      pareto: [
        { candidate_id: "a", pop_rank_pct: "72.5", ev_ratio: "0.21", actionable: true },
        { candidate_id: "b", pop_rank_pct: null, ev_ratio: 0.1, actionable: false },
        { candidate_id: "c", pop_rank_pct: 40, ev_ratio: "oops", actionable: false },
      ],
      evaluated_count: 120,
      actionable_count: 3,
    });
    expect(run.pareto).toHaveLength(1);
    expect(run.pareto[0]).toEqual({
      candidateId: "a",
      popRankPct: 72.5,
      evRatio: 0.21,
      actionable: true,
    });
    expect(run.evaluatedCount).toBe(120);
  });
});

describe("paretoScale", () => {
  const points: ParetoPointModel[] = [
    { candidateId: "a", popRankPct: 30, evRatio: -0.05, actionable: false },
    { candidateId: "b", popRankPct: 75, evRatio: 0.32, actionable: true },
    { candidateId: "c", popRankPct: 55, evRatio: 0.1, actionable: true },
  ];

  it("bounds include every point", () => {
    const scale = paretoScale(points);
    for (const p of points) {
      expect(p.popRankPct).toBeGreaterThanOrEqual(scale.xMin);
      expect(p.popRankPct).toBeLessThanOrEqual(scale.xMax);
      expect(p.evRatio).toBeGreaterThanOrEqual(scale.yMin);
      expect(p.evRatio).toBeLessThanOrEqual(scale.yMax);
      const plot = scale.toPlot(p);
      expect(plot.x).toBeGreaterThanOrEqual(0);
      expect(plot.x).toBeLessThanOrEqual(1);
      expect(plot.y).toBeGreaterThanOrEqual(0);
      expect(plot.y).toBeLessThanOrEqual(1);
    }
    // The EV=0 baseline stays visible.
    expect(scale.yMin).toBeLessThanOrEqual(0);
  });

  it("handles a degenerate single point without collapsing", () => {
    const scale = paretoScale([
      { candidateId: "only", popRankPct: 60, evRatio: 0.2, actionable: true },
    ]);
    expect(scale.xMax).toBeGreaterThan(scale.xMin);
    expect(scale.yMax).toBeGreaterThan(scale.yMin);
    const plot = scale.toPlot({ candidateId: "only", popRankPct: 60, evRatio: 0.2, actionable: true });
    expect(plot.x).toBeGreaterThan(0);
    expect(plot.x).toBeLessThan(1);
    expect(plot.y).toBeGreaterThan(0);
    expect(plot.y).toBeLessThan(1);
  });

  it("handles an empty point set", () => {
    const scale = paretoScale([]);
    expect(scale.xMax).toBeGreaterThan(scale.xMin);
    expect(scale.yMax).toBeGreaterThan(scale.yMin);
    expect(scale.xTicks.length).toBeGreaterThan(0);
  });
});

describe("popBadgeText", () => {
  it("says uncalibrated with n=0", () => {
    const text = popBadgeText({
      status: "UNCALIBRATED",
      badge: null,
      method: null,
      nSettled: 0,
      brierRaw: null,
      brierCalibrated: null,
      buckets: [],
      trainedAt: null,
      trained: null,
      message: null,
    });
    expect(text).toContain("Uncalibrated");
    expect(text).toContain("0 settled");
  });

  it("reports calibrated status with Brier improvement", () => {
    const text = popBadgeText({
      status: "CALIBRATED",
      badge: null,
      method: "ISOTONIC",
      nSettled: 140,
      brierRaw: 0.21,
      brierCalibrated: 0.17,
      buckets: [],
      trainedAt: "2026-12-22T04:00:00Z",
      trained: true,
      message: null,
    });
    expect(text).toContain("Calibrated POP");
    expect(text).toContain("140 settled");
    expect(text).toContain("0.210 → 0.170");
  });

  it("prefers the backend badge text when present", () => {
    const text = popBadgeText({
      status: "CALIBRATED",
      badge: "calibrated — n=140, Brier 0.21→0.17",
      method: "ISOTONIC",
      nSettled: 140,
      brierRaw: 0.21,
      brierCalibrated: 0.17,
      buckets: [],
      trainedAt: null,
      trained: true,
      message: null,
    });
    expect(text).toBe("calibrated — n=140, Brier 0.21→0.17");
  });
});
