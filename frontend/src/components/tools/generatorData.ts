/**
 * POP Strategy Generator data contracts + defensive normalization.
 *
 * Mirrors the regimeData conventions: every numeric field may arrive as a
 * number, a numeric string, or be absent. Missing values stay `null` and
 * render as "Unavailable" — never a fabricated default. Money fields are
 * strings on the wire (design contract 2026-12-22); they are parsed to
 * numbers here only when finite.
 */

import { apiRequest } from "@/lib/api";
import type {
  CalibrationStatus as CalibrationStatusWire,
  GeneratorBacktestResponse,
  GeneratorRunResponse,
} from "@/types/v2";

/* ------------------------------------------------------------------ types */

export const GENERATOR_UNDERLYINGS = [
  "NIFTY",
  "BANKNIFTY",
  "FINNIFTY",
  "MIDCPNIFTY",
  "SENSEX",
] as const;

export const GENERATOR_FAMILIES = [
  { code: "VERTICAL", label: "Vertical" },
  { code: "IRON_CONDOR", label: "Iron Condor" },
  { code: "IRON_BUTTERFLY", label: "Iron Fly" },
  { code: "LONG_BUTTERFLY", label: "Long Fly" },
  { code: "BWB", label: "Broken-Wing Fly" },
  { code: "RATIO", label: "Ratio Spread" },
  { code: "JADE_LIZARD", label: "Jade Lizard" },
  { code: "REVERSE_JADE_LIZARD", label: "Rev. Jade Lizard" },
] as const;

export type GeneratorSource = "LIVE" | "RECORDED";
export type GeneratorHorizon = "AUTO" | "INTRADAY" | "TO_EXPIRY";
export type GeneratorExpiryMode = "SINGLE" | "MULTI";
export type GeneratorDirection = "ALL" | "BULLISH" | "BEARISH" | "NEUTRAL";
export type GeneratorPayoffType = "ALL" | "CREDIT" | "DEBIT";

export interface GeneratorFormState {
  popTargetPct: number;
  /** Empty string = not set (optional). */
  profitTargetPct: string;
  /** Empty string = not set (optional). */
  maxLossPct: string;
  /** Empty string = use profile capital. */
  capitalInr: string;
  underlying: string;
  source: GeneratorSource;
  presetCode: string | null;
  expiryDate?: string;
  expiryMode?: GeneratorExpiryMode;
  horizon?: GeneratorHorizon;
  families?: string[];
  direction?: GeneratorDirection;
  payoffType?: GeneratorPayoffType;
  wingWidthMinSteps?: string;
  wingWidthMaxSteps?: string;
}

export interface GeneratorFormErrors {
  popTargetPct?: string;
  profitTargetPct?: string;
  maxLossPct?: string;
  capitalInr?: string;
  underlying?: string;
  source?: string;
  wingWidth?: string;
}

export interface GeneratorPresetDef {
  code: string;
  label: string;
  description: string;
  form: Partial<GeneratorFormState>;
}

/** Presets mirror the backend PRESETS in the frozen design contract. */
export const PRESETS: GeneratorPresetDef[] = [
  {
    code: "SAGAR_50K",
    label: "Sagar 50k",
    description: "₹50,000 capital · max loss 3% · profit target 8% · POP ≥ 30%",
    form: {
      popTargetPct: 30,
      profitTargetPct: "8",
      maxLossPct: "3",
      capitalInr: "50000",
    },
  },
  {
    code: "SAGAR_10L",
    label: "Sagar 10L",
    description: "₹10,00,000 capital · max loss 3% · profit target 8% · POP ≥ 30%",
    form: {
      popTargetPct: 30,
      profitTargetPct: "8",
      maxLossPct: "3",
      capitalInr: "1000000",
    },
  },
  {
    code: "HIGH_POP_INCOME",
    label: "High POP income",
    description: "POP ≥ 80% · max loss 2% · profile capital",
    form: {
      popTargetPct: 80,
      profitTargetPct: "",
      maxLossPct: "2",
      capitalInr: "",
    },
  },
  {
    code: "EXPIRY_DAY",
    label: "Expiry day",
    description: "POP ≥ 35% · nearest expiry · stability-weighted ranking",
    form: {
      popTargetPct: 35,
      profitTargetPct: "",
      maxLossPct: "",
      capitalInr: "",
    },
  },
];

export function applyPreset(
  current: GeneratorFormState,
  preset: GeneratorPresetDef
): GeneratorFormState {
  return { ...current, ...preset.form, presetCode: preset.code };
}

/* ------------------------------------------------------------- validation */

export function validateGeneratorForm(form: GeneratorFormState): GeneratorFormErrors {
  const errors: GeneratorFormErrors = {};

  if (!Number.isFinite(form.popTargetPct) || form.popTargetPct < 5 || form.popTargetPct > 95) {
    errors.popTargetPct = "POP target must be between 5% and 95%.";
  }

  if (form.profitTargetPct.trim() !== "") {
    const v = Number(form.profitTargetPct);
    if (!Number.isFinite(v) || v <= 0) {
      errors.profitTargetPct = "Profit target must be greater than 0% (or left blank).";
    } else if (v > 1000) {
      errors.profitTargetPct = "Profit target looks too large — enter a percentage of capital.";
    }
  }

  if (form.maxLossPct.trim() !== "") {
    const v = Number(form.maxLossPct);
    if (!Number.isFinite(v) || v <= 0) {
      errors.maxLossPct = "Max loss must be greater than 0% (or left blank).";
    } else if (v > 100) {
      errors.maxLossPct = "Max loss cannot exceed 100% of capital.";
    }
  }

  if (form.capitalInr.trim() !== "") {
    const v = Number(form.capitalInr.replaceAll(",", ""));
    if (!Number.isFinite(v) || v <= 0) {
      errors.capitalInr = "Capital must be a positive amount in ₹ (or left blank for profile capital).";
    }
  }

  if (!(GENERATOR_UNDERLYINGS as readonly string[]).includes(form.underlying)) {
    errors.underlying = "Choose an underlying.";
  }

  if (form.source !== "LIVE" && form.source !== "RECORDED") {
    errors.source = "Choose a chain source.";
  }

  const wMin = (form.wingWidthMinSteps ?? "").trim();
  const wMax = (form.wingWidthMaxSteps ?? "").trim();
  if (wMin !== "" || wMax !== "") {
    const minN = wMin === "" ? null : Number(wMin);
    const maxN = wMax === "" ? null : Number(wMax);
    if (
      (minN !== null && (!Number.isInteger(minN) || minN < 1 || minN > 6)) ||
      (maxN !== null && (!Number.isInteger(maxN) || maxN < 1 || maxN > 6))
    ) {
      errors.wingWidth = "Wing width steps must be whole numbers between 1 and 6.";
    } else if (minN !== null && maxN !== null && minN > maxN) {
      errors.wingWidth = "Min wing width cannot exceed max wing width.";
    }
  }

  return errors;
}

