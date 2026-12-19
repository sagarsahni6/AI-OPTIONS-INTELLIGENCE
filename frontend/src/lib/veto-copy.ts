/**
 * Shared plain-English copy for veto / blocker codes (Phase A1).
 *
 * One module for every surface that renders a raw backend code
 * (strategy-lab candidates, scaling ladder, option-chain warnings,
 * AI scanner). Codes with numeric context in the candidate score
 * breakdown render the numbers, e.g. COST_COVERAGE_TOO_LOW becomes
 * "Costs + slippage = 23% of target profit (cap 15%)" instead of a
 * title-cased enum. Unknown codes fall back to a readable
 * title-cased rendering — never the raw SCREAMING_SNAKE form.
 */

export interface VetoCopyContext {
  /** cost_coverage_ratio from score_breakdown (0..1 fraction of target profit). */
  costCoverageRatio?: number | string | null;
  /** Cap for the cost-coverage gate (0..1); defaults to the platform's 15%. */
  costCoverageMaxRatio?: number | string | null;
  roundTripCostInr?: number | string | null;
  targetProfitInr?: number | string | null;
  calibratedEvInr?: number | string | null;
  expectedValueInr?: number | string | null;
  maxLossPerLotInr?: number | string | null;
  /** Expectancy hurdle as a fraction of max loss (e.g. 0.15 / 0.20). */
  minExpectancyRatio?: number | string | null;
  calibrationStatus?: string | null;
}

