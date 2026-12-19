/**
 * Shadow-ledger data contracts + defensive normalization (Phase C: C1/C2/C8).
 *
 * The backend payloads are coded to defensively: every numeric field may
 * arrive as a number, a numeric string, or be absent while the parallel
 * backend work lands. Missing values stay `null` and render as
 * "Unavailable" — never a fabricated default.
 */

import { apiRequest } from "@/lib/api";
import { ShadowSummaryRawSchema, parseApiPayload } from "@/lib/schemas";

/* ------------------------------------------------------------------ types */

export interface ExpectancyRow {
  strategyCode: string;
  marketRegime: string;
  nSettled: number | null;
  expectancyR: number | null;
  expectancyInr: number | null;
  /** 0–1 fraction when present. */
  winRate: number | null;
  profitFactorR: number | null;
}

export interface DecisionStats {
  decision: string;
  nSettled: number | null;
  expectancyR: number | null;
  expectancyInr: number | null;
  winRate: number | null;
  profitFactorR: number | null;
}

export interface VetoQuality {
  vetoedN: number | null;
  /** 0–1 fraction: P(R < 0 | vetoed). */
  vetoPrecision: number | null;
  /** −mean R of vetoed candidates; positive means vetoes saved money. */
  vetoValueR: number | null;
  vetoedExpectancyR: number | null;
  byDecision: DecisionStats[];
}

export interface CalibrationState {
  settledOutcomes: number | null;
  minRequired: number;
  active: boolean | null;
  method: string | null;
  brierSkill: number | null;
  trainedAt: string | null;
}

export interface GateProgress {
  current: number | null;
  required: number;
  /** null = cannot be judged yet (honest Unavailable, not "failed"). */
  met: boolean | null;
}

export interface ValidationState {
  shadowDays: number | null;
  /** Executed paper trades (SETTLED + executed) — the count the gates judge. */
  settledTrades: number | null;
  /** All settled ledger rows, including never-executed counterfactuals. */
  settledTotal: number | null;
  netExpectancyR: number | null;
  netExpectancyInr: number | null;
  maxDrawdownPct: number | null;
  maxDrawdownR: number | null;
  /** Backend explanation when drawdown % cannot be computed (gate fails closed). */
  drawdownNote: string | null;
  gates: {
    days: GateProgress;
    trades: GateProgress;
    expectancyPositive: boolean | null;
    drawdownOk: boolean | null;
  };
  allGatesMet: boolean;
  /** True when any gate value had to be derived client-side (backend block absent). */
  derived: boolean;
}

export interface ShadowSummary {
  totalCandidates: number | null;
  byStatus: Record<string, number>;
  byDecision: Record<string, number>;
  expectancy: ExpectancyRow[];
  veto: VetoQuality;
  calibration: CalibrationState;
  validation: ValidationState;
  scalpGate: ScalpGateRow[];
}

/** Small-account scalp/0DTE unlock progress for one gated strategy. */
export interface ScalpGateRow {
  strategyCode: string;
  settledSamples: number | null;
  requiredSamples: number;
  netExpectancyPerLotInr: number | null;
  proven: boolean | null;
}

export interface ShadowCandidate {
  id: string;
  candidateRef: string | null;
  source: string | null;
  underlying: string;
  strategyCode: string;
  marketRegime: string;
  direction: string;
  decision: string;
  status: string;
  executed: boolean | null;
  vetoReasons: string[];
  entryRuleFailures: string[];
  expectedValueInr: number | null;
  probOfProfitPct: number | null;
  maxLossPerLotInr: number | null;
  suggestedLots: number | null;
  spotPrice: number | null;
  entryTs: string | null;
  rMultiple: number | null;
  netPnlInr: number | null;
  chargesInr: number | null;
  slippageInr: number | null;
  exitReason: string | null;
}

export interface CandidatesPage {
  items: ShadowCandidate[];
  total: number;
  limit: number;
  offset: number;
}

export interface CandidateFilters {
  decision?: string;
  status?: string;
  strategyCode?: string;
  underlying?: string;
  limit: number;
  offset: number;
}

export interface StrategyShadowStatus {
  strategyCode: string;
  eligible: boolean | null;
  lifecycleMode: string | null;
  shadowDays: number | null;
  requiredShadowDays: number | null;
  shadowTrades: number | null;
  requiredShadowTrades: number | null;
  shadowNetExpectancyInr: number | null;
  blockers: string[];
}