export function buildGenerateBody(form: GeneratorFormState): Record<string, unknown> {
  const body: Record<string, unknown> = {
    underlying: form.underlying,
    pop_target_pct: form.popTargetPct,
    source: form.source,
    expiry_mode: form.expiryMode ?? "SINGLE",
    horizon: form.horizon ?? "AUTO",
    direction: form.direction ?? "ALL",
    payoff_type: form.payoffType ?? "ALL",
  };
  if (form.expiryDate && form.expiryDate.trim() !== "" && (form.expiryMode ?? "SINGLE") === "SINGLE") {
    body.expiry_date = form.expiryDate.trim();
  }
  if (form.families && form.families.length > 0) {
    body.families = form.families;
  }
  if (form.wingWidthMinSteps && form.wingWidthMinSteps.trim() !== "") {
    body.wing_width_min_steps = Number(form.wingWidthMinSteps);
  }
  if (form.wingWidthMaxSteps && form.wingWidthMaxSteps.trim() !== "") {
    body.wing_width_max_steps = Number(form.wingWidthMaxSteps);
  }
  if (form.profitTargetPct.trim() !== "") {
    body.profit_target_pct = Number(form.profitTargetPct);
  }
  if (form.maxLossPct.trim() !== "") {
    body.max_loss_pct = Number(form.maxLossPct);
  }
  if (form.capitalInr.trim() !== "") {
    body.capital_inr = Number(form.capitalInr.replaceAll(",", ""));
  }
  if (form.presetCode) {
    body.preset = form.presetCode;
  }
  return body;
}

/* ------------------------------------------------------------ veto labels */

const VETO_LABELS: Record<string, string> = {
  EV_GATE_FAILED:
    "Expected value after charges and slippage is below the required hurdle for its max loss",
  COST_COVERAGE_FAILED:
    "Charges and slippage eat too much of the expected value",
  UNDEFINED_RISK: "Risk is not capped — this structure can lose more than its stated max loss",
  CAPITAL_INFEASIBLE:
    "One lot's max loss is larger than the capital / risk budget allows",
  PORTFOLIO_HEAT_CAP:
    "Adding this would push total open risk past the daily loss limit",
  POP_BELOW_TARGET: "Probability of profit is below your POP target",
  POP_TARGET_NOT_MET: "Probability of profit is below your POP target",
  POP_CALIBRATED_BELOW_TARGET: "Calibrated probability of profit is below your POP target",
  PROFIT_TARGET_NOT_MET: "Maximum profit does not reach your profit target",
  MAX_LOSS_ABOVE_LIMIT: "Maximum loss is above your max-loss limit",
  MAX_LOSS_EXCEEDED: "Maximum loss is above your max-loss limit",
  ILLIQUID_LEG: "One or more legs are too illiquid (wide spread or low open interest)",
  STALE_CHAIN: "The live option chain is stale, so generation was refused",
  NO_RECORDED_CHAIN: "No recorded option chain snapshot is available",
  CANDIDATE_NOT_ACTIONABLE: "This candidate is not actionable and cannot be sent to paper",
  CAPITAL: "Capital / risk budget cannot carry 1 lot of this structure",
  POP: "Probability of profit is below your POP target",
  EV: "Expected value after costs is below the required hurdle",
  MAX_LOSS: "Maximum loss exceeds your max-loss % limit",
  PROFIT: "Maximum profit is below your profit target %",
};

export function vetoLabel(code: string): string {
  const known = VETO_LABELS[code];
  if (known) return known;
  const humanised = code
    .replaceAll("_", " ")
    .toLowerCase()
    .replace(/\b\w/g, (c) => c.toUpperCase());
  return humanised === "" ? "Not actionable" : humanised;
}

/* ---------------------------------------------------------------- helpers */

type Raw = Record<string, unknown>;

function asRecord(value: unknown): Raw {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Raw)
    : {};
}

function pick(raw: Raw, keys: string[]): unknown {
  for (const key of keys) {
    if (raw[key] !== undefined && raw[key] !== null) return raw[key];
  }
  return undefined;
}

