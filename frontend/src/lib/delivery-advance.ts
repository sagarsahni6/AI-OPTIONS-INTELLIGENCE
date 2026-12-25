/**
 * Equity Delivery (CNC) advanced-upgrade contracts + pure helpers (Layer 7).
 *
 * Types mirror the /equity-delivery advance API exactly. All formatting /
 * tone / progress logic lives here as pure functions so it is unit-testable
 * without rendering; components only compose them.
 *
 * Honesty rules baked in:
 * - Missing numbers render "Unavailable"/"—", never a fabricated 0.
 * - Paper results are always labelled paper; expectancy in R is the
 *   headline metric, win rate is secondary context.
 * - Live CNC stays locked until paper proof is met — helpers never
 *   upgrade a locked state.
 */

export type UniverseTier = "CORE" | "MOMENTUM" | "WATCH_ONLY";
export type PlanStatus = "WAITING" | "TRIGGERED" | "ENTERED" | "EXPIRED" | "INVALIDATED";
export type PlanStatusFilter = PlanStatus | "ALL";
export type LadderState = "NORMAL" | "HALF_SIZE" | "PAUSED";

export interface DeliveryPlan {
  id: string;
  signal_id: string | null;
  symbol: string;
  sector: string;
  horizon: string;
  universe_tier: UniverseTier;
  status: PlanStatus;
  trigger_price: number;
  entry_zone_low: number;
  entry_zone_high: number;
  no_chase_price: number;
  stop_loss: number;
  target_1: number;
  target_2: number;
  suggested_qty: number;
  risk_inr: number;
  reward_risk_t1: number;
  reward_risk_t2: number;
  atr_14: number;
  rs_rank_pct: number | null;
  regime_state: string;
  accumulation_flag: boolean;
  actionable: boolean;
  veto_reasons: string[];
  valid_until: string;
  sessions_waiting: number;
  created_at: string;
  live_ltp: number | null;
  distance_to_trigger_pct: number | null;
}

export interface PlansResponse {
  plans: DeliveryPlan[];
  count: number;
}

export interface PortfolioRisk {
  capital_inr: number;
  capital_is_example: boolean;
  heat_pct: number;
  heat_cap_pct: number;
  deployed_pct: number;
  cash_reserve_pct: number;
  cash_reserve_min_pct: number;
  open_positions: number;
  max_positions: number;
  drawdown_pct: number;
  ladder_state: LadderState;
  size_multiplier: number;
  sector_risk: Array<{ sector: string; risk_pct: number; cap_pct: number }>;
  correlation_warnings: string[];
  regime: { state: string; size_multiplier: number; reasons: string[] };
}

export interface JournalTrade {
  id: string;
  symbol: string;
  sector: string;
  entry_date: string;
  exit_date: string | null;
  entry_price: number;
  exit_price: number | null;
  qty: number;
  r_multiple: number | null;
  return_pct: number | null;
  pnl_inr: number;
  mae_pct: number | null;
  mfe_pct: number | null;
  hold_sessions: number;
  exit_reason: string | null;
  setup_type: string;
  plan_vs_actual_slippage_pct: number | null;
}

export interface JournalResponse {
  trades: JournalTrade[];
  summary: {
    total_trades: number;
    expectancy_r: number;
    win_rate_pct: number;
    profit_factor: number;
    avg_r_win: number;
    avg_r_loss: number;
    max_drawdown_pct: number;
    by_setup: Array<{ setup_type: string; trades: number; expectancy_r: number }>;
  };
}

export interface PaperProof {
  criteria: Array<{ key: string; label: string; met: boolean; current: string; required: string }>;
  all_met: boolean;
  live_locked: boolean;
  live_lock_reasons: string[];
  paper_trades: number;
  weeks_span: number;
  expectancy_r: number;
  max_drawdown_pct: number;
}

