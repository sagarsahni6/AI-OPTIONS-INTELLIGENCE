from __future__ import annotations

import secrets
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from typing import Literal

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


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Application
    app_name: str = "AI Options Intelligence"
    app_version: str = "0.1.0"
    environment: Literal["development", "test", "staging", "production"] = "development"
    debug: bool = False
    timezone: str = "Asia/Kolkata"
    log_level: str = "INFO"

    # Execution safety defaults
    trading_mode: TradingMode = TradingMode.PAPER
    live_execution_enabled: bool = False
    broker_adapter: Literal["mock", "angel_one"] = "mock"

    # Security
    jwt_secret_key: str = ""
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7
    encryption_master_key: str = ""
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"
    mfa_issuer: str = "AI Options Intelligence"
    rate_limit_per_minute: int = 300
    auth_rate_limit_per_minute: int = 20

    # Database & Redis
    database_url: str = "sqlite+aiosqlite:///./ai_options_dev.db"
    sync_database_url: str = "sqlite:///./ai_options_dev.db"
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"

    # Hosted NVIDIA NIM
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_api_key: str = ""
    nvidia_request_timeout_seconds: int = 30
    nvidia_max_retries: int = 3
    nim_model_primary_reasoning: str = ""
    nim_model_fast_analytical: str = ""
    nim_model_independent_reviewer: str = ""
    nim_model_fallback: str = ""

    # Angel One SmartAPI
    angel_api_key: str = ""
    angel_client_id: str = ""
    angel_password: str = ""
    angel_totp_secret: str = ""
    angel_static_ip: str = ""
    angel_order_tag_prefix: str = "AIOI"
    angel_scrip_master_url: str = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"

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
        else:
            if self.jwt_secret_key in placeholders or len(self.jwt_secret_key) < 32:
                object.__setattr__(self, "jwt_secret_key", secrets.token_urlsafe(48))
            if self.encryption_master_key in placeholders or len(self.encryption_master_key) < 32:
                object.__setattr__(self, "encryption_master_key", secrets.token_urlsafe(48))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
