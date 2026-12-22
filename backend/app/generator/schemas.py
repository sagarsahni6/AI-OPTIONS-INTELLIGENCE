"""Pydantic request models for the POP Strategy Generator API.

Response payloads are plain dicts built by the service layer (money as
strings, percentages as numbers) per the frozen design contract.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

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


class GenerateRequest(BaseModel):
    underlying: str = Field(default="NIFTY", min_length=1, max_length=64)
    expiry_date: date | None = None
    pop_target_pct: Decimal | None = Field(default=None, ge=Decimal("5"), le=Decimal("95"))
    profit_target_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("100"))
    max_loss_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("100"))
    capital_inr: Decimal | None = Field(default=None, gt=Decimal("0"))
    preset: str | None = Field(default=None, max_length=32)
    families: list[str] | None = None
    source: str = Field(default="LIVE", pattern=r"^(LIVE|RECORDED)$")
    snapshot_ts: datetime | None = None


class ConfirmRequest(BaseModel):
    confirmed: bool = False


class BacktestRequest(BaseModel):
    underlying: str = Field(default="NIFTY", min_length=1, max_length=64)
    start_date: date
    end_date: date
    pop_target_pct: Decimal = Field(default=Decimal("30"), ge=Decimal("5"), le=Decimal("95"))
    profit_target_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("100"))
    max_loss_pct: Decimal | None = Field(default=None, gt=Decimal("0"), le=Decimal("100"))
    capital_inr: Decimal | None = Field(default=None, gt=Decimal("0"))
