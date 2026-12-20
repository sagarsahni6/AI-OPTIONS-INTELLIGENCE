/**
 * AI Trade Review Coach data contracts + defensive normalization.
 *
 * Mirrors shadowData.ts: every numeric field may arrive as a number, a
 * numeric string, or be absent. Missing values stay `null` and render as
 * "Unavailable" — the coach never fabricates a number the backend did not
 * record (MAE, basket MFE, unmatched positions stay honestly unavailable).
 */

import { apiRequest } from "@/lib/api";
import type {
  CoachRuleStatus,
  TradeReviewResponse,
  WeeklyCoachReport,
} from "@/types/v2";

/* ------------------------------------------------------------------ types */

export interface CoachRule {
  rule: string;
  label: string;
  status: CoachRuleStatus;
  detail: string;
}

export interface CoachFactsView {
  isBasket: boolean;
  legCount: number | null;
  side: string | null;
  entryPrice: number | null;
  exitPrice: number | null;
  quantity: number | null;
  plannedEntry: number | null;
  plannedStop: number | null;
  plannedTarget: number | null;
  plannedRiskInr: number | null;
  plannedRr: number | null;
  actualRiskInr: number | null;
  maxHoldingMinutes: number | null;
  holdMinutes: number | null;
  entryDeviationPct: number | null;
  exitReason: string | null;
  mfeR: number | null;
  mfeUnavailableReason: string | null;
  maeUnavailableReason: string | null;
  slippageVsMidInr: number | null;
  slippageApprox: boolean;
  chargesInr: number | null;
  costTotalInr: number | null;
  netPnlInr: number | null;
  grossPnlInr: number | null;
  rMultiple: number | null;
  regime: string | null;
  eligibleRegimes: string[] | null;
  matchQuality: string | null;
  legs: Array<{
    symbol: string;
    side: string;
    quantity: number | null;
    entryPrice: number | null;
    exitPrice: number | null;
  }>;
}

export interface TradeReview {
  id: string;
  journalId: string;
  status: string;
  degraded: boolean;
  tags: string[];
  tagsKnown: boolean;
  narrative: string | null;
  observations: string[];
  nextAction: string | null;
  groundingStatus: string;
  modelId: string | null;
  generatedAt: string | null;
  cached: boolean;
  facts: CoachFactsView;
  rules: CoachRule[];
  dataGaps: string[];
}

export interface CoachHabitView {
  tag: string;
  label: string;
  trades: number;
  totalR: number | null;
  totalPnlInr: number | null;
  avoidableCostInr: number | null;
}

export interface CoachSetupView {
  strategyCode: string;
  n: number;
  winRate: number | null;
  expectancyInr: number | null;
  avgR: number | null;
}

export interface CoachTrendView {
  weekStart: string;
  trades: number;
  passRate: number | null;
}

export interface WeeklyCoach {
  days: number;
  tradesReviewed: number;
  overallPassRate: number | null;
  netPnlInr: number | null;
  totalR: number | null;
  habits: CoachHabitView[];
  setups: CoachSetupView[];
  trend: CoachTrendView[];
}

/* ---------------------------------------------------------------- helpers */

type Raw = Record<string, unknown>;

function asRecord(value: unknown): Raw {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Raw)
    : {};
}

/** Finite number or null — accepts numeric strings, rejects everything else. */
export function num(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function strOrNull(value: unknown): string | null {
  return typeof value === "string" && value.trim() !== "" ? value : null;
}

function strList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((v): v is string => typeof v === "string" && v.trim() !== "");
}

/* ------------------------------------------------------------ tag/rule copy */

const TAG_COPY: Record<string, string> = {
  CHASED_ENTRY: "Chased entry",
  OVERSIZED: "Oversized",
  STOP_NOT_RESPECTED: "Stop not respected",
  EARLY_EXIT: "Exited early",
  HELD_PAST_TIME_STOP: "Held past time stop",
  TRADED_AGAINST_REGIME: "Traded against regime",
  COST_DRAG_HIGH: "High cost drag",
  NONE: "No mistakes found",
};