export interface CalibrateResult {
  trained: boolean | null;
  active: boolean | null;
  method: string | null;
  brierSkill: number | null;
  nTrain: number | null;
  nHoldout: number | null;
  trainedAt: string | null;
  reason: string | null;
  message: string | null;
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

function countRecord(value: unknown): Record<string, number> {
  const out: Record<string, number> = {};
  for (const [k, v] of Object.entries(asRecord(value))) {
    const n = num(v);
    if (n !== null) out[k] = n;
  }
  return out;
}

/** Normalize a 0–1 fraction or a 0–100 percent into a 0–1 fraction. */
function fraction(value: unknown): number | null {
  const n = num(value);
  if (n === null) return null;
  return Math.abs(n) > 1 ? n / 100 : n;
}

/* ------------------------------------------------------- veto/code copy */

const CODE_COPY: Record<string, string> = {
  COST_COVERAGE_TOO_LOW: "Costs + slippage too high vs target profit",
  EXPECTANCY_UNAVAILABLE: "Expectancy unavailable — not enough settled evidence yet",
  CALIBRATED_EV_BELOW_HURDLE: "Calibrated expected value below hurdle",
  INSUFFICIENT_SETTLED_OUTCOMES: "Not enough settled outcomes yet",
  NON_POSITIVE_SHADOW_EXPECTANCY: "Shadow expectancy not positive after costs",
  NO_RECORDED_BACKTEST_BASELINE: "No recorded (non-synthetic) backtest baseline",
  NON_POSITIVE_BACKTEST_EXPECTANCY: "Backtest baseline expectancy not positive",
  CAPITAL_INFEASIBLE: "Capital infeasible at current account size",
  KILL_SWITCH_ACTIVE: "Kill switch active",
  DAILY_LOSS_LIMIT: "Daily loss limit reached",
  WEEKLY_LOSS_LIMIT: "Weekly loss limit reached",
  MAX_POSITIONS_REACHED: "Maximum simultaneous positions reached",
  LOW_LIQUIDITY: "Liquidity too low",
  WIDE_SPREAD: "Bid–ask spread too wide",
  REGIME_MISMATCH: "Market regime does not fit this strategy",
  EVENT_RISK: "Event risk window",
  LOW_QUALITY_SCORE: "Quality score below threshold",
  NEGATIVE_EXPECTED_VALUE: "Expected value not positive after costs",
  REWARD_TO_RISK_TOO_LOW: "Reward-to-risk too low",
};

/** Human-readable label for a machine code; unknown codes are title-cased, never dropped. */
export function humaniseCode(code: string): string {
  const key = code.trim().toUpperCase();
  if (CODE_COPY[key]) return CODE_COPY[key];
  if (key.startsWith("SHADOW_WINDOW_UNDER_")) {
    return `Shadow window under ${key.replace("SHADOW_WINDOW_UNDER_", "").replace("_DAYS", "")} days`;
  }
  if (key.startsWith("SHADOW_TRADES_UNDER_")) {
    return `Fewer than ${key.replace("SHADOW_TRADES_UNDER_", "")} shadow trades`;
  }
  if (key.startsWith("SHADOW_BACKTEST_DIVERGENCE_GE_")) {
    return `Shadow vs backtest divergence ≥ ${key.replace("SHADOW_BACKTEST_DIVERGENCE_GE_", "").replace("PCT", "")}%`;
  }
  const words = key.toLowerCase().replaceAll("_", " ").trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : code;
}

/**
 * Render one veto / entry-rule entry readably. Entries may be plain code
 * strings or objects carrying a code plus numeric detail — the detail is
 * kept, the raw enum is title-cased only as a last resort.
 */
export function describeReason(entry: unknown): string {
  if (typeof entry === "string") {
    const trimmed = entry.trim();
    if (!trimmed) return "";
    // "CODE: detail" or "CODE — detail" shapes keep both halves.
    const sep = trimmed.search(/[:—–-]\s/);
    if (/^[A-Z][A-Z0-9_]{2,}$/.test(trimmed)) return humaniseCode(trimmed);
    if (sep > 0 && /^[A-Z][A-Z0-9_]+$/.test(trimmed.slice(0, sep).trim())) {
      const code = trimmed.slice(0, sep).trim();
      const detail = trimmed.slice(sep + 1).trim().replace(/^[-—–:]\s*/, "");
      return detail ? `${humaniseCode(code)} (${detail})` : humaniseCode(code);
    }
    return trimmed;
  }
  const raw = asRecord(entry);
  const code = str(pick(raw, ["code", "reason_code", "veto_code", "rule", "name"]));
  const message = str(pick(raw, ["message", "detail", "description", "reason", "text"]));
  if (code && message) return `${humaniseCode(code)} (${message})`;
  if (code) return humaniseCode(code);
  if (message) return message;
  return "";
}

function reasonList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.map(describeReason).filter((s) => s !== "");
}

