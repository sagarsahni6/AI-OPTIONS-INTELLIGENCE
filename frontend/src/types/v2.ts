import type { DataProvenance } from "@/types/trading";

/**
 * How an AI component's output affects trading decisions (H24). The label is
 * rendered as text next to every agent/model so influence is never implied
 * by colour or position alone.
 */
export type AgentInfluence = "LIVE_INFLUENCING" | "SHADOW" | "ADVISORY" | "OFF";

export const AGENT_INFLUENCE_LABELS: Record<AgentInfluence, string> = {
  LIVE_INFLUENCING: "Live-influencing",
  SHADOW: "Shadow — recorded, does not affect decisions",
  ADVISORY: "Advisory — reduced weight",
  OFF: "Off — no influence",
};

/** Quorum/agreement diagnostics as emitted by the AI pipeline gate. */
export interface GateDiagnosticsMeta {
  quorum_ok?: boolean;
  quorum_pct?: number;
  non_degraded_count?: number;
  primary_count?: number;
  min_quorum?: number;
  missing_mandatory?: string[];
  consensus_strong?: boolean;
  min_agreement_required?: number;
  agreement_pct?: number;
  weighted_score?: number;
  disagreements?: string[];
  hard_blockers?: string[];
  block_reasons?: string[];
  degraded_agents?: string[];
}

/** LightGBM meta-model prediction provenance (M24). All fields optional:
 * render "Unavailable" for anything the payload does not carry. */
export interface MlPredictionMeta {
  win_prob_pct?: number;
  raw_prob?: number;
  model_active?: boolean;
  model_version?: string;
  oos_roc_auc?: number | null;
  brier_score?: number | null;
  quality_delta?: number;
  shadow_mode?: boolean;
  shadow_win_prob_pct?: number | null;
  promotion_blockers?: string[];
  training_window?: string | null;
  trained_at?: string | null;
  sample_count?: number | null;
  top_drivers?: Array<{ feature?: string; impact_logit?: number; direction?: string }>;
}

/** RAG trade-memory analog provenance (M24). */
export interface TradeMemoryMeta {
  corpus?: string;
  external_tips_excluded?: boolean;
  analog_count?: number;
  analog_win_rate_pct?: number | null;
  analog_avg_pnl_inr?: number | null;
  cited_trade_ids?: string[];
  lessons_summary?: string;
  analogs?: Array<Record<string, unknown>>;
}

export interface MtfTimeframeItem {
  bias: string;
  score: number;
  rsi_14: string | null;
  supertrend: string;
  above_ema20: boolean;
}

export interface MtfConfluenceResponse {
  symbol: string;
  alignment_score: number;
  bias: "BULLISH" | "BEARISH" | "NEUTRAL" | string;
  timeframes: Record<string, MtfTimeframeItem>;
}

export interface SectorItem {
  symbol: string;
  ltp: string;
  change_pct: string;
  rsi_14: string;
  supertrend: string;
  relative_strength_vs_nifty: string;
  quadrant: "LEADING" | "WEAKENING" | "IMPROVING" | "LAGGING" | string;
}

export interface SectorRotationResponse {
  as_of_utc: string;
  benchmark: string;
  sectors: SectorItem[];
  correlation_symbols: string[];
  correlation_matrix: number[][];
}

export interface VolumeProfileData {
  poc?: string | null;
  vah?: string | null;
  val?: string | null;
  price_position?: string;
}

export interface OrderFlowData {
  bid_qty_total?: number;
  ask_qty_total?: number;
  imbalance_ratio?: number;
  pressure?: string;
  bid_wall_price?: string | null;
  ask_wall_price?: string | null;
}

export interface GammaBlastSignal {
  active: boolean;
  status: "ACTIVE" | "WATCHING" | "INACTIVE" | string;
  score: number;
  direction: string;
  dte: number;
  dte_eligible: boolean;
  time_window_ok: boolean;
  window_label: string;
  in_afternoon_expiry_window: boolean;
  exempt_midday_chop: boolean;
  has_breakout: boolean;
  volume_ok: boolean;
  volume_ratio: number | null;
  accelerators_met: string[];
  accelerators_count: number;
  wall_short_covering_count: number;
  call_short_covering_count: number;
  put_short_covering_count: number;
  rolling_short_covering_count?: number;
  rolling_oi_velocity_ok?: boolean | null;
  strike_gex_aligned?: boolean;
  next_wall_clear?: boolean;
  convexity_efficiency?: number | null;
  convexity_ok?: boolean;
  synthetic_basis_pct?: number | null;
  skew_aligned?: boolean | null;
  adx_rising?: boolean | null;
  vwap_stretch_ok?: boolean;
  mtf_aligned?: boolean | null;
  breadth_aligned?: boolean | null;
  accuracy_tier?: string;
  confirmations_passed?: number;
  peak_atm_gamma: number;
  structure_mode: string;
  use_debit_spread_upgrade: boolean;
  trigger_reason: string;
}

