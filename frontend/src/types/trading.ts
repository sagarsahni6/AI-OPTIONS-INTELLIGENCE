export type TradingMode = "OFFLINE" | "BACKTEST" | "PAPER" | "LIVE_APPROVAL_REQUIRED";
export type DataProvenance =
  | "LIVE"
  | "PAPER"
  | "BACKTEST"
  | "DELAYED"
  | "ESTIMATED"
  | "STALE"
  /** Shadow-mode output: computed like live but never executed (L10). */
  | "SHADOW"
  /** Provenance not established by the payload — render amber, never guess (C14). */
  | "UNKNOWN";

/** True when a payload provenance string denotes shadow (observation-only) output. */
export function isShadowProvenance(value: string | null | undefined): boolean {
  return (value ?? "").toUpperCase() === "SHADOW";
}

export interface UserProfile {
  id: string;
  email: string;
  username: string;
  full_name: string;
  role: "ADMIN" | "TRADER" | "VIEWER";
  is_active: boolean;
  mfa_enabled: boolean;
  last_login_at: string | null;
}

export interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: string;
  expires_in: number;
  mfa_required: boolean;
  user: UserProfile;
}

export type MarketSessionState = "OPEN" | "PRE_OPEN" | "WEEKEND" | "HOLIDAY" | "CLOSED";

export interface MarketSessionStatus {
  state: MarketSessionState;
  is_open: boolean;
  is_post_close_buffer: boolean;
  scanner_active: boolean;
  monitors_active: boolean;
  streaming_active: boolean;
  workers_active: boolean;
  after_hours_override: boolean;
  reason: string;
  holiday_name: string | null;
  custom_holidays: string[];
  next_open_ist: string;
  next_close_ist: string | null;
  seconds_until_open: number;
  seconds_until_close: number | null;
  paused_services: string[];
  current_ist: string;
}

export interface SystemHealth {
  status: string;
  app_name: string;
  version: string;
  environment: string;
  trading_mode: TradingMode;
  live_execution_enabled: boolean;
  timestamp_utc: string;
  timestamp_ist: string;
  market_session?: MarketSessionStatus;
}

export interface ReadinessStatus {
  ready: boolean;
  database: string;
  redis: string;
  broker_adapter: string;
  trading_mode: TradingMode;
  live_execution_enabled: boolean;
  timestamp_utc: string;
}

export interface IntegrationHealthItem {
  service_name: string;
  status: string;
  latency_ms: number | null;
  last_checked_at: string;
  last_error: string | null;
  details: Record<string, unknown>;
}

export interface AuditLogEntry {
  id: string;
  actor_user_id: string | null;
  action: string;
  resource_type: string;
  resource_id: string | null;
  correlation_id: string | null;
  ip_address: string | null;
  details: Record<string, unknown>;
  occurred_at: string;
}
