import { describe, expect, it } from "vitest";
import {
  actionableFirst,
  barWidthPct,
  distanceCopy,
  expectancyHeadline,
  formatPct,
  formatR,
  formatRsRank,
  heatTone,
  isPlanMuted,
  ladderProgress,
  ladderStateCopy,
  ladderStateTone,
  paperProofHeadline,
  planStatusLabel,
  planStatusTone,
  planSummary,
  proofProgressPct,
  provenCopy,
  rTone,
  rsTone,
  sampleCaveat,
  sessionsWaitingCopy,
  sortPlans,
  tierLabel,
  tierTone,
  validUntilCopy,
  type DeliveryPlan,
  type PaperProof,
  type WalkForwardResult,
} from "@/lib/delivery-advance";
import {
  DeliveryJournalResponseSchema,
  DeliveryPaperProofSchema,
  DeliveryPlansResponseSchema,
  DeliveryPortfolioRiskSchema,
  DeliveryUniverseSchema,
  DeliveryWalkForwardSchema,
  parseApiPayload,
} from "@/lib/schemas";
import { ApiError } from "@/lib/api";

function makePlan(overrides: Partial<DeliveryPlan> = {}): DeliveryPlan {
  return {
    id: "plan-1",
    signal_id: "sig-1",
    symbol: "RELIANCE",
    sector: "Energy",
    horizon: "SWING",
    universe_tier: "CORE",
    status: "WAITING",
    trigger_price: 2500,
    entry_zone_low: 2500,
    entry_zone_high: 2540,
    no_chase_price: 2560,
    stop_loss: 2400,
    target_1: 2700,
    target_2: 2850,
    suggested_qty: 20,
    risk_inr: 2000,
    reward_risk_t1: 2,
    reward_risk_t2: 3.5,
    atr_14: 42.5,
    rs_rank_pct: 87,
    regime_state: "RISK_ON",
    accumulation_flag: true,
    actionable: true,
    veto_reasons: [],
    valid_until: "2026-12-23",
    sessions_waiting: 2,
    created_at: "2026-12-19T04:00:00Z",
    live_ltp: 2440,
    distance_to_trigger_pct: -2.4,
    ...overrides,
  };
}

describe("plan status helpers", () => {
  it("maps every status to a tone and label", () => {
    expect(planStatusTone("WAITING")).toBe("info");
    expect(planStatusTone("TRIGGERED")).toBe("warn");
    expect(planStatusTone("ENTERED")).toBe("profit");
    expect(planStatusTone("EXPIRED")).toBe("neutral");
    expect(planStatusTone("INVALIDATED")).toBe("neutral");
    expect(planStatusLabel("WAITING")).toBe("Waiting for trigger");
    expect(planStatusLabel("INVALIDATED")).toBe("Invalidated");
  });

  it("mutes only expired/invalidated plans", () => {
    expect(isPlanMuted("EXPIRED")).toBe(true);
    expect(isPlanMuted("INVALIDATED")).toBe(true);
    expect(isPlanMuted("WAITING")).toBe(false);
    expect(isPlanMuted("ENTERED")).toBe(false);
  });

  it("sorts waiting first by closeness to trigger, muted last", () => {
    const plans = [
      makePlan({ id: "e", symbol: "AAA", status: "EXPIRED", distance_to_trigger_pct: -0.5 }),
      makePlan({ id: "w-far", symbol: "BBB", status: "WAITING", distance_to_trigger_pct: -8 }),
      makePlan({ id: "w-near", symbol: "CCC", status: "WAITING", distance_to_trigger_pct: -1 }),
      makePlan({ id: "t", symbol: "DDD", status: "TRIGGERED", distance_to_trigger_pct: 0.4 }),
      makePlan({ id: "w-null", symbol: "EEE", status: "WAITING", distance_to_trigger_pct: null }),
    ];
    expect(sortPlans(plans).map((p) => p.id)).toEqual(["w-near", "w-far", "w-null", "t", "e"]);
  });

  it("summarises a plan honestly, flagging non-actionable plans", () => {
    expect(planSummary(makePlan())).toContain("RELIANCE waiting for trigger");
    expect(planSummary(makePlan({ actionable: false }))).toContain("not actionable");
  });
});

