from __future__ import annotations

import secrets
import socket
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class TradingMode(StrEnum):
    OFFLINE = "OFFLINE"
    BACKTEST = "BACKTEST"
    PAPER = "PAPER"
    LIVE_APPROVAL_REQUIRED = "LIVE_APPROVAL_REQUIRED"


class DataProvenance(StrEnum):
    LIVE = "LIVE"
    PAPER = "PAPER"
    BACKTEST = "BACKTEST"
    DELAYED = "DELAYED"
    ESTIMATED = "ESTIMATED"
    STALE = "STALE"


class UserRole(StrEnum):
    ADMIN = "ADMIN"
    TRADER = "TRADER"
    VIEWER = "VIEWER"


def _host_resolves(hostname: str) -> bool:
    try:
        socket.getaddrinfo(hostname, None)
        return True
    except OSError:
        return False


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Application
    app_name: str = "AI Options Intelligence"
    app_version: str = "0.2.0"
    environment: Literal["development", "test", "staging", "production"] = "development"
    debug: bool = False
    timezone: str = "Asia/Kolkata"
    log_level: str = "INFO"

    # Execution safety defaults
    trading_mode: TradingMode = TradingMode.PAPER
    live_execution_enabled: bool = False
    equity_delivery_live_enabled: bool = False
    broker_adapter: Literal["mock", "angel_one", "zerodha_kite"] = "mock"
    inprocess_monitors_enabled: bool = True
    inprocess_scanner_enabled: bool = True
    inprocess_ws_streamer_enabled: bool = True
    inprocess_predictor_enabled: bool = True

    # Security
    jwt_secret_key: str = ""
    jwt_algorithm: Literal["HS256"] = "HS256"  # pinned: no env-typo algorithm switching
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7
    encryption_master_key: str = ""
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"
    mfa_issuer: str = "AI Options Intelligence"
    mfa_step_up_ttl_seconds: int = Field(default=300, ge=60, le=900)
    rate_limit_per_minute: int = 1200
    auth_rate_limit_per_minute: int = 20
    # API docs (/docs, /redoc, /openapi.json): None = auto (enabled in
    # development/test, disabled in staging/production). Set explicitly only
    # as a deliberate override.
    api_docs_enabled: bool | None = None
    # Optional bearer token for /metrics. When empty, /metrics is served only
    # to direct private-network scrapes (Prometheus on backend_net).
    metrics_access_token: str = ""
    # Local-dev escape hatch ONLY: allow per-process ephemeral JWT/encryption
    # keys when real keys are missing. Default False = fail closed, because
    # ephemeral keys make stored MFA/broker secrets undecryptable on restart.
    allow_ephemeral_dev_secrets: bool = False

    # Database & Redis
    database_url: str = "sqlite+aiosqlite:///./ai_options_dev.db"
    sync_database_url: str = "sqlite:///./ai_options_dev.db"
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"

    # Hosted NVIDIA NIM & Multi-Provider AI
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_api_key: str = ""
    nvidia_request_timeout_seconds: int = 30
    nvidia_max_retries: int = 3
    nim_model_primary_reasoning: str = ""
    nim_model_fast_analytical: str = ""
    nim_model_independent_reviewer: str = ""
    nim_model_fallback: str = ""
    nim_embedding_model: str = "nvidia/nemotron-3.5-embed-8b"
    gemini_api_key: str = ""
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    openrouter_api_key: str = ""
    ai_two_tier_fast_mode: bool = True
    ai_panel_bloc_effective_votes: float = Field(default=1.5, ge=0.0, le=7.0)
    ai_panel_separate_calls: bool = False
    ai_max_deep_candidates_per_scan: int = Field(default=4, ge=1, le=15)
    ai_enable_thinking_on_judge: bool = False
    ml_meta_filter_enabled: bool = True
    ml_min_win_prob_pct: float = Field(default=34.0, ge=20.0, le=90.0)
    ml_model_dir: str = "./ml_artifacts"
    ml_artifact_hmac_key: str = ""
    # Counterfactual shadow ledger: records every generated candidate for
    # settlement-based expectancy/veto-precision/calibration analytics.
    shadow_ledger_enabled: bool = True
    ml_enforce_promotion_gate: bool = True
    ml_min_shadow_days: int = Field(default=28, ge=1, le=365)
    ml_min_evaluated_predictions: int = Field(default=30, ge=1, le=10000)
    ml_min_oos_auc: float = Field(default=0.55, ge=0.50, le=0.99)
    backtest_allow_synthetic_default: bool = False
    strategy_shadow_min_days: int = Field(default=28, ge=1, le=365)
    strategy_shadow_min_trades: int = Field(default=30, ge=1, le=500)
    strategy_shadow_max_divergence_pct: float = Field(default=30.0, ge=1.0, le=100.0)
    strategy_enforce_promotion_gate: bool = True  # safe default: SHADOW strategies stay out of live until promoted
    enforce_closed_bars_for_signals: bool = True

    # Phase 4: Profit machinery (net-expectancy gate, 3-sleeve budgets, IVP/event/Greeks/0DTE/drawdown gates)
    min_expectancy_to_max_loss_ratio: Decimal = Field(default=Decimal("0.15"), ge=Decimal("0"), le=Decimal("2.00"))
    portfolio_heat_limit_pct: Decimal = Field(default=Decimal("6.00"), gt=Decimal("0"), le=Decimal("25.00"))
    premium_risk_per_trade_pct: Decimal = Field(default=Decimal("0.50"), gt=Decimal("0"), le=Decimal("5.00"))
    debit_risk_per_trade_pct: Decimal = Field(default=Decimal("1.00"), gt=Decimal("0"), le=Decimal("5.00"))
    zero_dte_risk_budget_pct: Decimal = Field(default=Decimal("0.50"), gt=Decimal("0"), le=Decimal("5.00"))
    zero_dte_entry_cutoff_ist: str = "13:30"
    zero_dte_flatten_ist: str = "15:15"
    monthly_roll_dte_days: int = Field(default=21, ge=1, le=45)
    ivp_short_vol_full_min: float = Field(default=60.0, ge=0.0, le=100.0)
    ivp_short_vol_half_min: float = Field(default=30.0, ge=0.0, le=100.0)
    short_vol_event_blackout_days: int = Field(default=2, ge=0, le=14)
    portfolio_max_abs_delta: float = Field(default=500.0, gt=0.0)
    portfolio_max_abs_gamma: float = Field(default=60.0, gt=0.0)
    portfolio_max_abs_vega: float = Field(default=8000.0, gt=0.0)
    portfolio_min_theta_per_day: float = Field(default=-6000.0)
    portfolio_max_stress_loss_pct: Decimal = Field(default=Decimal("12.00"), gt=Decimal("0"), le=Decimal("50.00"))
    risk_loosening_next_session_only: bool = True
    agent_advisory_min_calls: int = Field(default=100, ge=100, le=1000)
    agent_advisory_min_hit_rate_pct: float = Field(default=50.0, ge=10.0, le=90.0)
    weekly_cost_ratio_target_pct: float = Field(default=25.0, gt=0.0, le=100.0)

    # Accuracy/profit upgrades (S1): honest EV, cost coverage, small-account
    # selectivity, regime expectancy, broker SL, condor adjustments.
    cost_coverage_max_ratio: Decimal = Field(default=Decimal("0.15"), gt=Decimal("0"), le=Decimal("1.00"))
    short_vol_exit_spread_widening_factor: Decimal = Field(
        default=Decimal("1.50"), ge=Decimal("1.00"), le=Decimal("5.00")
    )
    small_account_expectancy_ratio: Decimal = Field(default=Decimal("0.20"), ge=Decimal("0"), le=Decimal("2.00"))
    small_account_capital_threshold_inr: Decimal = Field(default=Decimal("100000"), gt=Decimal("0"))
    small_account_tier25k_threshold_inr: Decimal = Field(default=Decimal("30000"), gt=Decimal("0"))
    small_account_max_wing_pts: Decimal = Field(default=Decimal("100"), gt=Decimal("0"))
    small_account_min_credit_2leg_inr: Decimal = Field(default=Decimal("20.00"), ge=Decimal("0"))
    small_account_min_credit_4leg_inr: Decimal = Field(default=Decimal("35.00"), ge=Decimal("0"))
    regime_expectancy_min_cell_n: int = Field(default=50, ge=1, le=10000)
    regime_expectancy_shrinkage_k: int = Field(default=50, ge=1, le=10000)
    broker_sl_order_type: str = "STOPLOSS_LIMIT"
    broker_sl_limit_buffer_pct: Decimal = Field(default=Decimal("2.00"), ge=Decimal("0"), le=Decimal("50.00"))
    condor_adjustment_enabled: bool = False
    condor_adjustment_trigger_delta: Decimal = Field(default=Decimal("0.25"), gt=Decimal("0"), lt=Decimal("1.00"))
    condor_adjustment_min_roll_credit_pct: Decimal = Field(
        default=Decimal("25.00"), ge=Decimal("0"), le=Decimal("100.00")
    )

    # Phase 5: Scaling ladder enforcement & safety-incident manual review
    ladder_enforce_live_gate: bool = True  # safe default: PAPER_SHADOW strategies are ladder-blocked from live
    ladder_paper_min_days: int = Field(default=42, ge=1, le=365)
    ladder_paper_min_trades: int = Field(default=50, ge=1, le=1000)
    ladder_paper_max_drawdown_pct: float = Field(default=8.0, gt=0.0, le=50.0)
    ladder_micro_min_trades: int = Field(default=30, ge=1, le=500)
    ladder_micro_max_divergence_pct: float = Field(default=30.0, ge=1.0, le=100.0)
    ladder_scale_min_trades: int = Field(default=50, ge=1, le=500)
    ladder_scale_equity_step_inr: Decimal = Field(default=Decimal("100000.00"), gt=Decimal("0"))
    ladder_demotion_window_trades: int = Field(default=30, ge=5, le=200)

    # Phase 6: Edge, Execution, Intelligence & Control settings
    zerodha_api_key: str = ""
    zerodha_api_secret: str = ""
    zerodha_access_token: str = ""
    zerodha_base_url: str = "https://api.kite.trade"
    secondary_quote_broker: str = ""
    quote_crosscheck_max_divergence_pct: float = Field(default=1.5, gt=0.05, le=20.0)
    gex_v2_enforce_validation_gate: bool = True
    svi_wing_mispricing_threshold_pts: float = Field(default=1.5, gt=0.1, le=20.0)
    regime_classifier_version: str = "v1.0.0"
    classifier_shadow_min_days: int = Field(default=28, ge=1, le=365)
    classifier_shadow_min_trades: int = Field(default=30, ge=1, le=500)
    frontend_base_url: str = "http://localhost:3000"

    # Angel One SmartAPI
    angel_api_key: str = ""
    angel_client_id: str = ""
    angel_password: str = ""
    angel_totp_secret: str = ""
    angel_static_ip: str = ""
    angel_order_tag_prefix: str = "AIOI"
    angel_scrip_master_url: str = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
    angel_ops_limit_per_second: int = Field(default=10, ge=1, le=10)
    angel_ops_alert_threshold_pct: float = Field(default=80.0, ge=10.0, le=100.0)

    # Marketable-limit & patient-entry execution settings (SEBI algo compliant — never MARKET/IOC)
    marketable_limit_index_band_pct: Decimal = Field(default=Decimal("0.75"), gt=Decimal("0"), le=Decimal("10"))
    marketable_limit_stock_band_pct: Decimal = Field(default=Decimal("1.50"), gt=Decimal("0"), le=Decimal("15"))
    marketable_limit_max_steps: int = Field(default=3, ge=1, le=3)
    marketable_limit_max_duration_seconds: float = Field(default=90.0, gt=0.0, le=90.0)
    entry_chase_max_steps: int = Field(default=3, ge=1, le=5)
    entry_chase_max_duration_seconds: float = Field(default=45.0, gt=0.0, le=60.0)

    # Capital & Risk Defaults (INR)
    initial_capital_inr: Decimal = Decimal("50000.00")
    default_risk_per_trade_pct: Decimal = Decimal("0.50")
    max_risk_per_trade_pct: Decimal = Decimal("1.00")
    daily_loss_limit_pct: Decimal = Decimal("2.00")
    weekly_loss_limit_pct: Decimal = Decimal("4.00")
    max_simultaneous_positions: int = Field(default=2, ge=1, le=20)
    consecutive_loss_pause_count: int = Field(default=2, ge=1, le=10)
    max_open_exposure_pct: Decimal = Decimal("40.00")
    market_data_stale_ms: int = 5000
    ws_max_tokens_per_session: int = Field(default=1000, ge=10, le=1000)
    option_chain_record_interval_seconds: int = Field(default=60, ge=15, le=600)
    # History-recorder hardening (audit E2/E6/E8/E10)
    recorder_expiries_to_record: int = Field(default=2, ge=1, le=4)
    recorder_strike_radius: int = Field(default=12, ge=1, le=25)
    record_paper_chains: bool = False
    recorder_stall_alert_seconds: int = Field(default=180, ge=30, le=3600)
    recorder_min_completeness_pct: float = Field(default=95.0, ge=0.0, le=100.0)
    recorder_tick_option_radius: int = Field(default=4, ge=0, le=10)
    recorder_archive_after_days: int = Field(default=180, ge=30, le=3650)
    recorder_archive_dir: str = "data/recorder_archive"
    stock_fno_watchlist_symbols: str = "RELIANCE,HDFCBANK,ICICIBANK,INFY,TCS,SBIN"
    tick_persist_flush_interval_seconds: float = Field(default=2.0, ge=0.2, le=30.0)
    min_symbol_data_quality_score: float = Field(default=50.0, ge=0.0, le=100.0)
    economic_calendar_path: str = ""
    event_risk_buffer_minutes: int = Field(default=30, ge=0, le=240)

    # Telegram Notifications & Advanced Automation Controls
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_webhook_secret: str = ""
    # Public HTTPS URL Telegram should POST callbacks to (…/api/v1/notifications/telegram/webhook).
    # When set (with token + webhook secret), the app registers it via setWebhook on startup.
    telegram_webhook_url: str = ""
    # Extra Telegram user ids allowed to use bot buttons/commands (comma-separated).
    # The configured chat id is always allowed; for private chats chat id == user id.
    telegram_allowed_user_ids: str = ""
    # Delivery outbox tuning: max attempts before a delivery is marked DEAD.
    telegram_delivery_max_attempts: int = Field(default=6, ge=1, le=20)
    smart_limit_chase_enabled: bool = True
    adaptive_learning_enabled: bool = True
    after_hours_testing_override: bool = False
    nse_custom_holidays: str = ""
    nse_holiday_calendar_path: str = ""

    @field_validator("broker_adapter", mode="before")
    @classmethod
    def _normalize_broker_adapter(cls, value: Any) -> Any:
        # Persisted/legacy values may arrive upper-cased ("MOCK"); normalize
        # instead of failing validation (runtime overrides are now validated).
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("trading_mode", mode="before")
    @classmethod
    def _normalize_trading_mode(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("cors_origins")
    @classmethod
    def _clean_cors(cls, value: str) -> str:
        return ",".join(origin.strip() for origin in value.split(",") if origin.strip())

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @model_validator(mode="after")
    def _validate_secrets(self) -> Settings:
        placeholders = {"", "CHANGE_ME_GENERATE_STRONG_RANDOM_SECRET_AT_LEAST_32_CHARS", "CHANGE_ME_32_BYTE_BASE64_KEY"}
        if self.environment in {"staging", "production"}:
            if self.jwt_secret_key in placeholders or len(self.jwt_secret_key) < 32:
                raise ValueError("JWT_SECRET_KEY must be >= 32 characters in staging/production")
            if self.encryption_master_key in placeholders or len(self.encryption_master_key) < 32:
                raise ValueError("ENCRYPTION_MASTER_KEY must be configured in staging/production")
            if "*" in self.cors_origin_list:
                raise ValueError("Wildcard CORS origins are forbidden in staging/production")
        elif self.environment == "test" or self.allow_ephemeral_dev_secrets:
            # Ephemeral per-process keys are acceptable ONLY in tests or when a
            # developer explicitly opts in: they make vault-encrypted MFA and
            # broker secrets undecryptable after any restart or across workers.
            if self.jwt_secret_key in placeholders or len(self.jwt_secret_key) < 32:
                object.__setattr__(self, "jwt_secret_key", secrets.token_urlsafe(48))
            if self.encryption_master_key in placeholders or len(self.encryption_master_key) < 32:
                object.__setattr__(self, "encryption_master_key", secrets.token_urlsafe(48))
        else:
            missing = []
            if self.jwt_secret_key in placeholders or len(self.jwt_secret_key) < 32:
                missing.append("JWT_SECRET_KEY")
            if self.encryption_master_key in placeholders or len(self.encryption_master_key) < 32:
                missing.append("ENCRYPTION_MASTER_KEY")
            if missing:
                raise ValueError(
                    f"{' and '.join(missing)} must be set to a strong random value (>= 32 chars) "
                    "before startup; refusing to generate ephemeral keys that would orphan stored "
                    "MFA/broker secrets. Generate one with: "
                    "python -c \"import secrets; print(secrets.token_urlsafe(48))\" "
                    "and put it in .env (or set ALLOW_EPHEMERAL_DEV_SECRETS=true for throwaway local runs)."
                )

        # Allow seamless local development outside Docker when compose hostnames ("postgres"/"redis") don't resolve
        if self.environment == "development":
            if "@postgres:" in self.database_url and not _host_resolves("postgres"):
                object.__setattr__(self, "database_url", "sqlite+aiosqlite:///./ai_options_dev.db")
                object.__setattr__(self, "sync_database_url", "sqlite:///./ai_options_dev.db")
            if "redis://redis:" in self.redis_url and not _host_resolves("redis"):
                object.__setattr__(self, "redis_url", self.redis_url.replace("redis://redis:", "redis://localhost:"))
                object.__setattr__(
                    self, "celery_broker_url", self.celery_broker_url.replace("redis://redis:", "redis://localhost:")
                )
                object.__setattr__(
                    self,
                    "celery_result_backend",
                    self.celery_result_backend.replace("redis://redis:", "redis://localhost:"),
                )
        return self


_runtime_overrides: dict[str, Any] = {}
_validated_runtime_settings: Settings | None = None


@lru_cache
def _base_settings() -> Settings:
    return Settings()


def _revalidate_runtime_settings() -> Settings:
    """Rebuild effective settings from base + overrides through full validation.

    Runtime overrides must never bypass Settings validators (the previous
    model_copy(update=...) path skipped every safety check), so the merged
    mapping is round-tripped through Settings.model_validate.
    """
    global _validated_runtime_settings
    merged = {**_base_settings().model_dump(), **_runtime_overrides}
    _validated_runtime_settings = Settings.model_validate(merged)
    return _validated_runtime_settings


def get_settings() -> Settings:
    if _validated_runtime_settings is not None:
        return _validated_runtime_settings
    return _base_settings()


def cache_clear() -> None:
    global _validated_runtime_settings
    _base_settings.cache_clear()
    _runtime_overrides.clear()
    _validated_runtime_settings = None


get_settings.cache_clear = cache_clear  # type: ignore[attr-defined]


def apply_runtime_overrides(**updates: Any) -> Settings:
    """Apply validated runtime overrides (e.g. mode/broker switcher or decrypted DB vault credentials)."""
    for k, v in updates.items():
        if v is not None:
            _runtime_overrides[k] = v
    return _revalidate_runtime_settings()


def clear_broker_runtime_overrides() -> None:
    """Clear runtime Angel One credential overrides so base environment configuration takes effect."""
    for key in ("angel_api_key", "angel_client_id", "angel_password", "angel_totp_secret", "angel_static_ip"):
        _runtime_overrides.pop(key, None)
    if _validated_runtime_settings is not None:
        _revalidate_runtime_settings()


def clear_runtime_overrides() -> None:
    global _validated_runtime_settings
    _runtime_overrides.clear()
    _validated_runtime_settings = None