/** Finite number or null — accepts numeric strings, rejects everything else. */
export function num(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function str(value: unknown, fallback = ""): string {
  return typeof value === "string" && value.trim() !== "" ? value : fallback;
}

function boolOrNull(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

function stringList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((v): v is string => typeof v === "string" && v.trim() !== "");
}

/* ------------------------------------------------------------ UI models */

export interface GeneratorLegModel {
  tradingSymbol: string;
  optionType: string;
  side: string;
  strike: number | null;
  ratio: number | null;
  lots: number | null;
  lotSize: number | null;
  entryPrice: number | null;
  ivPct: number | null;
  liquidityScore: number | null;
}

export interface GeneratorScenarioCell {
  spotShockPct: number;
  ivShockPts: number;
  pnlInr: number | null;
  expiryPnlInr: number | null;
}

export interface GeneratorGreeksModel {
  now: { delta: number | null; gamma: number | null; thetaPerDay: number | null; vegaPer1Pct: number | null };
  target: { delta: number | null; gamma: number | null; thetaPerDay: number | null; vegaPer1Pct: number | null };
  targetDate: string | null;
  ivSource: string | null;
}

export interface GeneratorAdjustmentLeg {
  strike: number | null;
  optionType: string;
  side: string;
  ratio: number | null;
  action: string;
  entryPrice: number | null;
}

export interface GeneratorAdjustmentModel {
  action: string | null;
  testedSide: string | null;
  popFloorPct: number | null;
  deltaCap: number | null;
  triggers: Array<{
    side: string | null;
    spot: number | null;
    spotShockPct: number | null;
    reason: string | null;
    popPct: number | null;
    netDelta: number | null;
  }>;
  adjustmentLegs: GeneratorAdjustmentLeg[];
  estCostInr: number | null;
  exitCostInr: number | null;
  newMaxLossInr: number | null;
  newPopPct: number | null;
  displayOnly: boolean;
  note: string | null;
}

export interface BindingSuggestion {
  code: string;
  label: string;
  patch: Partial<{
    pop_target_pct: number;
    capital_inr: number;
    max_loss_pct: number;
    profit_target_pct: number;
    horizon: GeneratorHorizon;
    expiry_mode: GeneratorExpiryMode;
  }>;
}

export interface GeneratorCandidate {
  candidateId: string;
  rank: number | null;
  label: string;
  family: string;
  catalogCode: string;
  direction: string;
  expiryDate: string | null;
  dte: number | null;
  actionable: boolean;
  pareto: boolean;
  saved: boolean;
  proposalId: string | null;
  vetoReasons: string[];
  legs: GeneratorLegModel[];
  payoff: {
    netDebitCreditInr: number | null;
    maxLossPerLotInr: number | null;
    maxProfitPerLotInr: number | null;
    breakevens: number[];
    rewardToRisk: number | null;
  };
  pop: {
    popRnPct: number | null;
    popPhysicalPct: number | null;
    popRankPct: number | null;
    popCalibratedPct: number | null;
    densityMethod: string | null;
    mcPopPct: number | null;
    mcAgreementPp: number | null;
    popIvPlus2Pct: number | null;
    popIvMinus2Pct: number | null;
    stabilityPp: number | null;
    managedPopPct: number | null;
    horizonUsed: string | null;
    holdingMinutesUsed: number | null;
    warnings: string[];
  };
  ev: {
    evPerLotInr: number | null;
    evRatio: number | null;
    evRatioRequired: number | null;
    costRatio: number | null;
    chargesPerLotInr: number | null;
    slippagePerLotInr: number | null;
    expiryEvInr: number | null;
    tpHitPct: number | null;
    slHitPct: number | null;
    /** Derived: ev_ratio >= ev_ratio_required when both present, else wire flag, else null. */
    gatePassed: boolean | null;
  };
  sizing: {
    lots: number | null;
    capitalFeasible: boolean | null;
    maxLossTotalInr: number | null;
    maxProfitTotalInr: number | null;
    profitPctOfCapital: number | null;
    lossPctOfCapital: number | null;
    marginEstimatePerLotInr: number | null;
    marginIsEstimated: boolean | null;
    minCapitalFor1LotInr: number | null;
  };
  constraintResults: Array<{
    name: string;
    required: string | null;
    actual: string | null;
    passed: boolean | null;
  }>;
  score: number | null;
  greeks: GeneratorGreeksModel | null;
  scenarios: GeneratorScenarioCell[];
  adjustment: GeneratorAdjustmentModel | null;
  portfolioImpact: {
    executionMode: string | null;
    openPositions: number | null;
    heatBeforeInr: number | null;
    heatAfterInr: number | null;
    heatBeforePct: number | null;
    heatAfterPct: number | null;
    heatCapPct: number | null;
    sameDirectionOpen: boolean | null;
    scorePenalty: number | null;
    veto: boolean | null;
    note: string | null;
  } | null;
  explanation: {
    summary: string | null;
    observations: string[];
    risks: string[];
    status: string | null;
    groundingStatus: string | null;
  } | null;
  actionStatus: string;
  chainSnapshotTsUtc: string | null;
}

export interface ParetoPointModel {
  candidateId: string;
  popRankPct: number;
  evRatio: number;
  actionable: boolean;
}

export interface CalibrationModel {
  status: string;
  badge: string | null;
  method: string | null;
  nSettled: number;
  brierRaw: number | null;
  brierCalibrated: number | null;
  buckets: Array<{
    bucket: string;
    n: number | null;
    wins: number | null;
    realizedRatePct: number | null;
    meanPredictedPct: number | null;
    brier: number | null;
  }>;
  trainedAt: string | null;
  trained: boolean | null;
  message: string | null;
}

export interface GeneratorRun {
  runId: string;
  status: string;
  underlying: string;
  expiryDate: string | null;
  source: string | null;
  chain: {
    snapshotTsUtc: string | null;
    provenance: string | null;
    spotPrice: number | null;
    atmIvPct: number | null;
    densityMethod: string | null;
    sviFitOk: boolean | null;
  };
  feasibility: {
    feasible: boolean | null;
    bindingConstraint: string | null;
    explanation: string | null;
    nearestCandidateId: string | null;
    bindingSuggestions: BindingSuggestion[];
  };
  calibration: CalibrationModel;
  regime: {
    labRegime: string | null;
    realizedVolPct: number | null;
    calibrated: boolean | null;
  };
  portfolio: {
    executionMode: string | null;
    openPositions: number | null;
    heatBeforePct: number | null;
    paper: { openPositions: number; heatBeforeInr: number | null } | null;
    live: { openPositions: number; heatBeforeInr: number | null } | null;
  };
  candidates: GeneratorCandidate[];
  pareto: ParetoPointModel[];
  evaluatedCount: number | null;
  actionableCount: number | null;
  expiriesScanned: string[];
  expiryMode: string | null;
  horizon: string | null;
  durationMs: number | null;
  generatedAt: string | null;
}

export interface GeneratorBacktest {
  runId: string | null;
  status: string;
  underlying: string | null;
  startDate: string | null;
  endDate: string | null;
  includePaper: boolean;
  provenanceWarning: string | null;
  provenanceMix: Record<string, number>;
  dataSource: string | null;
  evaluatedCount: number | null;
  settledCount: number | null;
  skippedCount: number | null;
  folds: Array<{
    fold: string;
    expiryDate: string | null;
    n: number | null;
    winRatePct: number | null;
    meanR: number | null;
    meanPnlInr: number | null;
    predictedPopPct: number | null;
    realizedWinRatePct: number | null;
  }>;
  buckets: CalibrationModel["buckets"];
  evPredictedInr: number | null;
  evRealisedInr: number | null;
  caveats: string[];
  message: string | null;
}

export interface GeneratorPreflight {
  underlying: string;
  checkedAtUtc: string | null;
  market: { state: string; isOpen: boolean; label: string };
  liveChain: {
    available: boolean;
    snapshotTsUtc: string | null;
    ageSeconds: number | null;
    isStale: boolean;
    spotPrice: number | null;
    expiryDate: string | null;
  };
  recordedChain: {
    available: boolean;
    latestSnapshotTsUtc: string | null;
    provenance: string | null;
    snapshotCount: number;
  };
  expiries: Array<{ expiryDate: string; dte: number; tag: string }>;
  profile: {
    capitalInr: number | null;
    riskPerTradePct: number | null;
    tierRiskBudgetInr: number | null;
    dailyLossLimitPct: number | null;
    maxBidAskSpreadPct: number | null;
    executionMode: string;
  };
  portfolio: {
    paper: { openPositions: number; heatBeforeInr: number | null; heatBeforePct: number | null };
    live: { openPositions: number; heatBeforeInr: number | null; heatBeforePct: number | null };
  };
  calibrationProgress: {
    nOpen: number;
    nSettled: number;
    maxBucketN: number;
    targetPerBucket: number;
  };
}

export interface GeneratorRunSummary {
  runId: string;
  runType: string;
  status: string;
  underlying: string;
  expiryDate: string | null;
  expiriesScanned: string[];
  expiryMode: string;
  horizon: string;
  preset: string | null;
  popTargetPct: number | null;
  capitalInr: number | null;
  maxLossPct: number | null;
  profitTargetPct: number | null;
  evaluatedCount: number;
  actionableCount: number;
  bindingConstraint: string | null;
  chainProvenance: string | null;
  durationMs: number | null;
  generatedAt: string | null;
}

/* ------------------------------------------------------------ normalization */

function normalizeLeg(value: unknown): GeneratorLegModel {
  const raw = asRecord(value);
  return {
    tradingSymbol: str(pick(raw, ["trading_symbol", "symbol"]), "—"),
    optionType: str(pick(raw, ["option_type"]), "—"),
    side: str(pick(raw, ["side"]), "—"),
    strike: num(pick(raw, ["strike", "strike_price"])),
    ratio: num(pick(raw, ["ratio"])),
    lots: num(pick(raw, ["lots"])),
    lotSize: num(pick(raw, ["lot_size"])),
    entryPrice: num(pick(raw, ["entry_price"])),
    ivPct: num(pick(raw, ["iv_pct", "iv"])),
    liquidityScore: num(pick(raw, ["liquidity_score"])),
  };
}

function normalizeGreeksSide(value: unknown) {
  const raw = asRecord(value);
  return {
    delta: num(pick(raw, ["delta", "net_delta"])),
    gamma: num(pick(raw, ["gamma", "net_gamma"])),
    thetaPerDay: num(pick(raw, ["theta_per_day", "theta_per_day_inr", "net_theta_per_day"])),
    vegaPer1Pct: num(pick(raw, ["vega_per_1pct", "vega_per_1pct_inr", "net_vega_per_1pct"])),
  };
}

function normalizeGreeks(value: unknown): GeneratorGreeksModel | null {
  const raw = asRecord(value);
  if (Object.keys(raw).length === 0) return null;
  return {
    now: normalizeGreeksSide(raw.now),
    target: normalizeGreeksSide(raw.target),
    targetDate: str(pick(raw, ["target_date"])) || null,
    ivSource: str(pick(raw, ["iv_source"])) || null,
  };
}

function normalizeAdjustment(value: unknown): GeneratorAdjustmentModel | null {
  const raw = asRecord(value);
  if (Object.keys(raw).length === 0) return null;
  const triggers: GeneratorAdjustmentModel["triggers"] = [];

  // Primary backend contract: trigger_levels.{upside, downside, pop_floor_pct, delta_cap}
  const levels = asRecord(raw.trigger_levels);
  for (const side of ["upside", "downside"] as const) {
    const entry = levels[side];
    if (entry && typeof entry === "object" && !Array.isArray(entry)) {
      const t = asRecord(entry);
      triggers.push({
        side: side.toUpperCase(),
        spot: num(pick(t, ["spot", "trigger_spot"])),
        spotShockPct: num(pick(t, ["shock_pct", "spot_shock_pct"])),
        reason: str(pick(t, ["reason"])) || null,
        popPct: num(pick(t, ["pop_pct", "pop_rank_pct"])),
        netDelta: num(pick(t, ["net_delta", "delta"])),
      });
    }
  }
  // Legacy triggers[] fallback.
  if (triggers.length === 0 && Array.isArray(raw.triggers)) {
    for (const entry of raw.triggers) {
      const t = asRecord(entry);
      triggers.push({
        side: str(pick(t, ["side"])) || null,
        spot: num(pick(t, ["spot", "trigger_spot"])),
        spotShockPct: num(pick(t, ["spot_shock_pct", "shock_pct"])),
        reason: str(pick(t, ["reason"])) || null,
        popPct: num(pick(t, ["pop_pct", "pop_rank_pct"])),
        netDelta: num(pick(t, ["net_delta", "delta"])),
      });
    }
  }
  // Single-trigger shape fallback.
  if (triggers.length === 0 && raw.trigger_spot !== undefined) {
    triggers.push({
      side: null,
      spot: num(raw.trigger_spot),
      spotShockPct: num(pick(raw, ["trigger_spot_shock_pct"])),
      reason: str(pick(raw, ["trigger_reason"])) || null,
      popPct: null,
      netDelta: null,
    });
  }
  const adjLegsRaw = Array.isArray(raw.adjustment_legs) ? raw.adjustment_legs : [];
  const adjustmentLegs: GeneratorAdjustmentLeg[] = adjLegsRaw.map((entry) => {
    const leg = asRecord(entry);
    return {
      strike: num(pick(leg, ["strike", "strike_price"])),
      optionType: str(pick(leg, ["option_type"]), "—"),
      side: str(pick(leg, ["side"]), "—"),
      ratio: num(pick(leg, ["ratio"])),
      action: str(pick(leg, ["action"]), "—"),
      entryPrice: num(pick(leg, ["entry_price"])),
    };
  });
  return {
    action: str(pick(raw, ["action"])) || null,
    testedSide: str(pick(raw, ["tested_side"])) || null,
    popFloorPct: num(pick(levels, ["pop_floor_pct"])),
    deltaCap: num(pick(levels, ["delta_cap"])),
    triggers,
    adjustmentLegs,
    estCostInr: num(pick(raw, ["est_cost_inr", "estimated_cost_inr"])),
    exitCostInr: num(pick(raw, ["exit_cost_inr"])),
    newMaxLossInr: num(pick(raw, ["new_max_loss_inr"])),
    newPopPct: num(pick(raw, ["new_pop_pct"])),
    displayOnly: boolOrNull(raw.display_only) ?? true,
    note: str(pick(raw, ["note", "description"])) || null,
  };
}

function normalizeExplanation(value: unknown): GeneratorCandidate["explanation"] {
  const raw = asRecord(value);
  if (Object.keys(raw).length === 0) return null;
  return {
    summary: str(pick(raw, ["summary"])) || null,
    observations: stringList(raw.observations),
    risks: stringList(raw.risks),
    status: str(pick(raw, ["status"])) || null,
    groundingStatus: str(pick(raw, ["grounding_status"])) || null,
  };
}

function displayValue(value: unknown): string | null {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "boolean") return value ? "yes" : "no";
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : null;
  if (typeof value === "string") return value;
  return null;
}

