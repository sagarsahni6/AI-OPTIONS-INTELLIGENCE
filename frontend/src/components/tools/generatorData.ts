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

export type GeneratorSource = "LIVE" | "RECORDED";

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
}

export interface GeneratorFormErrors {
  popTargetPct?: string;
  profitTargetPct?: string;
  maxLossPct?: string;
  capitalInr?: string;
  underlying?: string;
  source?: string;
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

  return errors;
}

export function buildGenerateBody(form: GeneratorFormState): Record<string, unknown> {
  const body: Record<string, unknown> = {
    underlying: form.underlying,
    pop_target_pct: form.popTargetPct,
    source: form.source,
  };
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
  PROFIT_TARGET_NOT_MET: "Maximum profit does not reach your profit target",
  MAX_LOSS_ABOVE_LIMIT: "Maximum loss is above your max-loss limit",
  ILLIQUID_LEG: "One or more legs are too illiquid (wide spread or low open interest)",
  STALE_CHAIN: "The live option chain is stale, so generation was refused",
  NO_RECORDED_CHAIN: "No recorded option chain snapshot is available",
  CANDIDATE_NOT_ACTIONABLE: "This candidate is not actionable and cannot be sent to paper",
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

export interface GeneratorAdjustmentModel {
  action: string | null;
  triggers: Array<{
    spot: number | null;
    spotShockPct: number | null;
    reason: string | null;
    popPct: number | null;
    netDelta: number | null;
  }>;
  estCostInr: number | null;
  newMaxLossInr: number | null;
  newPopPct: number | null;
  note: string | null;
}

export interface GeneratorCandidate {
  candidateId: string;
  rank: number | null;
  label: string;
  family: string;
  catalogCode: string;
  direction: string;
  actionable: boolean;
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
    heatBeforePct: number | null;
    heatAfterPct: number | null;
    sameDirectionOpen: boolean | null;
    scorePenalty: number | null;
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
  };
  calibration: CalibrationModel;
  regime: {
    labRegime: string | null;
    realizedVolPct: number | null;
    calibrated: boolean | null;
  };
  portfolio: {
    openPositions: number | null;
    heatBeforePct: number | null;
  };
  candidates: GeneratorCandidate[];
  pareto: ParetoPointModel[];
  evaluatedCount: number | null;
  actionableCount: number | null;
  generatedAt: string | null;
}

export interface GeneratorBacktest {
  runId: string | null;
  status: string;
  underlying: string | null;
  startDate: string | null;
  endDate: string | null;
  evaluatedCount: number | null;
  settledCount: number | null;
  folds: Array<{
    fold: string;
    expiryDate: string | null;
    n: number | null;
    winRatePct: number | null;
    meanR: number | null;
    predictedPopPct: number | null;
    realizedWinRatePct: number | null;
  }>;
  buckets: CalibrationModel["buckets"];
  evPredictedInr: number | null;
  evRealisedInr: number | null;
  caveats: string[];
  message: string | null;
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
  const triggersRaw = Array.isArray(raw.triggers) ? raw.triggers : [];
  const triggers = triggersRaw.map((entry) => {
    const t = asRecord(entry);
    return {
      spot: num(pick(t, ["spot", "trigger_spot"])),
      spotShockPct: num(pick(t, ["spot_shock_pct"])),
      reason: str(pick(t, ["reason"])) || null,
      popPct: num(pick(t, ["pop_pct", "pop_rank_pct"])),
      netDelta: num(pick(t, ["net_delta", "delta"])),
    };
  });
  // Single-trigger shape fallback.
  if (triggers.length === 0 && raw.trigger_spot !== undefined) {
    triggers.push({
      spot: num(raw.trigger_spot),
      spotShockPct: num(pick(raw, ["trigger_spot_shock_pct"])),
      reason: str(pick(raw, ["trigger_reason"])) || null,
      popPct: null,
      netDelta: null,
    });
  }
  return {
    action: str(pick(raw, ["action"])) || null,
    triggers,
    estCostInr: num(pick(raw, ["est_cost_inr", "estimated_cost_inr"])),
    newMaxLossInr: num(pick(raw, ["new_max_loss_inr"])),
    newPopPct: num(pick(raw, ["new_pop_pct"])),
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
    actionable: boolOrNull(pick(raw, ["actionable"])) ?? false,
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
            heatBeforePct: num(pick(portfolioRaw, ["heat_before_pct"])),
            heatAfterPct: num(pick(portfolioRaw, ["heat_after_pct"])),
            sameDirectionOpen: boolOrNull(pick(portfolioRaw, ["same_direction_open"])),
            scorePenalty: num(pick(portfolioRaw, ["score_penalty"])),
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
    },
    calibration: normalizeCalibration(raw.calibration),
    regime: {
      labRegime: str(pick(regime, ["lab_regime"])) || null,
      realizedVolPct: num(pick(regime, ["realized_vol_pct"])),
      calibrated: boolOrNull(pick(regime, ["calibrated"])),
    },
    portfolio: {
      openPositions: num(pick(portfolio, ["open_positions"])),
      heatBeforePct: num(pick(portfolio, ["heat_before_pct"])),
    },
    candidates,
    pareto,
    evaluatedCount: num(pick(raw, ["evaluated_count"])),
    actionableCount: num(pick(raw, ["actionable_count"])),
    generatedAt: str(pick(raw, ["generated_at"])) || null,
  };
}

export function normalizeBacktest(value: unknown): GeneratorBacktest {
  const raw = asRecord(value);
  const report = asRecord(raw.backtest_report);
  const foldsRaw = Array.isArray(raw.folds)
    ? raw.folds
    : Array.isArray(report.folds)
      ? report.folds
      : [];
  const bucketsSource = raw.buckets ?? report.buckets;
  const caveatsSource = raw.caveats ?? report.caveats;

  return {
    runId: str(pick(raw, ["run_id", "id"])) || null,
    status: str(pick(raw, ["status"]), "UNKNOWN"),
    underlying: str(pick(raw, ["underlying", "underlying_name"])) || null,
    startDate: str(pick(raw, ["start_date"])) || null,
    endDate: str(pick(raw, ["end_date"])) || null,
    evaluatedCount: num(pick(raw, ["evaluated_count"])),
    settledCount: num(pick(raw, ["settled_count"])),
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
        predictedPopPct: num(pick(f, ["predicted_pop_pct", "mean_predicted_pop_pct"])),
        realizedWinRatePct: num(
          pick(f, ["realized_win_rate_pct", "realised_win_rate_pct", "win_rate_pct"])
        ),
      };
    }),
    buckets: normalizeCalibration({ buckets: bucketsSource }).buckets,
    evPredictedInr: num(pick(raw, ["ev_predicted_inr"])),
    evRealisedInr: num(pick(raw, ["ev_realised_inr", "ev_realized_inr"])),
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

/* ------------------------------------------------------------------- fetch */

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
}): Promise<GeneratorBacktest> {
  const payload: Record<string, unknown> = {
    underlying: body.underlying,
    start_date: body.startDate,
    end_date: body.endDate,
    pop_target_pct: body.popTargetPct,
  };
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
  // The endpoint may return the full candidate payload or just the
  // explanation object; accept both without inventing fields.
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
    body: JSON.stringify({}),
  });
}

export async function shadowWatchCandidate(candidateId: string): Promise<void> {
  await apiRequest(`/generator/candidates/${encodeURIComponent(candidateId)}/shadow-watch`, {
    method: "POST",
    body: JSON.stringify({ confirmed: true }),
  });
}