export interface ScreenerItem {
  underlying_name: string;
  spot_price: string;
  regime: string;
  bias: string;
  mtf_alignment_score: number;
  mtf_bias: string;
  pcr_oi: string | null;
  atm_iv_pct: string | null;
  hv_20_pct: string | null;
  oi_dominant_positioning: string;
  order_flow_pressure: string;
  volume_profile: VolumeProfileData | null;
  top_strategy: string | null;
  top_asset_class: string;
  top_holding_mode: string;
  top_reward_to_risk: string | null;
  top_max_loss_inr: string | null;
  capital_feasible: boolean;
  gamma_blast?: GammaBlastSignal | null;
  composite_score: number;
  status: string;
  provenance: DataProvenance;
}

export interface ScreenerResponse {
  count: number;
  asset_class: string;
  timeframe: string;
  items: ScreenerItem[];
}

export interface PortfolioHeatmapResponse {
  execution_mode: string;
  capital_inr: string;
  reserved_margin_inr: string;
  exposure_utilization_pct: string;
  open_legs_count: number;
  total_unrealized_pnl_inr: string;
  total_risk_at_sl_inr: string;
  net_greeks: {
    delta: string;
    gamma: string;
    theta_per_day: string;
    vega_per_1pct: string;
  };
  market_pulse?: {
    vix_level: number | null;
    vix_change_pct: number | null;
    vix_regime: string;
    constituent_breadth_score: number;
    constituent_bias: string;
  };
  correlation_warnings?: Array<{
    pair: string;
    correlation: number;
    warning: string;
  }>;
  by_underlying: Array<{
    underlying_name: string;
    positions: number;
    net_delta: string;
    net_theta_per_day: string;
    net_vega_per_1pct: string;
    unrealized_pnl_inr: string;
    risk_at_sl_inr: string;
  }>;
  by_holding_mode: Array<{
    holding_mode: string;
    count: number;
    mtm_inr: string;
  }>;
  stress_scenarios: Array<{
    spot_shock_pct: number;
    estimated_pnl_inr: string;
  }>;
  positions: Array<{
    id: string;
    basket_id: string | null;
    underlying_name: string;
    trading_symbol: string;
    holding_mode: string;
    side: string;
    quantity: number;
    average_entry_price: string;
    current_price: string;
    unrealized_pnl_inr: string;
    risk_at_sl_inr: string;
    delta: string;
    gamma: string;
    theta_per_day: string;
    vega_per_1pct: string;
  }>;
}

export interface FiiDiiSnapshotItem {
  id: string;
  trade_date: string;
  fii_net_cash_inr: string;
  dii_net_cash_inr: string;
  fii_index_fut_net_inr: string;
  fii_index_opt_net_inr: string;
  combined_net_inr?: string;
  fii_idx_fut_long_contracts?: number | null;
  fii_idx_fut_short_contracts?: number | null;
  fii_idx_fut_net_contracts?: number | null;
  fii_idx_opt_net_bullish_contracts?: number | null;
  participant_oi_source?: string | null;
  net_bias: string;
  source?: "NSE_AUTO" | "MANUAL";
  notes: string | null;
}

export interface IntelSyncHealth {
  last_sync_attempt_at: string | null;
  last_sync_success_at: string | null;
  last_sync_error: string | null;
  consecutive_sync_failures: number;
  stale_alert: boolean;
  stale_reason?: string | null;
}

export interface FiiPositioning {
  status: string;
  bucket: string;
  net_contracts?: number | null;
  day_change_contracts?: number | null;
  cum_5d_change_contracts?: number | null;
  net_zscore_60?: number | null;
  opt_net_bullish_contracts?: number | null;
}

export interface IntelSyncHealthResponse {
  sync_health: IntelSyncHealth;
  fii_status: string | null;
  age_trading_days: number | null;
  positioning: FiiPositioning | null;
}

export interface MarketEventItem {
  id: string;
  title: string;
  category: string;
  event_date: string;
  start_time_ist: string | null;
  end_time_ist: string | null;
  impact_level: string;
  block_new_trades: boolean;
  notes: string | null;
}

export interface MarketEventsResponse {
  event_risk_active: boolean;
  blocking_events: Array<{ id?: string; title: string; impact_level?: string }>;
  events: MarketEventItem[];
}