export function normalizeCandidate(value: unknown): GeneratorCandidate {
  const raw = asRecord(value);
  const payoff = asRecord(raw.payoff);
  const pop = asRecord(raw.pop);
  const ev = asRecord(raw.ev);
  const sizing = asRecord(raw.sizing);
  const portfolioRaw = asRecord(raw.portfolio_impact);

  const breakevensRaw = Array.isArray(payoff.breakevens) ? payoff.breakevens : [];
  const breakevens = breakevensRaw
    .map((b) => num(b))
    .filter((b): b is number => b !== null);

  const legsRaw = Array.isArray(raw.legs) ? raw.legs : [];
  const scenariosRaw = Array.isArray(raw.scenarios) ? raw.scenarios : [];
  const scenarios: GeneratorScenarioCell[] = scenariosRaw
    .map((entry) => {
      const s = asRecord(entry);
      const spotShockPct = num(pick(s, ["spot_shock_pct"]));
      const ivShockPts = num(pick(s, ["iv_shock_pts"]));
      if (spotShockPct === null || ivShockPts === null) return null;
      return {
        spotShockPct,
        ivShockPts,
        pnlInr: num(pick(s, ["pnl_inr"])),
        expiryPnlInr: num(pick(s, ["expiry_pnl_inr"])),
      };
    })
    .filter((s): s is GeneratorScenarioCell => s !== null);

  const constraintRaw = asRecord(raw.constraint_results);
  const constraintResults = Object.entries(constraintRaw).map(([name, entry]) => {
    const c = asRecord(entry);
    return {
      name,
      required: displayValue(c.required),
      actual: displayValue(c.actual),
      passed: boolOrNull(c.passed),
    };
  });

  const evRatio = num(pick(ev, ["ev_ratio"]));
  const evRatioRequired = num(pick(ev, ["ev_ratio_required"]));
  const wireGate = boolOrNull(pick(ev, ["gate_passed", "ev_gate_passed"]));
  const gatePassed =
    evRatio !== null && evRatioRequired !== null
      ? evRatio >= evRatioRequired
      : wireGate;

  return {
    candidateId: str(pick(raw, ["candidate_id", "id"])),
    rank: num(pick(raw, ["rank"])),
    label: str(pick(raw, ["label"]), "Candidate"),
    family: str(pick(raw, ["family"]), "—"),
    catalogCode: str(pick(raw, ["catalog_code"]), "—"),
    direction: str(pick(raw, ["direction"]), "—"),
    expiryDate: str(pick(raw, ["expiry_date"])) || str(pick(sizing, ["expiry_date"])) || null,
    dte: num(pick(raw, ["dte"])),
    actionable: boolOrNull(pick(raw, ["actionable"])) ?? false,
    pareto: boolOrNull(pick(raw, ["pareto"])) ?? false,
    saved: boolOrNull(pick(raw, ["saved"])) ?? false,
    proposalId: str(pick(raw, ["proposal_id"])) || null,
    vetoReasons: stringList(raw.veto_reasons),
    legs: legsRaw.map(normalizeLeg),
    payoff: {
      netDebitCreditInr: num(pick(payoff, ["net_debit_credit_inr"])),
      maxLossPerLotInr: num(pick(payoff, ["max_loss_per_lot_inr"])),
      maxProfitPerLotInr: num(pick(payoff, ["max_profit_per_lot_inr"])),
      breakevens,
      rewardToRisk: num(pick(payoff, ["reward_to_risk"])),
    },
    pop: {
      popRnPct: num(pick(pop, ["pop_rn_pct"])),
      popPhysicalPct: num(pick(pop, ["pop_physical_pct"])),
      popRankPct: num(pick(pop, ["pop_rank_pct"])),
      popCalibratedPct: num(pick(pop, ["pop_calibrated_pct"])),
      densityMethod: str(pick(pop, ["density_method"])) || null,
      mcPopPct: num(pick(pop, ["mc_pop_pct"])),
      mcAgreementPp: num(pick(pop, ["mc_agreement_pp"])),
      popIvPlus2Pct: num(pick(pop, ["pop_iv_plus2_pct"])),
      popIvMinus2Pct: num(pick(pop, ["pop_iv_minus2_pct"])),
      stabilityPp: num(pick(pop, ["stability_pp"])),
      managedPopPct: num(pick(pop, ["managed_pop_pct"])),
      horizonUsed: str(pick(pop, ["horizon_used"])) || null,
      holdingMinutesUsed: num(pick(pop, ["holding_minutes_used"])),
      warnings: stringList(pop.warnings),
    },
    ev: {
      evPerLotInr: num(pick(ev, ["ev_per_lot_inr"])),
      evRatio,
      evRatioRequired,
      costRatio: num(pick(ev, ["cost_ratio"])),
      chargesPerLotInr: num(pick(ev, ["charges_per_lot_inr"])),
      slippagePerLotInr: num(pick(ev, ["slippage_per_lot_inr"])),
      expiryEvInr: num(pick(ev, ["expiry_ev_inr"])),
      tpHitPct: num(pick(ev, ["tp_hit_pct"])),
      slHitPct: num(pick(ev, ["sl_hit_pct"])),
      gatePassed,
    },
    sizing: {
      lots: num(pick(sizing, ["lots"])),
      capitalFeasible: boolOrNull(pick(sizing, ["capital_feasible"])),
      maxLossTotalInr: num(pick(sizing, ["max_loss_total_inr"])),
      maxProfitTotalInr: num(pick(sizing, ["max_profit_total_inr"])),
      profitPctOfCapital: num(pick(sizing, ["profit_pct_of_capital"])),
      lossPctOfCapital: num(pick(sizing, ["loss_pct_of_capital"])),
      marginEstimatePerLotInr: num(pick(sizing, ["margin_estimate_per_lot_inr"])),
      marginIsEstimated: boolOrNull(pick(sizing, ["margin_is_estimated"])),
      minCapitalFor1LotInr: num(pick(sizing, ["min_capital_for_1_lot_inr"])),
    },
    constraintResults,
    score: num(pick(raw, ["score"])),
    greeks: normalizeGreeks(raw.greeks),
    scenarios,
    adjustment: normalizeAdjustment(raw.adjustment),
    portfolioImpact:
      Object.keys(portfolioRaw).length === 0
        ? null
        : {
            executionMode: str(pick(portfolioRaw, ["execution_mode"])) || null,
            openPositions: num(pick(portfolioRaw, ["open_positions"])),
            heatBeforeInr: num(pick(portfolioRaw, ["heat_before_inr"])),
            heatAfterInr: num(pick(portfolioRaw, ["heat_after_inr"])),
            heatBeforePct: num(pick(portfolioRaw, ["heat_before_pct"])),
            heatAfterPct: num(pick(portfolioRaw, ["heat_after_pct"])),
            heatCapPct: num(pick(portfolioRaw, ["heat_cap_pct"])),
            sameDirectionOpen:
              boolOrNull(pick(portfolioRaw, ["concentration_penalty_applied", "same_direction_open"])) ?? null,
            scorePenalty: num(pick(portfolioRaw, ["score_penalty"])),
            veto: boolOrNull(pick(portfolioRaw, ["veto"])),
            note: str(pick(portfolioRaw, ["note"])) || null,
          },
    explanation: normalizeExplanation(raw.explanation),
    actionStatus: str(pick(raw, ["action_status"]), "NONE"),
    chainSnapshotTsUtc: str(pick(raw, ["chain_snapshot_ts_utc"])) || null,
  };
}

