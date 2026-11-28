export type TradingMode = "OFFLINE" | "BACKTEST" | "PAPER" | "LIVE_APPROVAL_REQUIRED";
export type DataProvenance = "LIVE" | "PAPER" | "BACKTEST" | "DELAYED" | "ESTIMATED" | "STALE";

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

export interface SystemHealth {
  status: string;
  app_name: string;
  version: string;
  environment: string;
  trading_mode: TradingMode;
  live_execution_enabled: boolean;
  timestamp_utc: string;
  timestamp_ist: string;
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
