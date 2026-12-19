/**
 * Runtime API contracts for money-path payloads (Phase D6).
 *
 * The backend serializes Decimal money fields as numeric strings
 * (`str(Decimal)`), so money fields are validated as numeric strings —
 * a drifted field (object, boolean, "N/A", missing) fails loudly here
 * instead of rendering as a silent wrong number or a masked bug.
 * Unknown fields pass through untouched (`.passthrough()`), so additive
 * backend changes never break the UI; only the fields the UI trades on
 * are pinned.
 *
 * A parse failure throws an ApiError with operator-safe copy; callers
 * already render that through PanelError / notice banners, so bad data
 * surfaces as an honest error, never as fabricated numbers.
 */

import { z } from "zod";
import { ApiError, apiRequest, type ApiRequestOptions } from "@/lib/api";

const NUMERIC_STRING_RE = /^-?\d+(\.\d+)?([eE][+-]?\d+)?$/;

/** Decimal money/price field exactly as the backend emits it: "1234.50". */
export const numericString = z
  .string()
  .regex(NUMERIC_STRING_RE, "expected a numeric string");

/** Numeric value that may arrive as a number or a numeric string (Greeks, ratios). */
export const numericValue = z.union([
  z.number().finite(),
  numericString,
]);

const nullableNumericString = numericString.nullable().optional();
const nullableNumericValue = numericValue.nullable().optional();

/* ------------------------------------------------------------ approvals */

export const ProposalLegSchema = z
  .object({
    trading_symbol: z.string(),
    side: z.string(),
    quantity: z.number(),
    price: numericString,
  })
  .passthrough();

export const ProposalRowSchema = z
  .object({
    id: z.string(),
    execution_mode: z.string(),
    underlying_name: z.string(),
    trading_symbol: z.string(),
    expiry_date: z.string(),
    strike_price: numericString,
    option_type: z.string(),
    side: z.string(),
    quantity: z.number(),
    order_type: z.string(),
    proposed_entry_price: numericString,
    stop_loss_price: numericString,
    target_price: numericString,
    max_loss_inr: numericString,
    estimated_margin_inr: numericString,
    margin_is_estimated: z.boolean(),
    estimated_charges_inr: numericString,
    reward_to_risk: numericString,
    legs_payload: z.array(ProposalLegSchema).optional(),
    is_multi_leg: z.boolean().optional(),
    expires_at: z.string(),
    binding_hash: z.string(),
    status: z.string(),
    mobile_review: z
      .object({
        max_loss_inr: numericString,
        max_profit_inr: numericString.nullable(),
        net_expectancy_inr: numericString.nullable(),
        expectancy_to_max_loss_ratio: z.number().nullable(),
        breakevens: z.array(numericString),
        payoff_preview: z.array(
          z.object({ spot: z.number(), pnl_inr: z.number() }).passthrough()
        ),
        requires_mfa_step_up: z.boolean(),
      })
      .passthrough()
      .optional(),
    /** Structured condor-roll block (C4); shape owned by CondorRollPanel. */
    adjustment: z.record(z.string(), z.unknown()).nullable().optional(),
    analysis_snapshot: z
      .object({
        strategy_code: z.string().optional(),
        holding_mode: z.string().optional(),
        product_type: z.string().optional(),
        explanation: z.string().optional(),
        contradictory_evidence: z.array(z.string()).optional(),
        validation_status: z.string().optional(),
        adjustment: z.record(z.string(), z.unknown()).nullable().optional(),
        adjustment_rule: z.string().optional(),
        source_basket_id: z.string().optional(),
        trigger_reason: z.string().optional(),
      })
      .passthrough()
      .optional()
      .default({}),
  })
  .passthrough();

export const ApprovalsListSchema = z.array(ProposalRowSchema);

/* ------------------------------------------------------------ positions */