export interface BacktestCompareResponse {
  underlying_name: string;
  data_source: string;
  is_synthetic?: boolean;
  synthetic_warning?: string | null;
  count: number;
  results: Array<{
    strategy_code: string;
    holding_mode: string;
    asset_class: string;
    total_trades: number;
    net_pnl_inr: string;
    win_rate_pct: string;
    profit_factor: string;
    expectancy_inr: string;
    max_drawdown_pct: string;
    sharpe_ratio: string;
    sortino_ratio: string;
  }>;
}

export interface ScalingLadderItem {
  strategy_code: string;
  current_stage: "PAPER_SHADOW" | "LIVE_MICRO_1_LOT" | "LIVE_SMALL_2_3_LOTS" | "LIVE_SCALE" | string;
  current_stage_label: string;
  allowed_max_lots: number;
  lifecycle_mode: string;
  live_eligible: boolean;
  next_stage: string;
  next_allowed_lots: number;
  eligible_for_next_stage: boolean;
  blockers: string[];
  gate_progress: Record<string, unknown>;
  paper_summary: {
    trades: number;
    days: number;
    net_pnl_inr: number;
    net_expectancy_inr: number;
    win_rate_pct: number;
    max_drawdown_pct: number;
  };
  live_stage_summary: {
    trades: number;
    days: number;
    net_pnl_inr: number;
    net_expectancy_inr: number;
    win_rate_pct: number;
    max_drawdown_pct: number;
  };
  demotion: {
    demotion_window_trades: number;
    trailing_live_trades: number;
    trailing_live_expectancy_inr: number | null;
    demoted_now: boolean;
    is_demoted: boolean;
    demotion_reason: string | null;
  };
  safety_lock: {
    live_safety_review_required: boolean;
    incident_reason: string | null;
    incident_at: string | null;
    reviewed_at: string | null;
  };
  stage_entered_at: string | null;
  stage_baseline_equity_inr: string;
  ladder_enforce_live_gate: boolean;
}

export interface VrpSviDashboardResponse {
  underlying_name: string;
  spot_price: string;
  primary_expiry: string;
  atm_iv_pct: string | null;
  hv_20_pct: string | null;
  atm_vrp_pct: number | null;
  iv_percentile: string | null;
  iv_rank: string | null;
  iv_history_status: string;
  iv_history_samples: number;
  short_vol_gating: {
    short_vol_allowed: boolean;
    size_multiplier: string;
    regime_band: string;
    reason?: string;
    full_min_ivp?: number;
    half_min_ivp?: number;
  };
  primary_strike_buckets: Array<{
    bucket: string;
    contracts: number;
    mean_iv_pct: number | null;
    hv_20_pct: number | null;
    vrp_pct: number | null;
  }>;
  primary_svi: {
    expiry: string;
    fit_ok: boolean;
    params?: Record<string, number>;
    rmse_iv_pct?: number;
    skew_signal?: string;
    wing_mispricings?: Array<{
      strike_price: string;
      wing: string;
      market_iv_pct: number;
      svi_model_iv_pct: number;
      edge_pts: number;
      signal: string;
    }>;
  };
  by_expiry: Array<{
    expiry_date: string;
    atm_iv_pct: number | null;
    hv_20_pct: number | null;
    vrp_pct: number | null;
  }>;
}

export interface GexV2StrikeProfileRow {
  strike_price: string;
  ce_oi: number;
  pe_oi: number;
  call_gex_cr: number;
  put_gex_cr: number;
  net_gex_cr: number;
  ce_lot_size?: number;
  pe_lot_size?: number;
}

export interface GexV2ProfileResponse {
  version: string;
  underlying_name?: string;
  expiry_date?: string;
  spot_price?: string;
  total_net_gex_cr: number;
  gross_gex_cr?: number;
  gex_at_spot_cr?: number | null;
  gamma_flip_level: string | null;
  flip_method?: string;
  dealer_regime: string;
  intraday_bias_signal: string;
  excluded_legs?: number;
  strike_profile?: GexV2StrikeProfileRow[];
  cumulative_gamma_profile?: Array<{ spot: string; gex_cr: number }>;
  may_gate_trades: boolean;
  validation_status: string;
  zero_dte_strike_inputs: {
    iron_fly_center_strike: string | null;
    recommended_short_call_strike: string | null;
    recommended_short_put_strike: string | null;
  };
  outcome_validation?: {
    may_gate_trades: boolean;
    validation_status: string;
    sample_count: number;
    min_samples_required: number;
    gex_aligned_expectancy_inr?: number | null;
  };
}

/* ------------------------------------------------------------------ */
/* GEX Visualizer (Tool 1) — GET /tools/gex/profile | /simulate        */
/* ------------------------------------------------------------------ */

export interface GexOiWall {
  strike_price: string;
  ce_oi?: number;
  pe_oi?: number;
}

export interface GexGexWall {
  strike_price: string;
  call_gex_cr?: number;
  put_gex_cr?: number;
}

