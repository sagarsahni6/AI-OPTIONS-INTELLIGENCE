import type { DataProvenance } from "@/types/trading";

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
  net_bias: string;
  source?: "NSE_AUTO" | "MANUAL";
  notes: string | null;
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