export function normalizeCalibration(value: unknown): CalibrationModel {
  const raw = asRecord(value);
  const bucketsRaw = Array.isArray(raw.buckets) ? raw.buckets : [];
  return {
    status: str(pick(raw, ["status"]), "UNCALIBRATED"),
    badge: str(pick(raw, ["badge"])) || null,
    method: str(pick(raw, ["method"])) || null,
    nSettled: num(pick(raw, ["n_settled", "n"])) ?? 0,
    brierRaw: num(pick(raw, ["brier_raw"])),
    brierCalibrated: num(pick(raw, ["brier_calibrated"])),
    buckets: bucketsRaw.map((entry) => {
      const b = asRecord(entry);
      return {
        bucket: str(pick(b, ["bucket"]), "—"),
        n: num(pick(b, ["n"])),
        wins: num(pick(b, ["wins"])),
        realizedRatePct: num(pick(b, ["realized_rate_pct"])),
        meanPredictedPct: num(pick(b, ["mean_predicted_pct"])),
        brier: num(pick(b, ["brier"])),
      };
    }),
    trainedAt: str(pick(raw, ["trained_at"])) || null,
    trained: boolOrNull(pick(raw, ["trained"])),
    message: str(pick(raw, ["message"])) || null,
  };
}

/**
 * Plain-language POP calibration badge. The backend badge text wins when
 * present; otherwise the text is derived from status/n/Brier so the UI
 * never claims calibration it cannot evidence.
 */
export function popBadgeText(calibration: CalibrationModel): string {
  if (calibration.badge) return calibration.badge;
  const n = calibration.nSettled;
  const calibrated =
    calibration.status.toUpperCase().includes("CALIBRATED") &&
    !calibration.status.toUpperCase().includes("UNCALIBRATED");
  if (!calibrated) {
    return `Uncalibrated POP — based on ${n} settled generator candidates`;
  }
  const brier =
    calibration.brierRaw !== null && calibration.brierCalibrated !== null
      ? ` · Brier ${calibration.brierRaw.toFixed(3)} → ${calibration.brierCalibrated.toFixed(3)}`
      : calibration.brierCalibrated !== null
        ? ` · Brier ${calibration.brierCalibrated.toFixed(3)}`
        : "";
  return `Calibrated POP — ${n} settled generator candidates${brier}`;
}