export interface GexMaxPainBlock {
  strike: string | null;
  scope: string | null;
  units: "INR" | "INDEX";
  curve: Array<{
    settle: string;
    payout_index: number;
    payout_inr: number | null;
  }>;
}

export interface GexVisualizerProfileResponse {
  underlying_name: string | null;
  expiry_date: string | null;
  available_expiries: string[];
  spot_price: string | null;
  atm_strike: string | null;
  snapshot_ts_utc: string | null;
  provenance: string | null;
  total_net_gex_cr: number | null;
  gross_gex_cr: number | null;
  gex_at_spot_cr: number | null;
  gamma_flip_level: string | null;
  flip_method: string | null;
  dealer_regime: string | null;
  intraday_bias_signal: string | null;
  excluded_legs: number | null;
  strike_profile: GexV2StrikeProfileRow[];
  cumulative_gamma_profile: Array<{ spot: string; gex_cr: number }>;
  zero_dte_strike_inputs: GexV2ProfileResponse["zero_dte_strike_inputs"] | null;
  call_wall_oi: GexOiWall | null;
  put_wall_oi: GexOiWall | null;
  call_wall_gex: GexGexWall | null;
  put_wall_gex: GexGexWall | null;
  max_pain: GexMaxPainBlock;
  gex_units: string;
  may_gate_trades: boolean;
}

export interface GexSimulationStrikeRow {
  strike_price: string;
  band: string;
  dealer_delta_now: number;
  dealer_delta_shifted: number;
  hedge_flow_units: number;
  gex_now_cr: number;
  gex_shifted_cr: number;
}

export interface GexSimulationResponse {
  status: "OK" | "UNAVAILABLE";
  reason: string | null;
  underlying_name: string | null;
  expiry_date: string | null;
  spot_price: string | null;
  snapshot_ts_utc: string | null;
  provenance: string | null;
  spot_shift_pct: number;
  spot_shifted?: number;
  t_years?: number;
  legs_used?: number;
  legs_excluded?: number;
  dealer_delta_now?: number;
  dealer_delta_shifted?: number;
  hedge_flow_units?: number;
  hedge_flow_inr?: number;
  hedge_direction?: "BUY" | "SELL" | "NEUTRAL";
  gex_now_cr?: number;
  gex_shifted_cr?: number;
  per_strike?: GexSimulationStrikeRow[];
  bands?: Array<{
    band: string;
    hedge_flow_units: number;
    gex_shifted_cr: number;
    strikes: number;
  }>;
  assumptions: string[];
  may_gate_trades: boolean;
}

export interface RiskCockpitResponse {
  execution_mode: string;
  kill_switch_active: boolean;
  live_safety_review_required: boolean;
  live_safety_incident_reason?: string | null;
  broker_equity_inr: string;
  available_margin_inr: string;
  used_margin_inr: string;
  margin_utilization_pct: number;
  today_pnl_inr: string;
  portfolio_greeks: {
    net_delta: number;
    net_gamma: number;
    net_vega: number;
    net_theta: number;
    spot_ref_price: number;
  };
  portfolio_stress: {
    worst_stress_loss_inr: string;
    worst_stress_loss_pct: number;
    stress_gate_passed: boolean;
    greek_breaches: string[];
    scenarios: Array<{
      scenario: string;
      spot_shock_pct: number;
      vol_shock_pts: number;
      estimated_pnl_inr: string;
    }>;
  };
  drawdown_ladder: {
    current_tier: string;
    size_multiplier: string;
    reason: string;
    day_drawdown_pct?: number;
    week_drawdown_pct?: number;
  };
  scaling_ladders: ScalingLadderItem[];
  margin_trajectory: Array<{
    trade_date: string;
    open_exposure_inr: string;
    daily_realized_pnl_inr: string;
    open_positions_count: number;
    utilization_pct: number;
  }>;
  confirmation_controls: Record<string, boolean>;
}

export interface JournalAnalyticsResponse {
  window_days: number;
  execution_mode_filter: string;
  total_trades: number;
  win_rate_pct: number;
  expectancy_inr: string;
  gross_pnl_inr: string;
  net_pnl_inr: string;
  charges_inr: string;
  slippage_inr: string;
  total_costs_inr: string;
  cost_ratio_pct: number;
  cost_ratio_target_pct: number;
  within_cost_target: boolean;
  by_strategy: Array<{
    strategy_code: string;
    trades: number;
    wins: number;
    win_rate_pct: number;
    expectancy_inr: string;
    net_pnl_inr: string;
    cost_ratio_pct: number;
  }>;
  by_regime: Array<{
    market_regime: string;
    trades: number;
    wins: number;
    win_rate_pct: number;
    expectancy_inr: string;
    net_pnl_inr: string;
  }>;
  by_ist_hour: Array<{
    ist_hour: number;
    window_label: string;
    trades: number;
    wins: number;
    win_rate_pct: number;
    expectancy_inr: string;
    net_pnl_inr: string;
  }>;
}