export function tagLabel(tag: string): string {
  const key = tag.trim().toUpperCase();
  if (TAG_COPY[key]) return TAG_COPY[key];
  const words = key.toLowerCase().replaceAll("_", " ").trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : tag;
}

const RULE_COPY: Record<string, string> = {
  ENTRY_WITHIN_PLAN: "Entry within plan",
  SIZE_WITHIN_PLAN: "Size within plan",
  STOP_RESPECTED: "Stop respected",
  TARGET_DISCIPLINE: "Target discipline",
  TIME_STOP_RESPECTED: "Time stop respected",
  REGIME_ALIGNMENT: "Regime alignment",
  COST_DRAG: "Cost drag",
};

export function ruleLabel(rule: string): string {
  const key = rule.trim().toUpperCase();
  if (RULE_COPY[key]) return RULE_COPY[key];
  const words = key.toLowerCase().replaceAll("_", " ").trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : rule;
}

/** Signed R with words so colour is never the only signal. */
export function formatR(value: number | null, decimals = 2): string {
  if (value === null) return "Unavailable";
  const sign = value > 0 ? "+" : value < 0 ? "−" : "";
  return `${sign}${Math.abs(value).toFixed(decimals)}R`;
}

/* ------------------------------------------------------------ normalization */

function normalizeRule(value: unknown): CoachRule {
  const raw = asRecord(value);
  const rule = strOrNull(raw.rule) ?? "UNKNOWN_RULE";
  const statusRaw = strOrNull(raw.status)?.toUpperCase();
  const status: CoachRuleStatus =
    statusRaw === "PASS" || statusRaw === "FAIL" ? statusRaw : "UNKNOWN";
  return {
    rule,
    label: ruleLabel(rule),
    status,
    detail: strOrNull(raw.detail) ?? "No detail recorded for this check.",
  };
}

function normalizeFacts(value: unknown): CoachFactsView {
  const raw = asRecord(value);
  const legsRaw = Array.isArray(raw.legs) ? raw.legs : [];
  return {
    isBasket: raw.is_basket === true,
    legCount: num(raw.leg_count),
    side: strOrNull(raw.side),
    entryPrice: num(raw.entry_price),
    exitPrice: num(raw.exit_price),
    quantity: num(raw.quantity),
    plannedEntry: num(raw.planned_entry),
    plannedStop: num(raw.planned_stop),
    plannedTarget: num(raw.planned_target),
    plannedRiskInr: num(raw.planned_risk_inr),
    plannedRr: num(raw.planned_rr),
    actualRiskInr: num(raw.actual_risk_inr),
    maxHoldingMinutes: num(raw.max_holding_minutes),
    holdMinutes: num(raw.hold_minutes),
    entryDeviationPct: num(raw.entry_deviation_pct),
    exitReason: strOrNull(raw.exit_reason),
    mfeR: num(raw.mfe_r),
    mfeUnavailableReason: strOrNull(raw.mfe_unavailable_reason),
    maeUnavailableReason: strOrNull(raw.mae_unavailable_reason),
    slippageVsMidInr: num(raw.slippage_vs_mid_inr),
    slippageApprox: raw.slippage_approx === true,
    chargesInr: num(raw.charges_inr),
    costTotalInr: num(raw.cost_total_inr),
    netPnlInr: num(raw.net_pnl_inr),
    grossPnlInr: num(raw.gross_pnl_inr),
    rMultiple: num(raw.r_multiple),
    regime: strOrNull(raw.market_regime),
    eligibleRegimes: Array.isArray(raw.eligible_regimes)
      ? strList(raw.eligible_regimes)
      : null,
    matchQuality: strOrNull(raw.match_quality),
    legs: legsRaw.map((leg) => {
      const row = asRecord(leg);
      return {
        symbol: strOrNull(row.trading_symbol) ?? "—",
        side: strOrNull(row.side) ?? "—",
        quantity: num(row.quantity),
        entryPrice: num(row.entry_price),
        exitPrice: num(row.exit_price),
      };
    }),
  };
}