export const PositionRowSchema = z
  .object({
    id: z.string(),
    basket_id: z.string().nullable().optional(),
    underlying_name: z.string().optional(),
    strategy_code: z.string().optional(),
    holding_mode: z.string().optional(),
    trading_symbol: z.string(),
    side: z.string(),
    quantity: z.number(),
    lot_size: z.number().optional(),
    average_entry_price: numericString,
    current_price: numericString,
    initial_stop_loss_price: nullableNumericString,
    stop_loss_price: nullableNumericString,
    target_price: nullableNumericString,
    trailing_sl_pct: nullableNumericString,
    realized_pnl_inr: numericString,
    unrealized_pnl_inr: numericString,
    status: z.string(),
    exit_reason: z.string().nullable().optional(),
    opened_at: z.string().optional(),
    closed_at: z.string().nullable().optional(),
    expiry_date: z.string().nullable().optional(),
    delta: nullableNumericValue,
    theta: nullableNumericValue,
    gamma: nullableNumericValue,
    vega: nullableNumericValue,
    margin_inr: nullableNumericString,
    iv_pct: nullableNumericValue,
  })
  .passthrough();

export const PositionsListSchema = z.array(PositionRowSchema);

/* --------------------------------------------------------------- orders */

export const OrderRowSchema = z
  .object({
    id: z.string(),
    trading_symbol: z.string(),
    side: z.string(),
    quantity: z.number(),
    filled_quantity: z.number(),
    status: z.string(),
    created_at: z.string(),
    broker_order_id: z.string().nullable().optional(),
    order_type: z.string().optional(),
    average_fill_price: nullableNumericString,
    product_type: z.string().optional(),
    rejection_reason: z.string().nullable().optional(),
  })
  .passthrough();

export const OrdersListSchema = z.array(OrderRowSchema);

/* ----------------------------------------------------------------- risk */

export const RiskStatusSchema = z
  .object({
    capital_inr: numericString,
    kill_switch_active: z.boolean(),
    open_positions: z.number(),
    max_simultaneous_positions: z.number(),
    daily_loss_limit_inr: numericString,
    weekly_loss_limit_inr: numericString,
    consecutive_losses: z.number(),
    daily_lockout_triggered: z.boolean(),
    weekly_lockout_triggered: z.boolean(),
    allow_naked_short: z.boolean(),
    allow_averaging_losers: z.boolean(),
    live_safety_review_required: z.boolean().optional(),
    live_safety_incident_reason: z.string().nullable().optional(),
    live_safety_incident_at: z.string().nullable().optional(),
    live_safety_reviewed_at: z.string().nullable().optional(),
    drawdown_ladder: z
      .object({
        daily_pnl_pct: numericString.optional(),
        weekly_pnl_pct: numericString.optional(),
        size_multiplier: numericString.optional(),
        peak_drawdown_pct: numericString.optional(),
        reasons: z.array(z.string()).optional(),
      })
      .passthrough()
      .optional(),
  })
  .passthrough();

export const RiskLimitsSchema = z
  .object({
    capital_inr: numericString,
    profile_tier: z.string().optional(),
    pending_risk_limits: z.record(z.string(), z.unknown()).nullable().optional(),
    pending_limits_effective_date: z.string().nullable().optional(),
    loosening_deferred: z.boolean().optional(),
    tier_change: z
      .object({ from: z.string(), to: z.string() })
      .passthrough()
      .nullable()
      .optional(),
    risk_per_trade_pct: numericString,
    scalping_risk_pct: numericString.optional(),
    intraday_risk_pct: numericString.optional(),
    swing_risk_pct: numericString.optional(),
    max_risk_per_trade_pct: numericString,
    daily_loss_limit_pct: numericString,
    weekly_loss_limit_pct: numericString,
    max_simultaneous_positions: z.number(),
    consecutive_loss_pause_count: z.number(),
    max_open_exposure_pct: numericString,
    max_bid_ask_spread_pct: numericString,
    allow_naked_short: z.boolean(),
    allow_averaging_losers: z.boolean(),
    kill_switch_active: z.boolean(),
  })
  .passthrough();

/* ------------------------------------------------------- dashboard money */