/* ------------------------------------------------------------ normalization */

function normalizeExpectancyRow(value: unknown): ExpectancyRow {
  const raw = asRecord(value);
  return {
    strategyCode: str(pick(raw, ["strategy_code", "strategy", "code"]), "Unknown strategy"),
    marketRegime: str(pick(raw, ["market_regime", "regime"]), "Unknown regime"),
    nSettled: num(pick(raw, ["n_settled", "n", "settled_n", "count", "trades", "settled_trades"])),
    expectancyR: num(pick(raw, ["expectancy_r", "expectancyR", "mean_r", "avg_r"])),
    expectancyInr: num(pick(raw, ["expectancy_inr", "expectancyInr", "mean_inr"])),
    winRate: fraction(pick(raw, ["win_rate", "win_rate_pct", "winRate"])),
    profitFactorR: num(pick(raw, ["profit_factor_r", "profit_factor", "pf_r"])),
  };
}

function normalizeDecisionStats(decision: string, value: unknown): DecisionStats {
  // by_decision values may be plain counts or full group-stat objects.
  if (typeof value === "number" || typeof value === "string") {
    return {
      decision,
      nSettled: num(value),
      expectancyR: null,
      expectancyInr: null,
      winRate: null,
      profitFactorR: null,
    };
  }
  const raw = asRecord(value);
  return {
    decision,
    nSettled: num(pick(raw, ["n_settled", "n", "count", "settled_n", "trades"])),
    expectancyR: num(pick(raw, ["expectancy_r", "mean_r"])),
    expectancyInr: num(pick(raw, ["expectancy_inr", "mean_inr"])),
    winRate: fraction(pick(raw, ["win_rate", "win_rate_pct"])),
    profitFactorR: num(pick(raw, ["profit_factor_r", "profit_factor"])),
  };
}

function gateProgress(raw: unknown, fallbackRequired: number): GateProgress {
  const gate = asRecord(raw);
  const current = num(pick(gate, ["current", "value", "n"]));
  const required = num(pick(gate, ["required", "target", "min"])) ?? fallbackRequired;
  const metRaw = boolOrNull(pick(gate, ["met", "passed", "ok"]));
  return {
    current,
    required,
    met: metRaw ?? (current === null ? null : current >= required),
  };
}