export interface WalkForwardResult {
  total_trades: number;
  expectancy_r: number;
  win_rate_pct: number;
  profit_factor: number;
  max_drawdown_pct: number;
  proven: boolean;
  caveats: string[];
  by_factor_bucket: Array<{ bucket: string; trades: number; expectancy_r: number }>;
  by_regime: Array<{ regime: string; trades: number; expectancy_r: number }>;
  trades: Array<{
    symbol: string;
    entry_date: string;
    exit_date: string;
    r_multiple: number;
    exit_reason: string;
  }>;
}

export interface UniverseResponse {
  tiers: { CORE: number; MOMENTUM: number; WATCH_ONLY: number };
  surveillance_source_status: string;
  candidates: Array<{
    symbol: string;
    sector: string;
    tier: string;
    median_turnover_cr: number | null;
    delivery_volume_ok: boolean | null;
    surveillance: boolean | null;
    veto_reasons: string[];
  }>;
}

export interface PositionLadder {
  t1_booked: boolean;
  t2_booked: boolean;
  breakeven_locked: boolean;
  sessions_held: number;
  time_stop_sessions_left: number;
}

/* ------------------------------------------------------------ tones */

export type AdvanceTone = "profit" | "loss" | "warn" | "info" | "neutral" | "paper";

export function planStatusTone(status: PlanStatus): AdvanceTone {
  switch (status) {
    case "WAITING":
      return "info";
    case "TRIGGERED":
      return "warn";
    case "ENTERED":
      return "profit";
    case "EXPIRED":
    case "INVALIDATED":
      return "neutral";
  }
}

export function planStatusLabel(status: PlanStatus): string {
  switch (status) {
    case "WAITING":
      return "Waiting for trigger";
    case "TRIGGERED":
      return "Triggered";
    case "ENTERED":
      return "Entered";
    case "EXPIRED":
      return "Expired";
    case "INVALIDATED":
      return "Invalidated";
  }
}

/** Expired/invalidated plans render muted; waiting plans stay prominent. */
export function isPlanMuted(status: PlanStatus): boolean {
  return status === "EXPIRED" || status === "INVALIDATED";
}

export function tierTone(tier: string | null | undefined): AdvanceTone {
  switch ((tier ?? "").toUpperCase()) {
    case "CORE":
      return "profit";
    case "MOMENTUM":
      return "info";
    case "WATCH_ONLY":
      return "warn";
    default:
      return "neutral";
  }
}

export function tierLabel(tier: string | null | undefined): string {
  switch ((tier ?? "").toUpperCase()) {
    case "CORE":
      return "Core";
    case "MOMENTUM":
      return "Momentum";
    case "WATCH_ONLY":
      return "Watch only";
    default:
      return tier ? String(tier) : "Tier n/a";
  }
}

/** Heat tone: >=100% of cap is loss, >=75% warn, else profit/neutral. */
export function heatTone(heatPct: number, capPct: number): AdvanceTone {
  if (!Number.isFinite(heatPct) || !Number.isFinite(capPct) || capPct <= 0) return "neutral";
  const ratio = heatPct / capPct;
  if (ratio >= 1) return "loss";
  if (ratio >= 0.75) return "warn";
  return "profit";
}

/** Bar width % clamped to 0–100; non-finite inputs give 0 (empty track, honest). */
export function barWidthPct(value: number, cap: number): number {
  if (!Number.isFinite(value) || !Number.isFinite(cap) || cap <= 0) return 0;
  return Math.min(100, Math.max(0, (value / cap) * 100));
}

export function ladderStateTone(state: LadderState): AdvanceTone {
  switch (state) {
    case "NORMAL":
      return "profit";
    case "HALF_SIZE":
      return "warn";
    case "PAUSED":
      return "loss";
  }
}

export function ladderStateCopy(state: LadderState, sizeMultiplier: number): string {
  const mult = Number.isFinite(sizeMultiplier) ? ` Size multiplier ${sizeMultiplier.toFixed(2)}×.` : "";
  switch (state) {
    case "NORMAL":
      return `Drawdown ladder NORMAL — full planned size permitted.${mult}`;
    case "HALF_SIZE":
      return `Drawdown ladder HALF SIZE — new entries are sized down until drawdown recovers.${mult}`;
    case "PAUSED":
      return `Drawdown ladder PAUSED — new entries are blocked until drawdown recovers.${mult}`;
  }
}

