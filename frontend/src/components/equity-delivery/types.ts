import type { DataProvenance } from "@/types/trading";

export type Horizon = "SWING" | "POSITIONAL" | "BREAKOUT_RADAR";
export type ExecutionMode = "PAPER" | "LIVE";

export interface FactorBreakdown {
  technical: number;
  volume_delivery: number;
  sector_regime: number;
  fundamental: number;
  news_sentiment: number | null; // null = factor excluded (no sentiment input)
  nim_adjustment?: number;
  regime_label?: string;
}

export interface DeliveryAgentReport {
  agent_key: string;
  name: string;
  specialty: string;
  bias: string;
  confidence: number;
  summary: string;
  observations: string[];
  warnings: string[];
  model_id: string | null;
  latency_ms: number;
  used_nim: boolean;
  verdict?: string | null;
  invalidation_rule?: string;
}

export interface DeliveryAgentCard {
  agent_key: string;
  name: string;
  specialty: string;
  role_description: string;
  model_profile: string;
  prompt_version: string;
  latest_status: string;
  latest_symbol: string | null;
  latest_model_id: string | null;
  latest_latency_ms: number | null;
  latest_used_nim: boolean;
  latest_output: DeliveryAgentReport | null;
}

export interface LiveNewsHeadline {
  title: string;
  url?: string;
  source?: string;
  published_at?: string;
  sentiment?: string;
  hits?: string[];
}

export interface SocialPostItem {
  platform?: string;
  community?: string;
  text?: string;
  sentiment?: string;
  url?: string;
  score?: number;
  comments?: number;
}

export interface SocialMetrics {
  news_score?: number;
  social_score?: number;
  buzz_score?: number;
  news_count?: number;
  social_mentions?: number;
  reddit_mentions?: number;
  stocktwits_mentions?: number;
  hard_positive_catalyst?: boolean;
  hard_negative_catalyst?: boolean;
  pump_trap_risk?: boolean;
  hype_score?: number;
  source_status?: string;
  social_posts?: SocialPostItem[];
}

export interface MTFContext {
  weekly_bias?: string;
  alignment_label?: string;
  mtf_score?: number;
  weekly_close?: number;
  weekly_ema10?: number;
  weekly_ema30?: number;
  weekly_rsi14?: number;
  weekly_breakout_10w?: boolean;
  observations?: string[];
}

export interface ChargesBreakdown {
  turnover: number;
  brokerage: number;
  stt: number;
  exchange_txn: number;
  sebi_fee: number;
  stamp_duty: number;
  dp_charge: number;
  gst: number;
  total_charges: number;
  breakeven_pct: number;
}

export interface AIThesis {
  supporting_evidence?: string[];
  risk_flags?: string[];
  catalyst_summary?: string;
  ai_verdict?: string;
  nim_model_used?: string | null;
  confluence_factors?: number;
  daily_change_pct?: number;
  bb_width_pct?: number | null;
  volume_surge_ratio?: number | null;
  circuit_guarded?: boolean;
  invalidation_rule?: string;
  agreement_pct?: number;
  contradictions?: string[];
  live_news?: LiveNewsHeadline[];
  social_metrics?: SocialMetrics;
  mtf?: MTFContext;
  delivery_pct?: number | null;
  delivery_source?: string;
  ml_win_prob_pct?: number | null;
  ml_quality_delta?: number;
  ml_model_active?: boolean;
  ml_top_drivers?: Array<{ feature: string; impact_logit?: number; direction?: string }>;
  agent_committee?: DeliveryAgentReport[];
}