function deriveValidation(
  rawSummary: Raw,
  expectancy: ExpectancyRow[],
  byStatus: Record<string, number>,
  settledOutcomes: number | null
): ValidationState {
  const raw = asRecord(rawSummary.validation);
  const gatesRaw = asRecord(raw.gates);

  // Settled trades: validation block → calibration count → status count → group sum.
  // Fallback sources count counterfactual settled candidates, not only
  // executed paper trades, so any fallback use must mark the state
  // derived (S4) — a partial validation block must not silently pass
  // the 50-trade gate on counterfactual counts.
  const groupSettled = expectancy.reduce((acc, r) => acc + (r.nSettled ?? 0), 0);
  const settledFromBlock = num(pick(raw, ["settled_trades", "settled_n", "trades"]));
  const settledTrades =
    settledFromBlock ??
    settledOutcomes ??
    (byStatus.SETTLED !== undefined ? byStatus.SETTLED : null) ??
    (groupSettled > 0 ? groupSettled : null);

  // Expectancy: validation block → n-weighted mean of strategy×regime groups.
  const weighted = (pickValue: (r: ExpectancyRow) => number | null): number | null => {
    let total = 0;
    let weight = 0;
    for (const row of expectancy) {
      const v = pickValue(row);
      if (v !== null && row.nSettled !== null && row.nSettled > 0) {
        total += v * row.nSettled;
        weight += row.nSettled;
      }
    }
    return weight > 0 ? total / weight : null;
  };
  const expectancyRFromBlock = num(pick(raw, ["net_expectancy_r", "expectancy_r"]));
  const expectancyInrFromBlock = num(pick(raw, ["net_expectancy_inr", "expectancy_inr"]));
  const netExpectancyR = expectancyRFromBlock ?? weighted((r) => r.expectancyR);
  const netExpectancyInr = expectancyInrFromBlock ?? weighted((r) => r.expectancyInr);

  const derived =
    rawSummary.validation === undefined ||
    (settledFromBlock === null && settledTrades !== null) ||
    (expectancyRFromBlock === null && netExpectancyR !== null) ||
    (expectancyInrFromBlock === null && netExpectancyInr !== null);

  const shadowDays = num(pick(raw, ["shadow_days", "days"]));
  const maxDrawdownPct = num(pick(raw, ["max_drawdown_pct", "drawdown_pct"]));
  const maxDrawdownR = num(pick(raw, ["max_drawdown_r", "drawdown_r"]));

  const daysGate = gateProgress(gatesRaw.days, 42);
  if (daysGate.current === null && shadowDays !== null) {
    daysGate.current = shadowDays;
    daysGate.met = shadowDays >= daysGate.required;
  }
  const tradesGate = gateProgress(gatesRaw.trades, 50);
  if (tradesGate.current === null && settledTrades !== null) {
    tradesGate.current = settledTrades;
    tradesGate.met = settledTrades >= tradesGate.required;
  }
  const expectancyPositive =
    boolOrNull(pick(gatesRaw, ["expectancy_positive", "expectancyPositive"])) ??
    (netExpectancyR === null ? null : netExpectancyR > 0);
  const drawdownOk =
    boolOrNull(pick(gatesRaw, ["drawdown_ok", "drawdownOk"])) ??
    (maxDrawdownPct === null ? null : Math.abs(maxDrawdownPct) < 8);

  const allGatesMet =
    boolOrNull(pick(raw, ["all_gates_met", "allGatesMet"])) ??
    (daysGate.met === true &&
      tradesGate.met === true &&
      expectancyPositive === true &&
      drawdownOk === true);

  return {
    shadowDays: daysGate.current ?? shadowDays,
    settledTrades: tradesGate.current ?? settledTrades,
    settledTotal:
      num(pick(raw, ["settled_total"])) ??
      (byStatus.SETTLED !== undefined ? byStatus.SETTLED : null) ??
      settledTrades,
    netExpectancyR,
    netExpectancyInr,
    maxDrawdownPct,
    maxDrawdownR,
    drawdownNote: str(pick(raw, ["drawdown_note"])) || null,
    gates: { days: daysGate, trades: tradesGate, expectancyPositive, drawdownOk },
    allGatesMet,
    derived,
  };
}