describe("tier / RS / heat tones", () => {
  it("maps tiers and RS ranks", () => {
    expect(tierTone("CORE")).toBe("profit");
    expect(tierTone("MOMENTUM")).toBe("info");
    expect(tierTone("WATCH_ONLY")).toBe("warn");
    expect(tierTone(null)).toBe("neutral");
    expect(tierLabel("WATCH_ONLY")).toBe("Watch only");
    expect(tierLabel(undefined)).toBe("Tier n/a");
    expect(rsTone(90)).toBe("profit");
    expect(rsTone(60)).toBe("info");
    expect(rsTone(20)).toBe("warn");
    expect(rsTone(null)).toBe("neutral");
    expect(formatRsRank(87.4)).toBe("RS 87");
    expect(formatRsRank(null)).toBe("RS n/a");
  });

  it("heat tone escalates at 75% and 100% of cap, neutral on bad input", () => {
    expect(heatTone(2, 6)).toBe("profit");
    expect(heatTone(4.5, 6)).toBe("warn");
    expect(heatTone(6, 6)).toBe("loss");
    expect(heatTone(7, 6)).toBe("loss");
    expect(heatTone(Number.NaN, 6)).toBe("neutral");
    expect(heatTone(2, 0)).toBe("neutral");
  });

  it("clamps bar widths", () => {
    expect(barWidthPct(3, 6)).toBe(50);
    expect(barWidthPct(9, 6)).toBe(100);
    expect(barWidthPct(-1, 6)).toBe(0);
    expect(barWidthPct(3, 0)).toBe(0);
  });
});

describe("R / pct formatting", () => {
  it("formats signed R and never fabricates missing values", () => {
    expect(formatR(1.25)).toBe("+1.25R");
    expect(formatR(-0.8)).toBe("-0.80R");
    expect(formatR(0)).toBe("0.00R");
    expect(formatR(null)).toBe("—");
    expect(formatR(undefined)).toBe("—");
    expect(formatR(Number.NaN)).toBe("—");
    expect(rTone(0.5)).toBe("profit");
    expect(rTone(-0.5)).toBe("loss");
    expect(rTone(null)).toBe("neutral");
  });

  it("formats percentages and distances", () => {
    expect(formatPct(2.34)).toBe("+2.3%");
    expect(formatPct(-1.1)).toBe("-1.1%");
    expect(formatPct(5, 1, false)).toBe("5.0%");
    expect(formatPct(null)).toBe("—");
    expect(distanceCopy(-2.4)).toBe("2.4% below trigger");
    expect(distanceCopy(0)).toBe("At/above trigger");
    expect(distanceCopy(null)).toBe("Distance n/a");
  });

  it("formats validity and waiting copy", () => {
    expect(validUntilCopy("2026-12-23")).toBe("Valid until 23 Dec 2026");
    expect(validUntilCopy(null)).toBe("Valid until —");
    expect(sessionsWaitingCopy(0)).toBe("New plan");
    expect(sessionsWaitingCopy(1)).toBe("Waiting 1 session");
    expect(sessionsWaitingCopy(4)).toBe("Waiting 4 sessions");
  });
});

describe("ladder helpers", () => {
  it("computes rung progress and time-stop urgency", () => {
    const fresh = ladderProgress({
      t1_booked: false,
      t2_booked: false,
      breakeven_locked: false,
      sessions_held: 3,
      time_stop_sessions_left: 9,
    });
    expect(fresh?.rungsDone).toBe(0);
    expect(fresh?.pct).toBe(0);
    expect(fresh?.timeStopUrgent).toBe(false);

    const mid = ladderProgress({
      t1_booked: true,
      t2_booked: false,
      breakeven_locked: true,
      sessions_held: 8,
      time_stop_sessions_left: 1,
    });
    expect(mid?.rungsDone).toBe(2);
    expect(mid?.pct).toBe(67);
    expect(mid?.label).toContain("T1 booked");
    expect(mid?.label).toContain("Time stop in 1 session");
    expect(mid?.timeStopUrgent).toBe(true);
    expect(ladderProgress(null)).toBeNull();
  });

  it("ladder state copy never understates PAUSED", () => {
    expect(ladderStateTone("NORMAL")).toBe("profit");
    expect(ladderStateTone("HALF_SIZE")).toBe("warn");
    expect(ladderStateTone("PAUSED")).toBe("loss");
    expect(ladderStateCopy("PAUSED", 0)).toContain("blocked");
    expect(ladderStateCopy("HALF_SIZE", 0.5)).toContain("0.50×");
  });
});