/* -------------------------------------------------------- formatting */

/** "+1.25R" / "-0.80R" / "0.00R"; null/non-finite → "—". */
export function formatR(value: number | null | undefined, decimals = 2): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  const sign = value > 0 ? "+" : value < 0 ? "-" : "";
  return `${sign}${Math.abs(value).toFixed(decimals)}R`;
}

export function rTone(value: number | null | undefined): AdvanceTone {
  if (value === null || value === undefined || !Number.isFinite(value)) return "neutral";
  if (value > 0) return "profit";
  if (value < 0) return "loss";
  return "neutral";
}

/** "+2.4%" / "-1.1%"; null/non-finite → "—". */
export function formatPct(value: number | null | undefined, decimals = 1, signed = true): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  const sign = signed && value > 0 ? "+" : "";
  return `${sign}${value.toFixed(decimals)}%`;
}

/** "RS 87" (top-decile style percentile rank); null → "RS n/a". */
export function formatRsRank(rsRankPct: number | null | undefined): string {
  if (rsRankPct === null || rsRankPct === undefined || !Number.isFinite(rsRankPct)) return "RS n/a";
  return `RS ${Math.round(rsRankPct)}`;
}

export function rsTone(rsRankPct: number | null | undefined): AdvanceTone {
  if (rsRankPct === null || rsRankPct === undefined || !Number.isFinite(rsRankPct)) return "neutral";
  if (rsRankPct >= 80) return "profit";
  if (rsRankPct >= 50) return "info";
  return "warn";
}

/**
 * Distance-to-trigger copy. Negative distance (price below trigger for a
 * buy plan) reads "2.3% below trigger"; at/above reads "at/above trigger".
 */
export function distanceCopy(distancePct: number | null | undefined): string {
  if (distancePct === null || distancePct === undefined || !Number.isFinite(distancePct)) {
    return "Distance n/a";
  }
  if (distancePct >= 0) return "At/above trigger";
  return `${Math.abs(distancePct).toFixed(1)}% below trigger`;
}

/** "Valid until 23 Dec 2026" from an ISO date/datetime; unparseable → raw/—. */
export function validUntilCopy(iso: string | null | undefined): string {
  if (!iso) return "Valid until —";
  const ms = new Date(iso).getTime();
  if (!Number.isFinite(ms)) return `Valid until ${iso}`;
  const formatted = new Intl.DateTimeFormat("en-IN", {
    timeZone: "Asia/Kolkata",
    day: "2-digit",
    month: "short",
    year: "numeric",
  }).format(new Date(ms));
  return `Valid until ${formatted}`;
}

/** Sessions-waiting copy with correct singular/plural. */
export function sessionsWaitingCopy(sessions: number): string {
  if (!Number.isFinite(sessions) || sessions < 0) return "Sessions waiting n/a";
  if (sessions === 0) return "New plan";
  return sessions === 1 ? "Waiting 1 session" : `Waiting ${sessions} sessions`;
}

/* ------------------------------------------------------------ ladder */

export interface LadderProgress {
  /** 0–3: breakeven lock counts after T1; T2 is the final rung. */
  rungsDone: number;
  rungsTotal: number;
  pct: number;
  label: string;
  timeStopUrgent: boolean;
}

export function ladderProgress(ladder: PositionLadder | null | undefined): LadderProgress | null {
  if (!ladder) return null;
  const rungsDone = (ladder.t1_booked ? 1 : 0) + (ladder.breakeven_locked ? 1 : 0) + (ladder.t2_booked ? 1 : 0);
  const parts: string[] = [];
  parts.push(ladder.t1_booked ? "T1 booked" : "T1 pending");
  parts.push(ladder.breakeven_locked ? "Breakeven locked" : "Breakeven not locked");
  parts.push(ladder.t2_booked ? "T2 booked" : "T2 pending");
  const left = ladder.time_stop_sessions_left;
  const timeStopUrgent = Number.isFinite(left) && left <= 2;
  parts.push(
    Number.isFinite(left)
      ? left <= 0
        ? "Time stop due"
        : `Time stop in ${left} session${left === 1 ? "" : "s"}`
      : "Time stop n/a"
  );
  return {
    rungsDone,
    rungsTotal: 3,
    pct: Math.round((rungsDone / 3) * 100),
    label: parts.join(" · "),
    timeStopUrgent,
  };
}