export function normalizeSummary(value: unknown): ShadowSummary {
  const raw = asRecord(value);
  const byStatus = countRecord(raw.by_status);
  const byDecision = countRecord(raw.by_decision);
  const expectancyRaw = Array.isArray(raw.expectancy_by_strategy_regime)
    ? raw.expectancy_by_strategy_regime
    : [];
  const expectancy = expectancyRaw.map(normalizeExpectancyRow);

  const vetoRaw = asRecord(raw.veto_precision);
  const byDecisionStats = Object.entries(asRecord(vetoRaw.by_decision)).map(([d, v]) =>
    normalizeDecisionStats(d, v)
  );
  const veto: VetoQuality = {
    vetoedN: num(pick(vetoRaw, ["vetoed_n", "vetoed_count", "n_vetoed"])),
    vetoPrecision: fraction(pick(vetoRaw, ["veto_precision", "precision", "veto_precision_pct"])),
    vetoValueR: num(pick(vetoRaw, ["veto_value_r", "veto_value"])),
    vetoedExpectancyR: num(pick(vetoRaw, ["vetoed_expectancy_r", "vetoed_mean_r"])),
    byDecision: byDecisionStats,
  };

  const calRaw = asRecord(raw.calibration);
  const calibration: CalibrationState = {
    settledOutcomes:
      num(pick(calRaw, ["settled_outcomes", "settled_n", "n_settled"])) ??
      (byStatus.SETTLED !== undefined ? byStatus.SETTLED : null),
    minRequired: num(pick(calRaw, ["min_required", "min_settled", "required"])) ?? 200,
    active: boolOrNull(pick(calRaw, ["active", "is_active"])),
    method: str(pick(calRaw, ["method"])) || null,
    brierSkill: num(pick(calRaw, ["brier_skill", "brierSkill"])),
    trainedAt: str(pick(calRaw, ["trained_at", "trainedAt"])) || null,
  };

  const scalpGateRaw = Array.isArray(raw.scalp_gate) ? raw.scalp_gate : [];
  const scalpGate: ScalpGateRow[] = scalpGateRaw.map((entry) => {
    const row = asRecord(entry);
    return {
      strategyCode: str(pick(row, ["strategy_code", "strategy"]), "—"),
      settledSamples: num(pick(row, ["settled_samples", "n_settled", "samples"])),
      requiredSamples: num(pick(row, ["required_samples", "required"])) ?? 30,
      netExpectancyPerLotInr: num(
        pick(row, ["net_expectancy_per_lot_inr", "net_expectancy_inr"])
      ),
      proven: boolOrNull(pick(row, ["proven", "shadow_proven"])),
    };
  });

  return {
    totalCandidates: num(pick(raw, ["total_candidates", "total"])),
    byStatus,
    byDecision,
    expectancy,
    veto,
    calibration,
    validation: deriveValidation(raw, expectancy, byStatus, calibration.settledOutcomes),
    scalpGate,
  };
}

export function normalizeCandidate(value: unknown): ShadowCandidate {
  const raw = asRecord(value);
  const idRaw = pick(raw, ["id", "candidate_ref", "candidate_id"]);
  return {
    id: idRaw === undefined ? "" : String(idRaw),
    candidateRef: str(pick(raw, ["candidate_ref", "candidate_id"])) || null,
    source: str(pick(raw, ["source"])) || null,
    underlying: str(pick(raw, ["underlying_name", "underlying", "symbol"]), "—"),
    strategyCode: str(pick(raw, ["strategy_code", "strategy"]), "—"),
    marketRegime: str(pick(raw, ["market_regime", "regime"]), "—"),
    direction: str(pick(raw, ["direction"]), "—"),
    decision: str(pick(raw, ["decision"]), "—").toUpperCase(),
    status: str(pick(raw, ["status"]), "—").toUpperCase(),
    executed: boolOrNull(pick(raw, ["executed", "was_executed"])),
    vetoReasons: reasonList(pick(raw, ["veto_reasons", "vetoes"])),
    entryRuleFailures: reasonList(pick(raw, ["entry_rule_failures", "entry_failures"])),
    expectedValueInr: num(pick(raw, ["expected_value_inr", "ev_inr", "expected_value"])),
    probOfProfitPct: num(pick(raw, ["prob_of_profit_pct", "pop_pct", "prob_of_profit"])),
    maxLossPerLotInr: num(pick(raw, ["max_loss_per_lot_inr", "max_loss_inr"])),
    suggestedLots: num(pick(raw, ["suggested_lots", "lots"])),
    spotPrice: num(pick(raw, ["spot_price", "spot"])),
    entryTs: str(pick(raw, ["entry_ts", "created_at", "entry_time", "generated_at"])) || null,
    rMultiple: num(pick(raw, ["r_multiple", "rMultiple", "realized_r", "outcome_r", "settled_r"])),
    netPnlInr: num(
      pick(raw, [
        "net_pnl_inr",
        "net_pnl",
        "pnl_inr",
        "realized_pnl_inr",
        "counterfactual_pnl_inr",
        "settlement_pnl_inr",
        "outcome_pnl_inr",
      ])
    ),
    chargesInr: num(pick(raw, ["charges_inr", "charges"])),
    slippageInr: num(pick(raw, ["slippage_inr", "slippage"])),
    exitReason: str(pick(raw, ["exit_reason"])) || null,
  };
}