export interface FnoTaxExportResponse {
  financial_year: string;
  tax_classification: string;
  turnover_method: string;
  total_trades: number;
  icai_fno_turnover_inr: string;
  gross_pnl_inr: string;
  total_charges_inr: string;
  total_slippage_inr: string;
  net_non_speculative_business_income_inr: string;
  broker_reconciliation?: {
    status: string;
    reconciled: boolean;
    broker_executions_count: number;
    journal_live_trades: number;
    broker_execution_charges_inr: string;
    journal_live_charges_inr: string;
    charges_delta_inr: string;
  } | null;
}

export interface SimulatedPayoffResponse {
  underlying_name: string;
  shocked_spot: number;
  net_debit_or_credit_inr: string;
  max_profit_inr: string | null;
  max_loss_inr: string | null;
  is_defined_risk: boolean;
  breakevens: string[];
  reward_to_risk: string | null;
  shocked_mtm_pnl_inr: number;
  portfolio_greeks: {
    delta: number;
    gamma: number;
    theta_per_day_inr: number;
    vega_per_1pct_inr: number;
  };
  payoff_curve: Array<{
    spot: number;
    expiry_pnl_inr: number;
    simulated_pnl_inr: number;
  }>;
}

export interface TuesdayZeroDteResponse {
  underlying_name: string;
  expiry_date: string;
  is_tuesday_expiry: boolean;
  is_0dte_today: boolean;
  dte_days: number;
  entry_cutoff_ist: string;
  flatten_deadline_ist: string;
  entry_window_open: boolean;
  structure_mode: string;
  gex_v2_strike_selection_used: boolean;
  gex_v2_regime?: string | null;
  max_loss_per_lot_inr: string;
  max_profit_per_lot_inr?: string | null;
  zero_dte_budget_pct: string;
  zero_dte_budget_inr: string;
  within_0dte_budget: boolean;
  elm_margin_inr: string;
  estimated_total_margin_inr: string;
  per_trade_greeks: {
    net_gamma: number;
    net_theta_per_day_inr: number;
    theta_to_gamma_ratio: number;
  };
  blockers: string[];
  ready_for_0dte_entry: boolean;
  legs: Array<{
    trading_symbol: string;
    option_type: string;
    side: string;
    strike_price: string;
    quantity: number;
    price: string;
  }>;
}

export interface StockFnoScanResponse {
  module: string;
  routed_through_risk_engine: boolean;
  scanned_symbols: number;
  candidates_count: number;
  items: Array<{
    underlying_name: string;
    direction: string;
    strategy_code: string;
    ai_equity_score: number;
    quality_score: string;
    risk_passed: boolean;
    risk_failed_rules: string[];
    computed_lots: number;
    max_loss_inr: string;
    estimated_margin_inr: string;
    event_halved: boolean;
    routed_through_risk_engine: boolean;
    legs: Array<{
      trading_symbol: string;
      option_type: string;
      side: string;
      strike_price: string;
      price: string;
    }>;
  }>;
}

/* ---------------------------------------------------------- Regime Lab */

/** Lab buckets scored by Regime Lab v1 (rule-based, uncalibrated). */
export type RegimeLabBucket = "TREND_UP" | "TREND_DOWN" | "RANGE" | "HIGH_VOL" | "EVENT";

export interface RegimeLabDriver {
  input: string;
  value: number | string | boolean | null;
  effect: string;
  note: string;
}

export interface RegimeLabInputs {
  base_regime: string;
  bias: string;
  trend_strength: number | null;
  volatility_regime: string | null;
  adx_14: number | null;
  plus_di: number | null;
  minus_di: number | null;
  choppiness: number | null;
  atr_14: number | null;
  atr_pctile: number | null;
  atr_pctile_status: string;
  iv_percentile: number | null;
  iv_history_status: string | null;
  vrp_pct: number | null;
  breadth_score: number | null;
  breadth_provenance: string | null;
  breadth_status: string | null;
  vix_level: number | null;
  vix_change_pct: number | null;
  vix_regime: string | null;
  gex_net_cr: number | null;
  gex_dealer_regime: string | null;
  spot_vs_flip: string | null;
  days_until_event: number | null;
  event_risk_active: boolean;
  event_titles: string[];
}

export interface RegimeLabCurrentResponse {
  underlying: string;
  timeframe: string;
  status: string;
  lab_regime: string;
  platform_regime: string;
  base_regime: string;
  bias: string;
  directional_lean: string | null;
  /** Bucket -> 0..1 score; all null when status is INSUFFICIENT_DATA. */
  probabilities: Record<string, number | null>;
  scores: Record<string, number>;
  drivers: RegimeLabDriver[];
  unavailable_inputs: string[];
  inputs: RegimeLabInputs;
  model_version: string;
  calibrated: boolean;
  snapshot_ts: string | null;
  snapshot_id: string | null;
}

