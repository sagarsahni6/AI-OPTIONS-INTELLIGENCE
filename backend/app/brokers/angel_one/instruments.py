from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.brokers.base import InstrumentSpec

SUPPORTED_INDICES = {"NIFTY", "BANKNIFTY", "FINNIFTY"}

# Configurable exchange freeze limits (units, updated dynamically when provided by master/settings)
DEFAULT_FREEZE_QUANTITIES: dict[str, int] = {
    "NIFTY": 1800,
    "BANKNIFTY": 900,
    "FINNIFTY": 1800,
}


def _parse_decimal(raw: Any, scale: Decimal = Decimal("1"), default: Decimal | None = None) -> Decimal | None:
    if raw is None or raw == "":
        return default
    try:
        val = Decimal(str(raw))
        return val / scale
    except (InvalidOperation, ValueError):
        return default


def _parse_expiry(raw: Any) -> date | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip().upper()
    for fmt in ("%d%b%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _extract_option_type(trading_symbol: str, instrument_type: str) -> str | None:
    if not instrument_type.startswith("OPT"):
        return None
    upper = trading_symbol.upper()
    if upper.endswith("CE"):
        return "CE"
    if upper.endswith("PE"):
        return "PE"
    return None


def parse_scrip_master_records(
    records: list[dict[str, Any]],
    *,
    eligible_underlyings: set[str] | None = None,
    freeze_overrides: dict[str, int] | None = None,
) -> list[InstrumentSpec]:
    """Normalize Angel One OpenAPIScripMaster.json records into InstrumentSpec models.

    Angel One encodes derivative strikes and tick sizes scaled by 100.
    Equities/indices use negative sentinel strikes such as '-1.000000'.
    """
    freeze_map = {**DEFAULT_FREEZE_QUANTITIES, **(freeze_overrides or {})}
    parsed: list[InstrumentSpec] = []

    for row in records:
        exchange = str(row.get("exch_seg", "")).strip().upper()
        if exchange not in {"NSE", "NFO"}:
            continue

        token = str(row.get("token", "")).strip()
        trading_symbol = str(row.get("symbol", "")).strip()
        underlying_name = str(row.get("name", "")).strip().upper()
        inst_type = str(row.get("instrumenttype", "")).strip().upper()

        if not token or not trading_symbol or not underlying_name:
            continue

        # Identify cash equities, indices, and F&O contracts
        if exchange == "NSE" and inst_type == "":
            if underlying_name in SUPPORTED_INDICES or trading_symbol.endswith("-EQ"):
                normalized_type = "INDEX" if underlying_name in SUPPORTED_INDICES else "EQ"
            else:
                normalized_type = "EQ"
        elif inst_type in {"OPTIDX", "OPTSTK", "FUTIDX", "FUTSTK"}:
            normalized_type = inst_type
        elif exchange == "NSE" and inst_type in {"AMXIDX", "INDEX"}:
            normalized_type = "INDEX"
        else:
            continue

        if eligible_underlyings is not None and underlying_name not in eligible_underlyings:
            # Keep cash equity if same underlying or supported index
            if underlying_name not in SUPPORTED_INDICES:
                continue

        expiry_dt = _parse_expiry(row.get("expiry"))
        raw_strike = _parse_decimal(row.get("strike"), scale=Decimal("100"))
        strike_price = raw_strike if raw_strike is not None and raw_strike > Decimal("0") else None

        tick_size = _parse_decimal(row.get("tick_size"), scale=Decimal("100"), default=Decimal("0.05"))
        if tick_size is None or tick_size <= Decimal("0"):
            tick_size = Decimal("0.05")

        try:
            lot_size = max(1, int(float(str(row.get("lotsize", "1")))))
        except (TypeError, ValueError):
            lot_size = 1

        option_type = _extract_option_type(trading_symbol, normalized_type)
        freeze_qty = freeze_map.get(underlying_name)

        parsed.append(
            InstrumentSpec(
                exchange=exchange,
                token=token,
                trading_symbol=trading_symbol,
                underlying_name=underlying_name,
                instrument_type=normalized_type,
                option_type=option_type,
                expiry_date=expiry_dt,
                strike_price=strike_price,
                lot_size=lot_size,
                tick_size=tick_size,
                freeze_quantity=freeze_qty,
                is_eligible_fno=normalized_type in {"OPTIDX", "OPTSTK", "FUTIDX", "FUTSTK"}
                or underlying_name in SUPPORTED_INDICES,
                raw_spec=row,
            )
        )

    return parsed