export function normalizeCandidatesPage(value: unknown, filters: CandidateFilters): CandidatesPage {
  const raw = asRecord(value);
  const itemsRaw = Array.isArray(value)
    ? value
    : Array.isArray(raw.items)
      ? raw.items
      : Array.isArray(raw.candidates)
        ? raw.candidates
        : Array.isArray(raw.rows)
          ? raw.rows
          : [];
  const items = itemsRaw.map(normalizeCandidate);
  return {
    items,
    total: num(pick(raw, ["total", "total_count", "count"])) ?? items.length,
    limit: num(pick(raw, ["limit"])) ?? filters.limit,
    offset: num(pick(raw, ["offset"])) ?? filters.offset,
  };
}

export function normalizeShadowStatuses(value: unknown): StrategyShadowStatus[] {
  const list = Array.isArray(value)
    ? value
    : Array.isArray(asRecord(value).items)
      ? (asRecord(value).items as unknown[])
      : [];
  return list.map((entry) => {
    const raw = asRecord(entry);
    return {
      strategyCode: str(pick(raw, ["strategy_code", "strategy", "code"]), "—"),
      eligible:
        boolOrNull(pick(raw, ["eligible_for_live_promotion", "live_eligible", "stored_live_eligible"])),
      lifecycleMode: str(pick(raw, ["lifecycle_mode", "stored_lifecycle_mode"])) || null,
      shadowDays: num(pick(raw, ["shadow_days", "days"])),
      requiredShadowDays: num(pick(raw, ["required_shadow_days"])),
      shadowTrades: num(pick(raw, ["shadow_trades", "trades"])),
      requiredShadowTrades: num(pick(raw, ["required_shadow_trades"])),
      shadowNetExpectancyInr: num(pick(raw, ["shadow_net_expectancy_inr", "net_expectancy_inr"])),
      blockers: reasonList(pick(raw, ["blockers", "blocking_reasons"])),
    };
  });
}

export function normalizeCalibrateResult(value: unknown): CalibrateResult {
  const raw = asRecord(value);
  return {
    trained: boolOrNull(pick(raw, ["trained", "success", "ok"])),
    active: boolOrNull(pick(raw, ["active", "is_active"])),
    method: str(pick(raw, ["method"])) || null,
    brierSkill: num(pick(raw, ["brier_skill"])),
    nTrain: num(pick(raw, ["n_train", "train_n"])),
    nHoldout: num(pick(raw, ["n_holdout", "holdout_n"])),
    trainedAt: str(pick(raw, ["trained_at"])) || null,
    reason: str(pick(raw, ["reason", "code"])) || null,
    message: str(pick(raw, ["message", "detail"])) || null,
  };
}

/* ------------------------------------------------------------------- fetch */

export async function fetchShadowSummary(): Promise<ShadowSummary> {
  const data = await apiRequest<unknown>("/strategies/shadow/summary");
  parseApiPayload(ShadowSummaryRawSchema, data, "/strategies/shadow/summary");
  return normalizeSummary(data);
}

export async function fetchShadowCandidates(filters: CandidateFilters): Promise<CandidatesPage> {
  const qs = new URLSearchParams();
  if (filters.decision && filters.decision !== "ALL") qs.set("decision", filters.decision);
  if (filters.status && filters.status !== "ALL") qs.set("status", filters.status);
  if (filters.strategyCode && filters.strategyCode !== "ALL")
    qs.set("strategy_code", filters.strategyCode);
  if (filters.underlying && filters.underlying !== "ALL") qs.set("underlying", filters.underlying);
  qs.set("limit", String(filters.limit));
  qs.set("offset", String(filters.offset));
  const data = await apiRequest<unknown>(`/strategies/shadow/candidates?${qs.toString()}`);
  return normalizeCandidatesPage(data, filters);
}

export async function fetchShadowStatuses(): Promise<StrategyShadowStatus[]> {
  const data = await apiRequest<unknown>("/strategies/shadow-status");
  return normalizeShadowStatuses(data);
}

export async function runCalibration(): Promise<CalibrateResult> {
  const data = await apiRequest<unknown>("/strategies/shadow/calibrate", {
    method: "POST",
    timeoutMs: 120_000,
  });
  return normalizeCalibrateResult(data);
}

/** Decisions the ledger records (see backend decision_for_record). */
export const SHADOW_DECISIONS = ["TAKEN", "VETOED", "WAIT", "CAPITAL_INFEASIBLE"] as const;

export const SHADOW_STATUSES = ["OPEN", "SETTLED", "EXPIRED_NO_DATA"] as const;