export interface RegimeLabSnapshotRow {
  id: string;
  snapshot_ts: string;
  timeframe: string;
  lab_regime: string;
  platform_regime: string;
  bias: string;
  probabilities: Record<string, number | null>;
  source: string;
  model_version: string;
}

export interface RegimeLabHistoryResponse {
  underlying: string;
  days: number;
  count: number;
  snapshots: RegimeLabSnapshotRow[];
  note: string | null;
}

export interface RegimeSuitabilityCell {
  n: number;
  n_with_r: number;
  n_with_pnl: number;
  n_synthetic: number;
  expectancy_r: number | null;
  expectancy_inr: number | null;
  /** 0..1 fraction of trades with net PnL > 0. */
  win_rate: number | null;
  profit_factor_r: number | null;
  data_status: string;
}

export interface RegimeSuitabilityStrategy {
  strategy_code: string;
  cells: Record<string, RegimeSuitabilityCell>;
  backtest_cells: Record<string, RegimeSuitabilityCell>;
}

export interface RegimeSuitabilityResponse {
  buckets: string[];
  strategies: RegimeSuitabilityStrategy[];
  min_cell_n: number;
  mapping_note: string;
  excluded_unknown_regime: number;
  excluded_unknown_regime_backtest: number;
  backtest_unknown_strategy_trades: number;
  shadow_settled_total: number;
  backtest_trades_total: number;
  backtest_synthetic_trades: number;
  model_version: string;
}

/* ------------------------------------------------------------------ */
/* AI Trade Review Coach (Tool 2) — wire contracts for /journal coach  */
/* ------------------------------------------------------------------ */

export type CoachRuleStatus = "PASS" | "FAIL" | "UNKNOWN";

export interface CoachRuleResult {
  rule: string;
  status: CoachRuleStatus;
  detail: string;
  evidence: Record<string, unknown>;
}

export interface CoachLegDetail {
  trading_symbol: string;
  side: string;
  quantity: number;
  entry_price: string | null;
  exit_price: string | null;
  initial_stop: string | null;
  target_price: string | null;
  realized_pnl_inr: string | null;
  exit_reason: string | null;
}

export interface CoachFacts {
  execution_mode: string | null;
  strategy_code: string | null;
  underlying_name: string | null;
  trading_symbol: string | null;
  market_regime: string | null;
  outcome_status: string | null;
  is_basket: boolean;
  leg_count: number | null;
  side: string | null;
  entry_price: string | null;
  exit_price: string | null;
  quantity: number | null;
  planned_entry: string | null;
  planned_entry_source: string | null;
  planned_stop: string | null;
  planned_target: string | null;
  planned_risk_inr: string | null;
  planned_risk_source: string | null;
  planned_rr: string | null;
  actual_risk_inr: string | null;
  max_holding_minutes: number | null;
  hold_minutes: string | null;
  entry_deviation_pct: string | null;
  exit_reason: string | null;
  mfe_r: string | null;
  mfe_unavailable_reason: string | null;
  mae_r: string | null;
  mae_unavailable_reason: string | null;
  slippage_vs_mid_inr: string | null;
  slippage_approx: boolean;
  charges_inr: string | null;
  slippage_inr: string | null;
  cost_total_inr: string | null;
  net_pnl_inr: string | null;
  gross_pnl_inr: string | null;
  r_multiple: string | null;
  eligible_regimes: string[] | null;
  match_quality: string | null;
  entry_ts: string | null;
  exit_ts: string | null;
  legs: CoachLegDetail[];
}

export interface CoachLogicalTrade {
  leg_count: number;
  strategy_code: string | null;
  market_regime: string | null;
  underlying_name: string | null;
  execution_mode: string | null;
  outcome_status: string | null;
  net_pnl_inr: string | null;
  gross_pnl_inr: string | null;
  charges_inr: string | null;
  slippage_inr: string | null;
  entry_ts: string | null;
  exit_ts: string | null;
  is_win: boolean;
  legs: Array<{
    journal_id: string;
    trading_symbol: string;
    net_pnl_inr: string | null;
    charges_inr: string | null;
    outcome_status: string | null;
  }>;
}