export function normalizeRun(value: unknown): GeneratorRun {
  const raw = asRecord(value);
  const chain = asRecord(raw.chain);
  const feasibility = asRecord(raw.feasibility);
  const regime = asRecord(raw.regime);
  const portfolio = asRecord(raw.portfolio);

  const candidatesRaw = Array.isArray(raw.candidates) ? raw.candidates : [];
  const candidates = candidatesRaw.map(normalizeCandidate);

  const paretoRaw = Array.isArray(raw.pareto) ? raw.pareto : [];
  const pareto: ParetoPointModel[] = paretoRaw
    .map((entry) => {
      const p = asRecord(entry);
      const popRankPct = num(pick(p, ["pop_rank_pct"]));
      const evRatio = num(pick(p, ["ev_ratio"]));
      if (popRankPct === null || evRatio === null) return null;
      return {
        candidateId: str(pick(p, ["candidate_id"])),
        popRankPct,
        evRatio,
        actionable: boolOrNull(pick(p, ["actionable"])) ?? false,
      };
    })
    .filter((p): p is ParetoPointModel => p !== null);

  return {
    runId: str(pick(raw, ["run_id", "id"])),
    status: str(pick(raw, ["status"]), "UNKNOWN"),
    underlying: str(pick(raw, ["underlying", "underlying_name"]), "NIFTY"),
    expiryDate: str(pick(raw, ["expiry_date"])) || null,
    source: str(pick(raw, ["source"])) || null,
    chain: {
      snapshotTsUtc: str(pick(chain, ["snapshot_ts_utc"])) || null,
      provenance: str(pick(chain, ["provenance"])) || null,
      spotPrice: num(pick(chain, ["spot_price"])),
      atmIvPct: num(pick(chain, ["atm_iv_pct"])),
      densityMethod: str(pick(chain, ["density_method"])) || null,
      sviFitOk: boolOrNull(pick(chain, ["svi_fit_ok"])),
    },
    feasibility: {
      feasible: boolOrNull(pick(feasibility, ["feasible"])),
      bindingConstraint: str(pick(feasibility, ["binding_constraint"])) || null,
      explanation: str(pick(feasibility, ["explanation"])) || null,
      nearestCandidateId: str(pick(feasibility, ["nearest_candidate_id"])) || null,
      bindingSuggestions: Array.isArray(feasibility.binding_suggestions)
        ? feasibility.binding_suggestions
            .map((entry) => {
              const s = asRecord(entry);
              const label = str(pick(s, ["label"]));
              if (!label) return null;
              return {
                code: str(pick(s, ["code"]), "ADJUST"),
                label,
                patch: asRecord(s.patch) as BindingSuggestion["patch"],
              };
            })
            .filter((x): x is BindingSuggestion => x !== null)
        : [],
    },
    calibration: normalizeCalibration(raw.calibration),
    regime: {
      labRegime: str(pick(regime, ["lab_regime"])) || null,
      realizedVolPct: num(pick(regime, ["realized_vol_pct"])),
      calibrated: boolOrNull(pick(regime, ["calibrated"])),
    },
    portfolio: {
      executionMode: str(pick(portfolio, ["execution_mode"])) || null,
      openPositions: num(pick(portfolio, ["open_positions"])),
      heatBeforePct: num(pick(portfolio, ["heat_before_pct"])),
      paper: portfolio.paper
        ? {
            openPositions: num(asRecord(portfolio.paper).open_positions) ?? 0,
            heatBeforeInr: num(asRecord(portfolio.paper).heat_before_inr),
          }
        : null,
      live: portfolio.live
        ? {
            openPositions: num(asRecord(portfolio.live).open_positions) ?? 0,
            heatBeforeInr: num(asRecord(portfolio.live).heat_before_inr),
          }
        : null,
    },
    candidates,
    pareto,
    evaluatedCount: num(pick(raw, ["evaluated_count"])),
    actionableCount: num(pick(raw, ["actionable_count"])),
    expiriesScanned: stringList(raw.expiries_scanned),
    expiryMode: str(pick(raw, ["expiry_mode"])) || null,
    horizon: str(pick(raw, ["horizon"])) || null,
    durationMs: num(pick(raw, ["duration_ms"])),
    generatedAt: str(pick(raw, ["generated_at"])) || null,
  };
}

export function normalizeBacktest(value: unknown): GeneratorBacktest {
  const raw = asRecord(value);
  // Backend returns `raw.report`; also accept `raw.backtest_report` (stored run payload).
  const report =
    Object.keys(asRecord(raw.report)).length > 0
      ? asRecord(raw.report)
      : asRecord(raw.backtest_report);
  const counts = asRecord(report.counts);
  const evComp = asRecord(report.ev_predicted_vs_realised);
  const foldsRaw = Array.isArray(raw.folds)
    ? raw.folds
    : Array.isArray(report.folds)
      ? report.folds
      : [];
  const bucketsSource = raw.buckets ?? report.pop_buckets ?? report.buckets;
  const caveatsSource = raw.caveats ?? report.caveats;
  const provMixRaw = asRecord(counts.provenance_mix);
  const provenanceMix: Record<string, number> = {};
  for (const [k, v] of Object.entries(provMixRaw)) {
    const n = num(v);
    if (n !== null) provenanceMix[k] = n;
  }

  return {
    runId: str(pick(raw, ["run_id", "id"])) || null,
    status: str(pick(raw, ["status"]), str(pick(report, ["status"]), "UNKNOWN")),
    underlying: str(pick(raw, ["underlying", "underlying_name"])) || null,
    startDate: str(pick(raw, ["start_date"])) || null,
    endDate: str(pick(raw, ["end_date"])) || null,
    includePaper: boolOrNull(pick(report, ["include_paper"])) ?? boolOrNull(raw.include_paper) ?? false,
    provenanceWarning: str(pick(report, ["provenance_warning"])) || null,
    provenanceMix,
    dataSource: str(pick(counts, ["data_source"])) || null,
    evaluatedCount: num(pick(counts, ["evaluations"])) ?? num(pick(raw, ["evaluated_count"])),
    settledCount: num(pick(counts, ["settled"])) ?? num(pick(raw, ["settled_count"])),
    skippedCount: num(pick(counts, ["skipped"])),
    folds: foldsRaw.map((entry, i) => {
      const f = asRecord(entry);
      const foldVal = pick(f, ["fold"]);
      return {
        fold:
          foldVal === undefined || foldVal === null ? String(i + 1) : String(foldVal),
        expiryDate: str(pick(f, ["expiry_date"])) || null,
        n: num(pick(f, ["n"])),
        winRatePct: num(pick(f, ["win_rate_pct", "win_rate"])),
        meanR: num(pick(f, ["mean_r"])),
        meanPnlInr: num(pick(f, ["mean_pnl_inr"])),
        predictedPopPct: num(pick(f, ["predicted_pop_pct", "mean_predicted_pop_pct", "predicted_pop_mean_pct"])),
        realizedWinRatePct: num(
          pick(f, ["realized_win_rate_pct", "realised_win_rate_pct", "win_rate_pct"])
        ),
      };
    }),
    buckets: normalizeCalibration({ buckets: bucketsSource }).buckets,
    evPredictedInr: num(pick(evComp, ["predicted_ev_mean_inr"])) ?? num(pick(raw, ["ev_predicted_inr"])),
    evRealisedInr: num(pick(evComp, ["realised_mean_pnl_inr"])) ?? num(pick(raw, ["ev_realised_inr", "ev_realized_inr"])),
    caveats: stringList(caveatsSource),
    message: str(pick(raw, ["message"])) || null,
  };
}

/* --------------------------------------------------------- Pareto scaling */