describe("journal / proof honesty copy", () => {
  it("expectancy headline carries the sample size", () => {
    expect(expectancyHeadline(0.32, 40)).toBe("+0.32R expectancy over 40 trades");
    expect(expectancyHeadline(-0.1, 1)).toBe("-0.10R expectancy over 1 trade");
  });

  it("small samples get an explicit caveat", () => {
    expect(sampleCaveat(0)).toContain("No settled trades");
    expect(sampleCaveat(5)).toContain("too few");
    expect(sampleCaveat(30)).toContain("early signal");
    expect(sampleCaveat(80)).toBe("");
  });

  it("paper-proof headline keeps live locked until all criteria met", () => {
    const locked: PaperProof = {
      criteria: [
        { key: "a", label: "A", met: true, current: "1", required: "1" },
        { key: "b", label: "B", met: false, current: "0", required: "1" },
      ],
      all_met: false,
      live_locked: true,
      live_lock_reasons: ["B unmet"],
      paper_trades: 12,
      weeks_span: 3,
      expectancy_r: 0.2,
      max_drawdown_pct: 2,
    };
    expect(paperProofHeadline(locked)).toContain("Live CNC locked");
    expect(proofProgressPct(locked)).toBe(50);
    const unlocked: PaperProof = {
      ...locked,
      criteria: locked.criteria.map((c) => ({ ...c, met: true })),
      all_met: true,
      live_locked: false,
      live_lock_reasons: [],
    };
    expect(paperProofHeadline(unlocked)).toContain("still requires your explicit enablement");
    expect(proofProgressPct(unlocked)).toBe(100);
  });

  it("proven badge only when the backend says proven", () => {
    const base: WalkForwardResult = {
      total_trades: 60,
      expectancy_r: 0.3,
      win_rate_pct: 45,
      profit_factor: 1.4,
      max_drawdown_pct: 5,
      proven: false,
      caveats: [],
      by_factor_bucket: [],
      by_regime: [],
      trades: [],
    };
    expect(provenCopy(base).tone).toBe("warn");
    expect(provenCopy({ ...base, proven: true }).tone).toBe("profit");
  });

  it("actionableFirst is stable for equal flags", () => {
    const items = [{ actionable: false }, { actionable: true }, { actionable: null }];
    expect(actionableFirst(items)[0].actionable).toBe(true);
  });
});