export interface TradeReviewResponse {
  id: string;
  journal_id: string;
  user_id: string;
  /** COMPLETED (grounded NIM narrative) | DEGRADED (deterministic only). */
  status: string;
  tags: string[];
  tags_known: boolean;
  narrative: string | null;
  observations: string[];
  next_action: string | null;
  grounding_status: string;
  model_id: string | null;
  prompt_version: string;
  generated_at: string | null;
  cached: boolean;
  metrics: {
    facts: CoachFacts;
    rules: CoachRuleResult[];
    logical_trade: CoachLogicalTrade;
    data_gaps: string[];
    match_quality: string | null;
    grounding: Record<string, unknown>;
  };
}

export interface CoachHabit {
  tag: string;
  trades: number;
  total_r: string | null;
  r_known_trades: number;
  total_pnl_inr: string | null;
  avoidable_cost_inr: string | null;
}

export interface CoachSetupStats {
  strategy_code: string;
  n: number;
  wins: number;
  /** 0–1 fraction. */
  win_rate: number | null;
  expectancy_inr: string | null;
  net_pnl_inr: string | null;
  avg_r: string | null;
  r_known_trades: number;
}

export interface CoachTrendBucket {
  week_start: string;
  trades: number;
  pass_count: number;
  fail_count: number;
  unknown_count: number;
  /** PASS / (PASS + FAIL), 0–1; null when nothing could be judged. */
  pass_rate: number | null;
}

export interface WeeklyCoachReport {
  days: number;
  generated_at: string;
  headline: {
    trades_reviewed: number;
    overall_pass_rate: number | null;
    pass_count: number;
    fail_count: number;
    net_pnl_inr: string | null;
    total_r: string | null;
    r_known_trades: number;
  };
  costliest_habits: CoachHabit[];
  per_setup: CoachSetupStats[];
  adherence_trend: CoachTrendBucket[];
}

/* ------------------------------------------------------------------ */
/* POP Strategy Generator — wire contracts for /generator             */
/* (frozen design contract 2026-12-22: money fields are strings,      */
/* percentages are numbers; pcts may also arrive as numeric strings)  */
/* ------------------------------------------------------------------ */

export interface GeneratorPreset {
  code: string;
  label: string;
  description?: string | null;
  constraints: {
    pop_target_pct?: number | string | null;
    profit_target_pct?: number | string | null;
    max_loss_pct?: number | string | null;
    capital_inr?: number | string | null;
    [key: string]: unknown;
  };
}

export interface GeneratorLeg {
  trading_symbol: string;
  option_type: string;
  side: string;
  strike: number | string;
  ratio: number;
  lots?: number | null;
  lot_size: number;
  entry_price: number | string;
  iv_pct?: number | string | null;
  liquidity_score?: number | string | null;
}

export interface ParetoPoint {
  candidate_id: string;
  pop_rank_pct: number | string;
  ev_ratio: number | string;
  actionable: boolean;
}

export interface GeneratorGreeksSide {
  delta?: number | string | null;
  gamma?: number | string | null;
  theta_per_day?: number | string | null;
  theta_per_day_inr?: number | string | null;
  vega_per_1pct?: number | string | null;
  vega_per_1pct_inr?: number | string | null;
  [key: string]: unknown;
}

export interface GeneratorScenarioRow {
  spot_shock_pct: number | string;
  iv_shock_pts: number | string;
  pnl_inr?: number | string | null;
  expiry_pnl_inr?: number | string | null;
}

export interface GeneratorAdjustment {
  action?: string | null;
  trigger_spot?: number | string | null;
  triggers?: Array<{
    spot?: number | string | null;
    spot_shock_pct?: number | string | null;
    reason?: string | null;
    pop_pct?: number | string | null;
    net_delta?: number | string | null;
  }> | null;
  legs?: Array<Record<string, unknown>> | null;
  est_cost_inr?: number | string | null;
  new_max_loss_inr?: number | string | null;
  new_pop_pct?: number | string | null;
  note?: string | null;
  [key: string]: unknown;
}

export interface GeneratorExplanation {
  summary?: string | null;
  observations?: string[] | null;
  risks?: string[] | null;
  status?: string | null;
  grounding_status?: string | null;
  [key: string]: unknown;
}

