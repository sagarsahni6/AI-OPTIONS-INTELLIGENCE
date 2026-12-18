from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.brokers.base import InstrumentSpec

SUPPORTED_INDICES = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"}
SECTOR_INDICES = {
    "NIFTY_IT",
    "NIFTY_PHARMA",
    "NIFTY_AUTO",
    "NIFTY_METAL",
    "NIFTY_FMCG",
    "NIFTY_ENERGY",
    "NIFTY_PSU_BANK",
    "INDIA_VIX",
}

INDEX_ALIAS_MAP: dict[str, str] = {
    "NIFTY 50": "NIFTY",
    "NIFTY BANK": "BANKNIFTY",
    "NIFTY FIN SERVICE": "FINNIFTY",
    "NIFTY MID SELECT": "MIDCPNIFTY",
    "BSE SENSEX": "SENSEX",
    "SENSEX 50": "SENSEX",
    "SENSEX": "SENSEX",
    "MIDCPNIFTY": "MIDCPNIFTY",
    "FINNIFTY": "FINNIFTY",
    "BANKNIFTY": "BANKNIFTY",
    "NIFTY": "NIFTY",
    "NIFTY IT": "NIFTY_IT",
    "NIFTY PHARMA": "NIFTY_PHARMA",
    "NIFTY AUTO": "NIFTY_AUTO",
    "NIFTY METAL": "NIFTY_METAL",
    "NIFTY FMCG": "NIFTY_FMCG",
    "NIFTY ENERGY": "NIFTY_ENERGY",
    "NIFTY PSU BANK": "NIFTY_PSU_BANK",
    "INDIA VIX": "INDIA_VIX",
}

# Configurable exchange freeze limits (units, updated dynamically when provided by master/settings)
DEFAULT_FREEZE_QUANTITIES: dict[str, int] = {
    "NIFTY": 1800,
    "BANKNIFTY": 900,
    "FINNIFTY": 1800,
    "MIDCPNIFTY": 2400,
    "SENSEX": 1000,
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
    if eligible_underlyings is None:
        discovered_fno = {
            str(r.get("name", "")).strip().upper()
            for r in records
            if str(r.get("exch_seg", "")).strip().upper() in {"NFO", "BFO"}
            and str(r.get("instrumenttype", "")).strip().upper() in {"OPTIDX", "OPTSTK", "FUTIDX", "FUTSTK"}
            and str(r.get("name", "")).strip()
        }
        allowed_underlyings: set[str] | None = (
            (discovered_fno | SUPPORTED_INDICES | SECTOR_INDICES) if discovered_fno else None
        )
    else:
        allowed_underlyings = eligible_underlyings

    parsed: list[InstrumentSpec] = []

    for row in records:
        exchange = str(row.get("exch_seg", "")).strip().upper()
        if exchange not in {"NSE", "NFO", "BSE", "BFO"}:
            continue

        token = str(row.get("token", "")).strip()
        trading_symbol = str(row.get("symbol", "")).strip()
        raw_name = str(row.get("name", "")).strip().upper()
        underlying_name = INDEX_ALIAS_MAP.get(raw_name) or INDEX_ALIAS_MAP.get(trading_symbol.upper()) or raw_name
        inst_type = str(row.get("instrumenttype", "")).strip().upper()

        if not token or not trading_symbol or not underlying_name:
            continue

        # Identify cash equities, indices, and F&O contracts (ignore empty-type legacy index duplicates like 26000)
        if exchange in {"NSE", "BSE"} and inst_type == "":
            if trading_symbol.endswith("-EQ") or exchange == "BSE":
                normalized_type = "EQ"
            else:
                continue
        elif inst_type in {"OPTIDX", "OPTSTK", "FUTIDX", "FUTSTK"}:
            normalized_type = inst_type
        elif exchange in {"NSE", "BSE"} and inst_type in {"AMXIDX", "INDEX"}:
            if underlying_name not in (SUPPORTED_INDICES | SECTOR_INDICES):
                continue
            normalized_type = "INDEX"
        else:
            continue

        if allowed_underlyings is not None and normalized_type != "EQ" and underlying_name not in allowed_underlyings:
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

        raw_freeze = row.get("freeze_qty")
        try:
            parsed_freeze = int(float(str(raw_freeze))) if raw_freeze not in (None, "", "0") else None
        except (TypeError, ValueError):
            parsed_freeze = None
        freeze_qty = parsed_freeze if parsed_freeze and parsed_freeze > 0 else freeze_map.get(underlying_name)

        option_type = _extract_option_type(trading_symbol, normalized_type)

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
                is_eligible_fno=(
                    normalized_type in {"OPTIDX", "OPTSTK", "FUTIDX", "FUTSTK"}
                    or (
                        normalized_type != "INDEX"
                        and allowed_underlyings is not None
                        and underlying_name in allowed_underlyings
                    )
                    or underlying_name in SUPPORTED_INDICES
                ),
                raw_spec={"source": "angel_one", "exch_seg": exchange, "token": token},
            )
        )

    return parsed