describe("advance API schemas", () => {
  it("accepts a contract-shaped plans payload and passes unknown fields through", () => {
    const out = parseApiPayload<{ plans: Array<Record<string, unknown>>; count: number }>(
      DeliveryPlansResponseSchema,
      { plans: [{ ...makePlan(), future_field: 1 }], count: 1 },
      "/equity-delivery/plans"
    );
    expect(out.count).toBe(1);
    expect(out.plans[0].future_field).toBe(1);
  });

  it("rejects drifted plan payloads (bad status, string qty object, missing risk)", () => {
    expect(() =>
      parseApiPayload(
        DeliveryPlansResponseSchema,
        { plans: [{ ...makePlan(), status: "PENDING" }], count: 1 },
        "/equity-delivery/plans"
      )
    ).toThrow(ApiError);
    expect(() =>
      parseApiPayload(
        DeliveryPlansResponseSchema,
        { plans: [{ ...makePlan(), suggested_qty: { bad: true } }], count: 1 },
        "/equity-delivery/plans"
      )
    ).toThrow(/unexpected format/);
    const { risk_inr: _dropped, ...noRisk } = makePlan();
    expect(() =>
      parseApiPayload(DeliveryPlansResponseSchema, { plans: [noRisk], count: 1 }, "/equity-delivery/plans")
    ).toThrow(ApiError);
  });

  it("tolerates Decimal-as-string numerics without coercing booleans", () => {
    expect(
      parseApiPayload(
        DeliveryPlansResponseSchema,
        { plans: [{ ...makePlan(), trigger_price: "2500.00" }], count: "1" },
        "/equity-delivery/plans"
      )
    ).toBeTruthy();
    expect(() =>
      parseApiPayload(
        DeliveryPlansResponseSchema,
        { plans: [{ ...makePlan(), actionable: "yes" }], count: 1 },
        "/equity-delivery/plans"
      )
    ).toThrow(ApiError);
  });

  it("validates portfolio-risk, journal, paper-proof, walk-forward and universe", () => {
    expect(
      parseApiPayload(
        DeliveryPortfolioRiskSchema,
        {
          capital_inr: 500000,
          capital_is_example: true,
          heat_pct: 3.2,
          heat_cap_pct: 6,
          deployed_pct: 40,
          cash_reserve_pct: 60,
          cash_reserve_min_pct: 20,
          open_positions: 3,
          max_positions: 8,
          drawdown_pct: 1.5,
          ladder_state: "NORMAL",
          size_multiplier: 1,
          sector_risk: [{ sector: "Energy", risk_pct: 1.2, cap_pct: 2 }],
          correlation_warnings: [],
          regime: { state: "RISK_ON", size_multiplier: 1, reasons: [] },
        },
        "/equity-delivery/portfolio-risk"
      )
    ).toBeTruthy();
    expect(() =>
      parseApiPayload(
        DeliveryPortfolioRiskSchema,
        { ladder_state: "TURBO" },
        "/equity-delivery/portfolio-risk"
      )
    ).toThrow(ApiError);

    expect(
      parseApiPayload(
        DeliveryJournalResponseSchema,
        {
          trades: [
            {
              id: "t1",
              symbol: "RELIANCE",
              sector: "Energy",
              entry_date: "2026-12-01",
              exit_date: null,
              entry_price: 2500,
              exit_price: null,
              qty: 20,
              r_multiple: null,
              return_pct: null,
              pnl_inr: 0,
              mae_pct: -1.2,
              mfe_pct: 2.1,
              hold_sessions: 4,
              exit_reason: null,
              setup_type: "BREAKOUT",
              plan_vs_actual_slippage_pct: 0.1,
            },
          ],
          summary: {
            total_trades: 1,
            expectancy_r: 0,
            win_rate_pct: 0,
            profit_factor: 0,
            avg_r_win: 0,
            avg_r_loss: 0,
            max_drawdown_pct: 0,
            by_setup: [],
          },
        },
        "/equity-delivery/journal"
      )
    ).toBeTruthy();

    expect(
      parseApiPayload(
        DeliveryPaperProofSchema,
        {
          criteria: [{ key: "trades", label: "50 paper trades", met: false, current: "12", required: "50" }],
          all_met: false,
          live_locked: true,
          live_lock_reasons: ["Only 12 paper trades"],
          paper_trades: 12,
          weeks_span: 3,
          expectancy_r: 0.2,
          max_drawdown_pct: 2,
        },
        "/equity-delivery/paper-proof"
      )
    ).toBeTruthy();

    expect(
      parseApiPayload(
        DeliveryWalkForwardSchema,
        {
          total_trades: 10,
          expectancy_r: 0.1,
          win_rate_pct: 40,
          profit_factor: 1.1,
          max_drawdown_pct: 4,
          proven: false,
          caveats: ["Small sample"],
          by_factor_bucket: [{ bucket: "RS>80", trades: 4, expectancy_r: 0.4 }],
          by_regime: [{ regime: "RISK_ON", trades: 6, expectancy_r: 0.2 }],
          trades: [
            { symbol: "RELIANCE", entry_date: "2026-01-05", exit_date: "2026-01-20", r_multiple: 1.5, exit_reason: "T1" },
          ],
        },
        "/equity-delivery/backtest-walkforward"
      )
    ).toBeTruthy();

    expect(
      parseApiPayload(
        DeliveryUniverseSchema,
        {
          tiers: { CORE: 120, MOMENTUM: 60, WATCH_ONLY: 20 },
          surveillance_source_status: "LIVE",
          candidates: [
            {
              symbol: "RELIANCE",
              sector: "Energy",
              tier: "CORE",
              median_turnover_cr: 850,
              delivery_volume_ok: true,
              surveillance: false,
              veto_reasons: [],
            },
          ],
        },
        "/equity-delivery/universe"
      )
    ).toBeTruthy();
  });
});
