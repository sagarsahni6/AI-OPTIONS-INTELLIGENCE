from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any


@dataclass(frozen=True, slots=True)
class StrategySpec:
    strategy_code: str
    name: str
    version: str
    category: str  # BUYING, DEFINED_RISK_SELLING, SCALPING
    trading_style: str  # SCALPING, INTRADAY, SWING
    description: str
    is_defined_risk: bool
    eligible_regimes: tuple[str, ...]
    required_indicators: tuple[str, ...]
    required_market_data: tuple[str, ...]
    entry_rules: dict[str, Any]
    exit_rules: dict[str, Any]
    stop_loss_method: str
    target_method: str
    max_holding_minutes: int
    min_liquidity_score: Decimal
    max_spread_pct: Decimal
    min_reward_to_risk: Decimal
    min_dte_days: int
    invalidation_rules: tuple[str, ...]
    backtest_config: dict[str, Any] = field(default_factory=dict)
    asset_class: str = "OPTIONS"  # OPTIONS, FUTURES, EQUITY


@dataclass(slots=True)
class StrategyLegBlueprint:
    token: str
    trading_symbol: str
    option_type: str  # CE, PE, FUT, EQ
    side: str  # BUY or SELL
    strike_price: Decimal
    expiry_date: date
    lot_size: int
    lots: int
    entry_price: Decimal
    bid_price: Decimal | None
    ask_price: Decimal | None
    liquidity_score: Decimal
    delta: Decimal | None = None
    gamma: Decimal | None = None
    theta: Decimal | None = None
    vega: Decimal | None = None
    prob_itm: Decimal | None = None
    exchange: str = "NFO"
    instrument_type: str = "OPT"


@dataclass(slots=True)
class GeneratedStrategyCandidate:
    strategy_code: str
    strategy_name: str
    strategy_version: str
    underlying_name: str
    direction: str  # BULLISH, BEARISH, NEUTRAL
    trading_style: str
    legs: list[StrategyLegBlueprint]
    proposed_entry_price: Decimal
    stop_loss_price: Decimal
    target_price: Decimal
    max_loss_per_lot_inr: Decimal
    max_profit_per_lot_inr: Decimal | None
    estimated_margin_per_lot_inr: Decimal
    reward_to_risk: Decimal
    breakevens: list[Decimal]
    quality_score: Decimal
    score_breakdown: dict[str, Any]
    invalidation_rules: list[str]
    status: str  # CANDIDATE or WAIT
    net_greeks: dict[str, str] = field(default_factory=dict)
    prob_of_profit_pct: Decimal | None = None
    return_on_margin_pct: Decimal | None = None
    expected_value_inr: Decimal | None = None
    entry_rule_failures: list[str] = field(default_factory=list)