export interface ParetoScale {
  xMin: number;
  xMax: number;
  yMin: number;
  yMax: number;
  xTicks: number[];
  yTicks: number[];
  /** Map a point to 0..1 plot coordinates (y flipped: 1 = top). */
  toPlot: (point: ParetoPointModel) => { x: number; y: number };
}

function niceTicks(min: number, max: number, count: number): number[] {
  if (!Number.isFinite(min) || !Number.isFinite(max) || max <= min) return [min, max];
  const rawStep = (max - min) / Math.max(1, count - 1);
  const magnitude = 10 ** Math.floor(Math.log10(rawStep));
  const normalized = rawStep / magnitude;
  const step = (normalized >= 5 ? 5 : normalized >= 2 ? 2 : 1) * magnitude;
  const ticks: number[] = [];
  const start = Math.ceil(min / step) * step;
  for (let v = start; v <= max + step * 0.001 && ticks.length < count + 2; v += step) {
    ticks.push(Math.round(v * 1000) / 1000);
  }
  return ticks.length > 0 ? ticks : [min, max];
}

/**
 * Axis bounds + plot coordinates for the POP/EV scatter. Bounds always
 * include every point (with padding); a single/degenerate point set gets
 * a minimum span so the point never sits on an axis edge.
 */
export function paretoScale(points: ParetoPointModel[]): ParetoScale {
  const finite = points.filter(
    (p) => Number.isFinite(p.popRankPct) && Number.isFinite(p.evRatio)
  );
  let xMin = 0;
  let xMax = 100;
  let yMin = 0;
  let yMax = 0.5;
  if (finite.length > 0) {
    const xs = finite.map((p) => p.popRankPct);
    const ys = finite.map((p) => p.evRatio);
    const xLo = Math.min(...xs);
    const xHi = Math.max(...xs);
    const yLo = Math.min(...ys);
    const yHi = Math.max(...ys);
    const xPad = Math.max((xHi - xLo) * 0.12, 4);
    const yPad = Math.max((yHi - yLo) * 0.12, 0.04);
    xMin = Math.min(0, xLo - xPad);
    xMax = Math.max(100, xHi + xPad);
    // Keep the EV=0 baseline visible: negative EV is the veto story.
    yMin = Math.min(0, yLo - yPad);
    yMax = yHi + yPad;
    if (yMax - yMin < 0.08) {
      yMin -= 0.04;
      yMax += 0.04;
    }
  }
  const xSpan = Math.max(1e-9, xMax - xMin);
  const ySpan = Math.max(1e-9, yMax - yMin);
  return {
    xMin,
    xMax,
    yMin,
    yMax,
    xTicks: niceTicks(xMin, xMax, 6),
    yTicks: niceTicks(yMin, yMax, 5),
    toPlot: (point) => ({
      x: (point.popRankPct - xMin) / xSpan,
      y: 1 - (point.evRatio - yMin) / ySpan,
    }),
  };
}

export type CandidateSortKey = "rank" | "score" | "pop" | "ev" | "maxLoss" | "dte";
export type CandidateQuickFilter = "ALL" | "ACTIONABLE" | "PARETO" | "NEAR_MISS";

export function filterAndSortCandidates(
  candidates: GeneratorCandidate[],
  filter: CandidateQuickFilter,
  sortKey: CandidateSortKey,
  sortDir: "asc" | "desc"
): GeneratorCandidate[] {
  const filtered = candidates.filter((c) => {
    if (filter === "ACTIONABLE") return c.actionable;
    if (filter === "PARETO") return c.pareto;
    if (filter === "NEAR_MISS") return !c.actionable;
    return true;
  });
  const mult = sortDir === "asc" ? 1 : -1;
  return [...filtered].sort((a, b) => {
    const val = (c: GeneratorCandidate): number => {
      switch (sortKey) {
        case "rank":
          return c.rank ?? 9999;
        case "score":
          return c.score ?? -Infinity;
        case "pop":
          return c.pop.popRankPct ?? -Infinity;
        case "ev":
          return c.ev.evPerLotInr ?? -Infinity;
        case "maxLoss":
          return c.payoff.maxLossPerLotInr ?? Infinity;
        case "dte":
          return c.dte ?? 9999;
      }
    };
    return (val(a) - val(b)) * mult;
  });
}

/* ------------------------------------------------------------------- fetch */

export async function fetchPreflight(underlying: string): Promise<GeneratorPreflight> {
  const data = await apiRequest<Record<string, unknown>>(
    `/generator/preflight?underlying=${encodeURIComponent(underlying)}`
  );
  const raw = asRecord(data);
  const market = asRecord(raw.market);
  const live = asRecord(raw.live_chain);
  const rec = asRecord(raw.recorded_chain);
  const prof = asRecord(raw.profile);
  const port = asRecord(raw.portfolio);
  const pPaper = asRecord(port.paper);
  const pLive = asRecord(port.live);
  const cal = asRecord(raw.calibration_progress);
  const expiriesRaw = Array.isArray(raw.expiries) ? raw.expiries : [];
  return {
    underlying: str(raw.underlying, underlying),
    checkedAtUtc: str(raw.checked_at_utc) || null,
    market: {
      state: str(market.state, "CLOSED"),
      isOpen: boolOrNull(market.is_open) ?? false,
      label: str(market.label, "Closed"),
    },
    liveChain: {
      available: boolOrNull(live.available) ?? false,
      snapshotTsUtc: str(live.snapshot_ts_utc) || null,
      ageSeconds: num(live.age_seconds),
      isStale: boolOrNull(live.is_stale) ?? true,
      spotPrice: num(live.spot_price),
      expiryDate: str(live.expiry_date) || null,
    },
    recordedChain: {
      available: boolOrNull(rec.available) ?? false,
      latestSnapshotTsUtc: str(rec.latest_snapshot_ts_utc) || null,
      provenance: str(rec.provenance) || null,
      snapshotCount: num(rec.snapshot_count) ?? 0,
    },
    expiries: expiriesRaw.map((e) => {
      const r = asRecord(e);
      return {
        expiryDate: str(r.expiry_date),
        dte: num(r.dte) ?? 0,
        tag: str(r.tag, "WEEKLY"),
      };
    }).filter((e) => e.expiryDate !== ""),
    profile: {
      capitalInr: num(prof.capital_inr),
      riskPerTradePct: num(prof.risk_per_trade_pct),
      tierRiskBudgetInr: num(prof.tier_risk_budget_inr),
      dailyLossLimitPct: num(prof.daily_loss_limit_pct),
      maxBidAskSpreadPct: num(prof.max_bid_ask_spread_pct),
      executionMode: str(prof.execution_mode, "PAPER"),
    },
    portfolio: {
      paper: {
        openPositions: num(pPaper.open_positions) ?? 0,
        heatBeforeInr: num(pPaper.heat_before_inr),
        heatBeforePct: num(pPaper.heat_before_pct),
      },
      live: {
        openPositions: num(pLive.open_positions) ?? 0,
        heatBeforeInr: num(pLive.heat_before_inr),
        heatBeforePct: num(pLive.heat_before_pct),
      },
    },
    calibrationProgress: {
      nOpen: num(cal.n_open) ?? 0,
      nSettled: num(cal.n_settled) ?? 0,
      maxBucketN: num(cal.max_bucket_n) ?? 0,
      targetPerBucket: num(cal.target_per_bucket) ?? 30,
    },
  };
}