export const DashboardOverviewSchema = z
  .object({
    provenance: z.string(),
    trading_mode: z.string(),
    live_execution_enabled: z.boolean(),
    total_capital_inr: numericString,
    available_funds_inr: numericString,
    today_realized_pnl_inr: numericString,
    unrealized_pnl_inr: numericString,
    weekly_pnl_inr: numericString,
    max_drawdown_pct: numericString,
    daily_loss_remaining_inr: numericString,
    open_positions_count: z.number(),
    pending_approvals_count: z.number(),
    kill_switch_active: z.boolean(),
    market_regime: z.string(),
    broker_status: z.string(),
    ai_service_status: z.string(),
    data_freshness: z.string().optional(),
    latest_quote_ts_ist: z.string().nullable().optional(),
    timestamp_ist: z.string(),
  })
  .passthrough();

/* -------------------------------------------------------- shadow summary */

/**
 * Raw shadow-summary payload. The normalizer in shadowData.ts is already
 * defensive about *missing* fields (they render "Unavailable"); this
 * schema pins the *types* of the money/count fields when present, so a
 * drifted type (object/boolean where a number belongs) fails loudly
 * instead of being silently coerced to null.
 */
const shadowExpectancyRow = z
  .object({
    strategy_code: z.string().optional(),
    market_regime: z.string().optional(),
    n_settled: nullableNumericValue,
    expectancy_r: nullableNumericValue,
    expectancy_inr: nullableNumericValue,
    win_rate: nullableNumericValue,
    profit_factor_r: nullableNumericValue,
  })
  .passthrough();

export const ShadowSummaryRawSchema = z
  .object({
    total_candidates: nullableNumericValue,
    by_status: z.record(z.string(), numericValue).optional(),
    by_decision: z.record(z.string(), z.unknown()).optional(),
    expectancy_by_strategy_regime: z.array(shadowExpectancyRow).optional(),
    calibration: z
      .object({
        settled_outcomes: nullableNumericValue,
        min_required: nullableNumericValue,
        active: z.boolean().nullable().optional(),
        brier_skill: nullableNumericValue,
      })
      .passthrough()
      .optional(),
    validation: z
      .object({
        shadow_days: nullableNumericValue,
        settled_trades: nullableNumericValue,
        net_expectancy_r: nullableNumericValue,
        net_expectancy_inr: nullableNumericValue,
        max_drawdown_pct: nullableNumericValue,
        max_drawdown_r: nullableNumericValue,
      })
      .passthrough()
      .optional(),
    scalp_gate: z
      .array(
        z
          .object({
            strategy_code: z.string().optional(),
            settled_samples: nullableNumericValue,
            required_samples: nullableNumericValue,
            net_expectancy_per_lot_inr: nullableNumericValue,
            proven: z.boolean().nullable().optional(),
          })
          .passthrough()
      )
      .optional(),
  })
  .passthrough();

/* ------------------------------------------------------------- plumbing */

/**
 * Parse `data` against `schema`; on failure log the issue summary and
 * throw an ApiError the UI renders as an honest panel error. The parsed
 * value keeps unknown fields (passthrough), so callers can treat it as
 * the payload they already type against.
 */
export function parseApiPayload<T>(schema: z.ZodType<unknown>, data: unknown, label: string): T {
  const result = schema.safeParse(data);
  if (result.success) return result.data as T;
  const issues = result.error.issues
    .slice(0, 5)
    .map((i) => `${i.path.join(".") || "(root)"}: ${i.message}`)
    .join("; ");
  // Console only: the operator sees the honest message, support gets detail.
  console.error(`[api-schema] ${label} failed validation: ${issues}`);
  throw new ApiError(
    "The server returned data in an unexpected format, so it was not displayed. Please retry — if this persists, the backend may have changed.",
    0,
    "SCHEMA_MISMATCH",
    `${label}: ${issues}`
  );
}

/** apiRequest + zod validation for money-path endpoints. */
export async function apiRequestParsed<T>(
  path: string,
  schema: z.ZodType<unknown>,
  options: ApiRequestOptions = {}
): Promise<T> {
  const data = await apiRequest<unknown>(path, options);
  return parseApiPayload<T>(schema, data, path);
}
