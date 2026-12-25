"""Pydantic request models for the POP Strategy Generator API.

Response payloads are plain dicts built by the service layer (money as
strings, percentages as numbers) per the frozen design contract.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

KNOWN_FAMILIES: frozenset[str] = frozenset(
    {
        "VERTICAL",
        "IRON_CONDOR",
        "IRON_BUTTERFLY",
        "LONG_BUTTERFLY",
        "BWB",
        "RATIO",
        "JADE_LIZARD",
        "REVERSE_JADE_LIZARD",
    }
)

HorizonMode = Literal["AUTO", "INTRADAY", "TO_EXPIRY"]
ExpiryMode = Literal["SINGLE", "MULTI"]
DirectionFilter = Literal["ALL", "BULLISH", "BEARISH", "NEUTRAL"]
PayoffFilter = Literal["ALL", "CREDIT", "DEBIT"]


class GenerateRequest(BaseModel):
    underlying: str = Field(default="NIFTY", min_length=1, max_length=64)
    expiry_date: date | None = None
    expiry_mode: ExpiryMode = "SINGLE"
    horizon: HorizonMode = "AUTO"
    pop_target_pct: Decimal | None = Field(default=None, ge=Decimal("5"), le=Decimal("95"))
    profit_target_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("100"))
    max_loss_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("100"))
    capital_inr: Decimal | None = Field(default=None, gt=Decimal("0"))
    preset: str | None = Field(default=None, max_length=32)
    families: list[str] | None = None
    direction: DirectionFilter = "ALL"
    payoff_type: PayoffFilter = "ALL"
    wing_width_min_steps: int | None = Field(default=None, ge=1, le=6)
    wing_width_max_steps: int | None = Field(default=None, ge=1, le=6)
    include_near_misses: bool = True
    source: str = Field(default="LIVE", pattern=r"^(LIVE|RECORDED)$")
    snapshot_ts: datetime | None = None


class ConfirmRequest(BaseModel):
    confirmed: bool = False


class SavedToggleRequest(BaseModel):
    saved: bool = True


class BacktestRequest(BaseModel):
    underlying: str = Field(default="NIFTY", min_length=1, max_length=64)
    start_date: date
    end_date: date
    horizon: HorizonMode = "AUTO"
    pop_target_pct: Decimal = Field(default=Decimal("30"), ge=Decimal("5"), le=Decimal("95"))
    profit_target_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("100"))
    max_loss_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("100"))
    capital_inr: Decimal | None = Field(default=None, gt=Decimal("0"))
    families: list[str] | None = None
    direction: DirectionFilter = "ALL"
    payoff_type: PayoffFilter = "ALL"
    include_paper: bool = False