export function normalizeTradeReview(value: unknown): TradeReview | null {
  const raw = asRecord(value);
  // GET /review wraps the payload as { review: ... | null }.
  const inner = "review" in raw ? raw.review : value;
  if (inner === null || inner === undefined) return null;
  const review = asRecord(inner) as Partial<TradeReviewResponse> & Raw;
  if (!strOrNull(review.id) && !strOrNull(review.journal_id)) return null;
  const metrics = asRecord(review.metrics);
  const status = strOrNull(review.status) ?? "DEGRADED";
  return {
    id: strOrNull(review.id) ?? "",
    journalId: strOrNull(review.journal_id) ?? "",
    status,
    degraded: status !== "COMPLETED",
    tags: strList(review.tags),
    tagsKnown: review.tags_known !== false,
    narrative: strOrNull(review.narrative),
    observations: strList(review.observations),
    nextAction: strOrNull(review.next_action),
    groundingStatus: strOrNull(review.grounding_status) ?? "NOT_CHECKED",
    modelId: strOrNull(review.model_id),
    generatedAt: strOrNull(review.generated_at),
    cached: review.cached === true,
    facts: normalizeFacts(metrics.facts),
    rules: (Array.isArray(metrics.rules) ? metrics.rules : []).map(normalizeRule),
    dataGaps: strList(metrics.data_gaps),
  };
}

export function normalizeWeeklyCoach(value: unknown): WeeklyCoach {
  const raw = asRecord(value) as Partial<WeeklyCoachReport> & Raw;
  const headline = asRecord(raw.headline);
  const habitsRaw = Array.isArray(raw.costliest_habits) ? raw.costliest_habits : [];
  const setupsRaw = Array.isArray(raw.per_setup) ? raw.per_setup : [];
  const trendRaw = Array.isArray(raw.adherence_trend) ? raw.adherence_trend : [];
  return {
    days: num(raw.days) ?? 28,
    tradesReviewed: num(headline.trades_reviewed) ?? 0,
    overallPassRate: num(headline.overall_pass_rate),
    netPnlInr: num(headline.net_pnl_inr),
    totalR: num(headline.total_r),
    habits: habitsRaw.map((entry) => {
      const row = asRecord(entry);
      const tag = strOrNull(row.tag) ?? "UNKNOWN";
      return {
        tag,
        label: tagLabel(tag),
        trades: num(row.trades) ?? 0,
        totalR: num(row.total_r),
        totalPnlInr: num(row.total_pnl_inr),
        avoidableCostInr: num(row.avoidable_cost_inr),
      };
    }),
    setups: setupsRaw.map((entry) => {
      const row = asRecord(entry);
      return {
        strategyCode: strOrNull(row.strategy_code) ?? "—",
        n: num(row.n) ?? 0,
        winRate: num(row.win_rate),
        expectancyInr: num(row.expectancy_inr),
        avgR: num(row.avg_r),
      };
    }),
    trend: trendRaw.map((entry) => {
      const row = asRecord(entry);
      return {
        weekStart: strOrNull(row.week_start) ?? "—",
        trades: num(row.trades) ?? 0,
        passRate: num(row.pass_rate),
      };
    }),
  };
}

/* ------------------------------------------------------------------- fetch */

export async function fetchTradeReview(journalId: string): Promise<TradeReview | null> {
  const data = await apiRequest<unknown>(`/journal/${encodeURIComponent(journalId)}/review`);
  return normalizeTradeReview(data);
}

export async function generateTradeReview(
  journalId: string,
  regenerate = false
): Promise<TradeReview> {
  const qs = regenerate ? "?regenerate=true" : "";
  // NIM narrative can take a while; explicit long timeout instead of
  // widening the shared long-operation path regex in lib/api.
  const data = await apiRequest<unknown>(
    `/journal/${encodeURIComponent(journalId)}/review${qs}`,
    { method: "POST", timeoutMs: 180_000 }
  );
  const review = normalizeTradeReview(data);
  if (!review) throw new Error("Coach review response was empty");
  return review;
}

export async function fetchWeeklyCoach(days = 28): Promise<WeeklyCoach> {
  const data = await apiRequest<unknown>(`/journal/coach/weekly?days=${days}`, {
    timeoutMs: 120_000,
  });
  return normalizeWeeklyCoach(data);
}