export interface DeliverySignal {
  id: string;
  symbol: string;
  trading_symbol: string;
  exchange: string;
  sector: string;
  horizon: Horizon;
  ai_score: number;
  conviction: "HIGH" | "MEDIUM" | "LOW";
  data_provenance: DataProvenance;
  factor_breakdown: FactorBreakdown;
  ai_thesis: AIThesis;
  entry_price: number;
  live_ltp?: number;
  live_change_pct?: number | null;
  stop_loss: number;
  target_1: number;
  target_2: number;
  atr_14: number;
  suggested_qty: number;
  max_risk_amount: number;
  reward_risk_t1: number;
  reward_risk_t2: number;
  est_charges_buy?: ChargesBreakdown;
  status: "PENDING" | "APPROVED" | "REJECTED" | "EXPIRED";
  rationale: string;
  created_at?: string | null;
  /* Advance-upgrade fields (render when present, tolerate absence). */
  universe_tier?: string | null;
  rs_rank_pct?: number | null;
  regime_state?: string | null;
  accumulation_flag?: boolean | null;
  plan_id?: string | null;
  actionable?: boolean | null;
  veto_reasons?: string[] | null;
}

export interface DeliveryPosition {
  id: string;
  symbol: string;
  trading_symbol: string;
  sector: string;
  horizon: Horizon;
  mode: ExecutionMode;
  product_type: string;
  initial_qty: number;
  qty: number;
  avg_price: number;
  current_price: number;
  highest_price: number;
  initial_stop_loss: number;
  stop_loss: number;
  trailing_sl: number;
  target_1: number;
  target_2: number;
  t1_hit: boolean;
  unrealized_pnl: number;
  realized_pnl: number;
  broker_order_id: string | null;
  exit_reason: string | null;
  status: "OPEN" | "CLOSED";
  /* Advance-upgrade fields (render when present, tolerate absence). */
  open_r?: number | null;
  ladder?: {
    t1_booked: boolean;
    t2_booked: boolean;
    breakeven_locked: boolean;
    sessions_held: number;
    time_stop_sessions_left: number;
  } | null;
  mae_pct?: number | null;
  mfe_pct?: number | null;
}

export interface DeliverySettings {
  capital_inr: number;
  max_sector_pct: number;
  max_deployed_pct: number;
  auto_trade_paper: boolean;
  /* Advance-upgrade settings (optional until the backend ships them). */
  risk_per_trade_pct?: number;
  paper_proof_mode?: boolean;
  max_positions?: number;
  heat_cap_pct?: number;
  max_sector_risk_pct?: number;
  cash_reserve_pct?: number;
}

export interface DeliveryAnalytics {
  closed_trades: number;
  open_trades: number;
  win_rate_pct: number;
  profit_factor: number;
  total_realized_pnl: number;
  deployed_inr: number;
  deployed_pct: number;
  sector_exposure: Array<{
    sector: string;
    allocated_inr: number;
    pct_of_capital: number;
  }>;
  regime: {
    nifty_regime?: string;
    fii_bias?: string;
    event_risk_active?: boolean;
    nse_bhav_symbols?: number;
    avg_delivery_pct?: number | null;
    updated_at?: string;
  };
}

export interface InstrumentOption {
  symbol: string;
  trading_symbol: string;
  exchange: string;
  token: string;
}

export interface BacktestTrade {
  entry_date: string;
  exit_date: string;
  entry_price: number;
  exit_price: number;
  ai_score: number;
  exit_reason: string;
  return_pct: number;
  hold_days: number;
  t1_booked: boolean;
}

export interface BacktestResult {
  symbol: string;
  horizon: Horizon;
  lookback_days: number;
  total_trades: number;
  win_rate_pct: number;
  profit_factor: number;
  expectancy_pct: number;
  total_return_pct: number;
  max_drawdown_pct: number;
  avg_hold_days: number;
  recent_trades: BacktestTrade[];
  note?: string;
}

export interface HoldingRecheckResult {
  symbol: string;
  recommendation: "HOLD" | "TRAIL_SL_TIGHTER" | "BOOK_PARTIAL" | "EXIT_NOW";
  headline: string;
  pnl_pct: number;
  hold_days: number;
  current_trailing_sl: number;
  suggested_trailing_sl: number;
  ai_verdict: string;
  agreement_pct: number;
  contradictions: string[];
  catalyst_summary: string;
  agent_committee: DeliveryAgentReport[];
  live_news: LiveNewsHeadline[];
}