/* ------------------------------------------------------------- plans */

/** Sort: WAITING first (closest to trigger first), then TRIGGERED/ENTERED, muted last. */
export function sortPlans(plans: DeliveryPlan[]): DeliveryPlan[] {
  const rank: Record<PlanStatus, number> = {
    WAITING: 0,
    TRIGGERED: 1,
    ENTERED: 2,
    EXPIRED: 3,
    INVALIDATED: 4,
  };
  return [...plans].sort((a, b) => {
    const byRank = rank[a.status] - rank[b.status];
    if (byRank !== 0) return byRank;
    const da = a.distance_to_trigger_pct;
    const db = b.distance_to_trigger_pct;
    if (da !== null && db !== null) return Math.abs(da) - Math.abs(db);
    if (da !== null) return -1;
    if (db !== null) return 1;
    return a.symbol.localeCompare(b.symbol);
  });
}

/** One-line plan summary for list rows / aria labels. */
export function planSummary(plan: DeliveryPlan): string {
  const parts = [
    `${plan.symbol} ${planStatusLabel(plan.status).toLowerCase()}`,
    `trigger ₹${plan.trigger_price}`,
    `risk ₹${plan.risk_inr}`,
    `R:R T1 ${plan.reward_risk_t1} / T2 ${plan.reward_risk_t2}`,
  ];
  if (!plan.actionable) parts.push("not actionable");
  return parts.join(", ");
}

/** Actionable plans first within the same status for scanner-style lists. */
export function actionableFirst<T extends { actionable?: boolean | null }>(items: T[]): T[] {
  return [...items].sort((a, b) => Number(b.actionable === true) - Number(a.actionable === true));
}

/* --------------------------------------------------------- journal */

/** Expectancy headline copy — R first, sample size always attached. */
export function expectancyHeadline(expectancyR: number, trades: number): string {
  const n = Number.isFinite(trades) ? trades : 0;
  return `${formatR(expectancyR)} expectancy over ${n} trade${n === 1 ? "" : "s"}`;
}

/** Small-sample honesty note; empty string once the sample is meaningful. */
export function sampleCaveat(trades: number): string {
  if (!Number.isFinite(trades) || trades <= 0) return "No settled trades yet — nothing to conclude.";
  if (trades < 20) return `Only ${trades} settled trade${trades === 1 ? "" : "s"} — too few to conclude anything; treat every number here as noise until the sample grows.`;
  if (trades < 50) return `${trades} settled trades — early signal only; keep collecting paper evidence.`;
  return "";
}

/* ------------------------------------------------------- paper proof */

/** "3 of 5 criteria met" + lock copy. Never claims live is available while locked. */
export function paperProofHeadline(proof: PaperProof): string {
  const met = proof.criteria.filter((c) => c.met).length;
  const total = proof.criteria.length;
  if (proof.live_locked) {
    return `Live CNC locked — paper proof in progress (${met} of ${total} criteria met).`;
  }
  if (proof.all_met) {
    return `All ${total} paper-proof criteria met — live CNC still requires your explicit enablement and password confirmation.`;
  }
  return `Paper proof: ${met} of ${total} criteria met.`;
}

export function proofProgressPct(proof: PaperProof): number {
  if (proof.criteria.length === 0) return 0;
  return Math.round((proof.criteria.filter((c) => c.met).length / proof.criteria.length) * 100);
}

/* ------------------------------------------------------ walk-forward */

/** Proven badge copy; only true when the backend says proven. */
export function provenCopy(result: WalkForwardResult): { label: string; tone: AdvanceTone } {
  if (result.proven) {
    return { label: "Walk-forward proven (paper evidence)", tone: "profit" };
  }
  return { label: "Not proven — keep collecting evidence", tone: "warn" };
}