export async function fetchRunById(runId: string): Promise<GeneratorRun> {
  const data = await apiRequest<GeneratorRunResponse>(`/generator/runs/${encodeURIComponent(runId)}`);
  return normalizeRun(data);
}

export async function fetchRuns(params?: {
  underlying?: string;
  runType?: string;
  limit?: number;
}): Promise<GeneratorRunSummary[]> {
  const qs = new URLSearchParams();
  if (params?.underlying) qs.set("underlying", params.underlying);
  if (params?.runType) qs.set("run_type", params.runType);
  if (params?.limit) qs.set("limit", String(params.limit));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const data = await apiRequest<Array<Record<string, unknown>>>(`/generator/runs${suffix}`);
  return (Array.isArray(data) ? data : []).map((raw) => ({
    runId: str(raw.run_id),
    runType: str(raw.run_type, "LIVE"),
    status: str(raw.status, "UNKNOWN"),
    underlying: str(raw.underlying, "NIFTY"),
    expiryDate: str(raw.expiry_date) || null,
    expiriesScanned: stringList(raw.expiries_scanned),
    expiryMode: str(raw.expiry_mode, "SINGLE"),
    horizon: str(raw.horizon, "AUTO"),
    preset: str(raw.preset) || null,
    popTargetPct: num(raw.pop_target_pct),
    capitalInr: num(raw.capital_inr),
    maxLossPct: num(raw.max_loss_pct),
    profitTargetPct: num(raw.profit_target_pct),
    evaluatedCount: num(raw.evaluated_count) ?? 0,
    actionableCount: num(raw.actionable_count) ?? 0,
    bindingConstraint: str(raw.binding_constraint) || null,
    chainProvenance: str(raw.chain_provenance) || null,
    durationMs: num(raw.duration_ms),
    generatedAt: str(raw.generated_at) || null,
  }));
}

export async function fetchSavedCandidates(): Promise<GeneratorCandidate[]> {
  const data = await apiRequest<Array<Record<string, unknown>>>("/generator/saved");
  return (Array.isArray(data) ? data : []).map(normalizeCandidate);
}

export async function compareCandidates(ids: string[]): Promise<GeneratorCandidate[]> {
  const qs = encodeURIComponent(ids.slice(0, 3).join(","));
  const data = await apiRequest<{ candidates?: Array<Record<string, unknown>> }>(
    `/generator/candidates/compare?ids=${qs}`
  );
  return (Array.isArray(data?.candidates) ? data.candidates : []).map(normalizeCandidate);
}

export async function fetchCandidateMargin(candidateId: string): Promise<GeneratorCandidate> {
  const data = await apiRequest<Record<string, unknown>>(
    `/generator/candidates/${encodeURIComponent(candidateId)}/margin`,
    { method: "POST", body: JSON.stringify({}), timeoutMs: 20_000 }
  );
  return normalizeCandidate(data);
}

export async function generateStrategies(
  form: GeneratorFormState
): Promise<GeneratorRun> {
  const data = await apiRequest<GeneratorRunResponse>("/generator/generate", {
    method: "POST",
    body: JSON.stringify(buildGenerateBody(form)),
    timeoutMs: 180_000,
  });
  return normalizeRun(data);
}

export async function fetchCalibration(): Promise<CalibrationModel> {
  const data = await apiRequest<CalibrationStatusWire>("/generator/calibration");
  return normalizeCalibration(data);
}

export async function trainCalibration(): Promise<CalibrationModel> {
  const data = await apiRequest<CalibrationStatusWire>("/generator/calibration/train", {
    method: "POST",
    body: JSON.stringify({}),
    timeoutMs: 120_000,
  });
  return normalizeCalibration(data);
}

export async function runBacktest(body: {
  underlying: string;
  startDate: string;
  endDate: string;
  popTargetPct: number;
  profitTargetPct?: number;
  maxLossPct?: number;
  capitalInr?: number;
  horizon?: GeneratorHorizon;
  direction?: GeneratorDirection;
  payoffType?: GeneratorPayoffType;
  families?: string[];
  includePaper?: boolean;
}): Promise<GeneratorBacktest> {
  const payload: Record<string, unknown> = {
    underlying: body.underlying,
    start_date: body.startDate,
    end_date: body.endDate,
    pop_target_pct: body.popTargetPct,
    horizon: body.horizon ?? "AUTO",
    direction: body.direction ?? "ALL",
    payoff_type: body.payoffType ?? "ALL",
    include_paper: Boolean(body.includePaper),
  };
  if (body.families && body.families.length > 0) payload.families = body.families;
  if (body.profitTargetPct !== undefined) payload.profit_target_pct = body.profitTargetPct;
  if (body.maxLossPct !== undefined) payload.max_loss_pct = body.maxLossPct;
  if (body.capitalInr !== undefined) payload.capital_inr = body.capitalInr;
  const data = await apiRequest<GeneratorBacktestResponse>("/generator/backtest", {
    method: "POST",
    body: JSON.stringify(payload),
    timeoutMs: 300_000,
  });
  return normalizeBacktest(data);
}

export async function explainCandidate(
  candidateId: string
): Promise<GeneratorCandidate["explanation"]> {
  const data = await apiRequest<Record<string, unknown>>(
    `/generator/candidates/${encodeURIComponent(candidateId)}/explain`,
    { method: "POST", body: JSON.stringify({}), timeoutMs: 120_000 }
  );
  const raw = asRecord(data);
  if (raw.candidate_id !== undefined || raw.legs !== undefined) {
    return normalizeCandidate(data).explanation;
  }
  const nested = raw.explanation !== undefined ? raw.explanation : data;
  return normalizeExplanation(nested);
}

export async function sendCandidateToPaper(
  candidateId: string
): Promise<{ proposalId: string | null; status: string | null; executionMode: string | null }> {
  const data = await apiRequest<{
    proposal_id?: string;
    id?: string;
    status?: string;
    execution_mode?: string;
  }>(`/generator/candidates/${encodeURIComponent(candidateId)}/send-to-paper`, {
    method: "POST",
    body: JSON.stringify({ confirmed: true }),
    timeoutMs: 120_000,
  });
  return {
    proposalId: data?.proposal_id ?? data?.id ?? null,
    status: data?.status ?? null,
    executionMode: data?.execution_mode ?? null,
  };
}

export async function saveCandidate(candidateId: string): Promise<void> {
  await apiRequest(`/generator/candidates/${encodeURIComponent(candidateId)}/save`, {
    method: "POST",
    body: JSON.stringify({ saved: true }),
  });
}

export async function unsaveCandidate(candidateId: string): Promise<void> {
  await apiRequest(`/generator/candidates/${encodeURIComponent(candidateId)}/save`, {
    method: "DELETE",
  });
}

export async function shadowWatchCandidate(candidateId: string): Promise<{ duplicate: boolean }> {
  const data = await apiRequest<{ duplicate?: boolean }>(
    `/generator/candidates/${encodeURIComponent(candidateId)}/shadow-watch`,
    { method: "POST", body: JSON.stringify({ confirmed: true }) }
  );
  return { duplicate: Boolean(data?.duplicate) };
}