function toNum(value: number | string | null | undefined): number | null {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function pct(fraction: number): string {
  return `${Math.round(fraction * 100)}%`;
}

function inr(value: number): string {
  return `₹${Math.round(value).toLocaleString("en-IN")}`;
}

const STATIC_COPY: Record<string, string> = {
  // Expectancy honesty (PR #5)
  EXPECTANCY_UNAVAILABLE:
    "No measured expectancy yet — model EV and recorded history are both missing, so this waits for shadow evidence",
  NEGATIVE_EXPECTED_VALUE:
    "Expected value is negative after costs — this structure loses money on average",
  SPREAD_SLIPPAGE_ERODES_EV:
    "Bid-ask slippage wipes out the expected value — the edge is thinner than the spread",
  BELOW_EXPECTANCY_HURDLE_15PCT:
    "Expected value is below the minimum hurdle for the risk taken",
  STRATEGY_REGIME_QUARANTINED:
    "Quarantined in this regime — recorded expectancy here is negative",
  ML_LOW_WIN_PROB: "ML filter estimates a low win probability for this setup",
  // Scaling ladder / paper evidence
  NEGATIVE_EXPECTANCY: "Paper expectancy is negative — the strategy is losing money on paper",
  DRAWDOWN_TOO_HIGH: "Paper drawdown is above the allowed limit",
  MAX_DRAWDOWN_EXCEEDED: "Paper drawdown is above the allowed limit",
  SAFETY_INCIDENT: "A safety incident lock is active — manual review required in the Risk Center",
  LIVE_SAFETY_REVIEW_REQUIRED:
    "Manual safety review required in the Risk Center before scaling",
  DEMOTED: "Strategy was auto-demoted after poor live expectancy",
  INSUFFICIENT_LIVE_TRADES: "Not enough live trades at the current stage yet",
  INSUFFICIENT_PAPER_DAYS: "Not enough paper-trading days yet",
  CAPITAL_INSUFFICIENT: "Capital is insufficient for the requested size",
  MARGIN_INSUFFICIENT: "Margin is insufficient for the requested size",
  REGIME_MISMATCH: "Current market regime does not match this strategy",
  LOW_QUALITY_SCORE: "Signal quality score is below the entry threshold",
  RISK_VETO: "Blocked by the deterministic risk engine",
};

function numericCopy(code: string, ctx: VetoCopyContext): string | null {
  switch (code) {
    case "COST_COVERAGE_TOO_LOW": {
      const ratio = toNum(ctx.costCoverageRatio);
      const cap = toNum(ctx.costCoverageMaxRatio) ?? 0.15;
      const costs = toNum(ctx.roundTripCostInr);
      const target = toNum(ctx.targetProfitInr);
      if (ratio !== null) {
        const detail =
          costs !== null && target !== null
            ? ` (${inr(costs)} of costs vs ${inr(target)} target profit)`
            : "";
        return `Costs + slippage = ${pct(ratio)} of target profit (cap ${pct(cap)})${detail} — friction eats too much of the win`;
      }
      return "Round-trip costs + slippage exceed the allowed share of target profit";
    }
    case "CALIBRATED_EV_BELOW_HURDLE": {
      const ev = toNum(ctx.calibratedEvInr);
      const maxLoss = toNum(ctx.maxLossPerLotInr);
      const hurdleRatio = toNum(ctx.minExpectancyRatio);
      if (ev !== null && maxLoss !== null && hurdleRatio !== null) {
        return `Calibrated EV ${inr(ev)} is below the ${pct(hurdleRatio)} hurdle (${inr(maxLoss * hurdleRatio)} of ${inr(maxLoss)} max loss)`;
      }
      if (ev !== null) {
        return `Calibrated EV ${inr(ev)} is below the expectancy hurdle for this risk`;
      }
      return "Calibrated expected value is below the expectancy hurdle";
    }
    case "BELOW_EXPECTANCY_HURDLE_15PCT": {
      const ev = toNum(ctx.expectedValueInr);
      const maxLoss = toNum(ctx.maxLossPerLotInr);
      const hurdleRatio = toNum(ctx.minExpectancyRatio);
      if (ev !== null && maxLoss !== null && hurdleRatio !== null) {
        return `EV ${inr(ev)} is below the ${pct(hurdleRatio)} hurdle (${inr(maxLoss * hurdleRatio)} of ${inr(maxLoss)} max loss)`;
      }
      if (ev !== null && maxLoss !== null) {
        return `EV ${inr(ev)} on ${inr(maxLoss)} max loss is below the expectancy hurdle for this risk`;
      }
      return STATIC_COPY[code];
    }
    case "NEGATIVE_EXPECTED_VALUE":
    case "SPREAD_SLIPPAGE_ERODES_EV": {
      const ev = toNum(ctx.expectedValueInr);
      if (ev !== null) {
        return `${STATIC_COPY[code]} (EV ${inr(ev)})`;
      }
      return STATIC_COPY[code];
    }
    default:
      return null;
  }
}

/** Plain-English rendering of a raw veto/blocker code, with numbers when known. */
export function vetoCopy(code: string, ctx: VetoCopyContext = {}): string {
  const trimmed = (code || "").trim();
  if (!trimmed) return "Blocked — no reason recorded";

  const exceeds = trimmed.match(/^(?:REQUESTED|TARGET_LOTS)_(\d+)L?_EXCEEDS_(?:STEP|STAGE_MAX)_(\d+)L?$/);
  if (exceeds) {
    return `Requested ${exceeds[1]} lots exceeds the next step maximum of ${exceeds[2]} lots`;
  }
  const needsTrades = trimmed.match(/^(?:INSUFFICIENT|NEEDS?)_?(\d+)?_?PAPER_TRADES?(?:_(\d+))?$/);
  if (needsTrades) {
    const n = needsTrades[1] ?? needsTrades[2];
    return n ? `Needs at least ${n} paper trades before scaling` : "Not enough paper trades yet";
  }

  const numeric = numericCopy(trimmed, ctx);
  if (numeric) return numeric;
  if (STATIC_COPY[trimmed]) return STATIC_COPY[trimmed];

  return trimmed
    .replaceAll("_", " ")
    .toLowerCase()
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

/** Back-compat alias for surfaces that only need the label, not the numbers. */
export function humaniseCode(code: string): string {
  return vetoCopy(code);
}

/** Build veto-copy context from a candidate score breakdown payload. */
export function vetoContextFromBreakdown(
  breakdown: Record<string, unknown> | null | undefined,
  candidate?: { expected_value_inr?: number | string | null; max_loss_per_lot_inr?: number | string | null }
): VetoCopyContext {
  const b = breakdown ?? {};
  const str = (v: unknown): string | null =>
    v === null || v === undefined ? null : String(v);
  return {
    costCoverageRatio: str(b.cost_coverage_ratio),
    costCoverageMaxRatio: str(b.cost_coverage_max_ratio),
    roundTripCostInr: str(b.round_trip_cost_inr),
    targetProfitInr: str(b.target_profit_inr),
    calibratedEvInr: str(b.calibrated_ev_inr),
    calibrationStatus: str(b.calibration_status),
    expectedValueInr: candidate?.expected_value_inr ?? str(b.expected_value_inr),
    maxLossPerLotInr: candidate?.max_loss_per_lot_inr ?? str(b.max_loss_per_lot_inr),
    minExpectancyRatio: str(b.min_expectancy_ratio),
  };
}