export interface GeneratorCandidatePayload {
  candidate_id: string;
  rank: number | null;
  label: string;
  family: string;
  catalog_code: string;
  direction: string;
  actionable: boolean;
  veto_reasons: string[];
  legs: GeneratorLeg[];
  payoff: {
    net_debit_credit_inr?: string | null;
    max_loss_per_lot_inr?: string | null;
    max_profit_per_lot_inr?: string | null;
    breakevens?: Array<number | string> | null;
    reward_to_risk?: number | string | null;
  };
  pop: {
    pop_rn_pct?: number | string | null;
    pop_physical_pct?: number | string | null;
    pop_rank_pct?: number | string | null;
    pop_calibrated_pct?: number | string | null;
    density_method?: string | null;
    mc_pop_pct?: number | string | null;
    mc_agreement_pp?: number | string | null;
    pop_iv_plus2_pct?: number | string | null;
    pop_iv_minus2_pct?: number | string | null;
    stability_pp?: number | string | null;
    managed_pop_pct?: number | string | null;
    warnings?: string[] | null;
  };
  ev: {
    ev_per_lot_inr?: string | null;
    ev_ratio?: number | string | null;
    ev_ratio_required?: number | string | null;
    cost_ratio?: number | string | null;
    charges_per_lot_inr?: string | null;
    slippage_per_lot_inr?: string | null;
    expiry_ev_inr?: string | null;
    tp_hit_pct?: number | string | null;
    sl_hit_pct?: number | string | null;
    gate_passed?: boolean | null;
  };
  sizing: {
    lots?: number | null;
    capital_feasible?: boolean | null;
    max_loss_total_inr?: string | null;
    max_profit_total_inr?: string | null;
    profit_pct_of_capital?: number | string | null;
    loss_pct_of_capital?: number | string | null;
    margin_estimate_per_lot_inr?: string | null;
    margin_is_estimated?: boolean | null;
  };
  constraint_results?: Record<
    string,
    { required?: unknown; actual?: unknown; passed?: boolean | null }
  > | null;
  score?: number | string | null;
  score_breakdown?: Record<string, unknown> | null;
  greeks?: {
    now?: GeneratorGreeksSide | null;
    target?: GeneratorGreeksSide | null;
    target_date?: string | null;
    iv_source?: string | null;
  } | null;
  scenarios?: GeneratorScenarioRow[] | null;
  adjustment?: GeneratorAdjustment | null;
  portfolio_impact?: {
    heat_before_pct?: number | string | null;
    heat_after_pct?: number | string | null;
    same_direction_open?: boolean | null;
    score_penalty?: number | string | null;
    note?: string | null;
    [key: string]: unknown;
  } | null;
  explanation?: GeneratorExplanation | null;
  action_status?: string | null;
  chain_snapshot_ts_utc?: string | null;
}

export interface CalibrationBucket {
  bucket: string;
  n: number;
  wins?: number | null;
  realized_rate_pct?: number | string | null;
  mean_predicted_pct?: number | string | null;
  brier?: number | string | null;
}

export interface CalibrationStatus {
  status: string;
  badge?: string | null;
  method?: string | null;
  n_settled: number;
  brier_raw?: number | string | null;
  brier_calibrated?: number | string | null;
  buckets?: CalibrationBucket[] | null;
  trained_at?: string | null;
  trained?: boolean | null;
  message?: string | null;
}

export interface GeneratorRunResponse {
  run_id: string;
  status: string;
  underlying: string;
  expiry_date?: string | null;
  source?: string | null;
  chain?: {
    snapshot_ts_utc?: string | null;
    provenance?: string | null;
    spot_price?: number | string | null;
    atm_iv_pct?: number | string | null;
    density_method?: string | null;
    svi_fit_ok?: boolean | null;
  } | null;
  constraints?: Record<string, unknown> | null;
  feasibility?: {
    feasible?: boolean | null;
    binding_constraint?: string | null;
    explanation?: string | null;
    nearest_candidate_id?: string | null;
  } | null;
  calibration?: CalibrationStatus | null;
  regime?: {
    lab_regime?: string | null;
    probabilities?: Record<string, number | string | null> | null;
    calibrated?: boolean | null;
    realized_vol_pct?: number | string | null;
  } | null;
  portfolio?: {
    open_positions?: number | null;
    heat_before_pct?: number | string | null;
  } | null;
  candidates: GeneratorCandidatePayload[];
  pareto?: ParetoPoint[] | null;
  evaluated_count?: number | null;
  actionable_count?: number | null;
  generated_at?: string | null;
}

export interface GeneratorBacktestFold {
  fold?: string | number | null;
  expiry_date?: string | null;
  n?: number | null;
  win_rate_pct?: number | string | null;
  mean_r?: number | string | null;
  predicted_pop_pct?: number | string | null;
  realized_win_rate_pct?: number | string | null;
  [key: string]: unknown;
}

export interface GeneratorBacktestResponse {
  run_id?: string | null;
  status: string;
  underlying?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  evaluated_count?: number | null;
  settled_count?: number | null;
  folds?: GeneratorBacktestFold[] | null;
  buckets?: CalibrationBucket[] | null;
  ev_predicted_inr?: string | null;
  ev_realised_inr?: string | null;
  ev_realized_inr?: string | null;
  caveats?: string[] | null;
  message?: string | null;
  backtest_report?: {
    folds?: GeneratorBacktestFold[] | null;
    buckets?: CalibrationBucket[] | null;
    caveats?: string[] | null;
    [key: string]: unknown;
  } | null;
}
