"""Universe quality layer for Equity Delivery (Layer 1).

- Liquidity floors: 20-session median traded value + delivery-value floor.
- ASM/GSM surveillance exclusion via defensive NSE list parsing; fetch
  failure -> status UNAVAILABLE and surveillance=None (flagged, never
  silently treated as clean).
- Tiers: CORE (liquid Nifty core) / MOMENTUM (liquid breakout universe) /
  WATCH_ONLY (everything else — scanned for information, never sized).
- Corporate-action adjustment (splits/bonus) + ex-date entry blackout.
  Fetch failure -> adjustment UNAVAILABLE, candles used as-is and flagged.
"""

from __future__ import annotations

import csv
import io
import re
import statistics
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import httpx

from app.core.cache import shared_cache
from app.core.logging import get_logger
from app.core.time_utils import IST, utc_now
from app.equity_delivery.universe import (
    NIFTY_CORE_UNIVERSE,
    SMALLCAP_BREAKOUT_UNIVERSE,
    EquityCandidate,
)

logger = get_logger(__name__)

TIER_CORE = "CORE"
TIER_MOMENTUM = "MOMENTUM"
TIER_WATCH_ONLY = "WATCH_ONLY"

MIN_MEDIAN_TURNOVER_CR = 5.0
MIN_MEDIAN_DELIVERY_VALUE_CR = 1.0

_CORE_SYMBOLS = {c.symbol for c in NIFTY_CORE_UNIVERSE}
_MOMENTUM_SYMBOLS = {c.symbol for c in SMALLCAP_BREAKOUT_UNIVERSE}


@dataclass(frozen=True)
class LiquidityMetrics:
    median_turnover_cr: float | None
    median_delivery_value_cr: float | None
    turnover_ok: bool | None  # None = insufficient data
    delivery_ok: bool | None
    data_status: str  # AVAILABLE | UNAVAILABLE


@dataclass(frozen=True)
class UniverseVerdict:
    symbol: str
    tier: str
    liquidity: LiquidityMetrics
    surveillance: bool | None  # True = on ASM/GSM; None = unknown
    surveillance_status: str  # AVAILABLE | UNAVAILABLE
    tradeable: bool
    veto_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "tier": self.tier,
            "median_turnover_cr": self.liquidity.median_turnover_cr,
            "delivery_volume_ok": self.liquidity.delivery_ok,
            "surveillance": self.surveillance,
            "surveillance_status": self.surveillance_status,
            "tradeable": self.tradeable,
            "veto_reasons": list(self.veto_reasons),
        }


def compute_liquidity(
    closes: list[float],
    volumes: list[float],
    delivery_series: list[dict[str, Any]] | None = None,
    *,
    min_turnover_cr: float = MIN_MEDIAN_TURNOVER_CR,
    min_delivery_value_cr: float = MIN_MEDIAN_DELIVERY_VALUE_CR,
) -> LiquidityMetrics:
    n = min(len(closes), len(volumes))
    if n < 20:
        return LiquidityMetrics(None, None, None, None, "UNAVAILABLE")
    traded_values_cr = [
        (float(closes[i]) * float(volumes[i])) / 1e7 for i in range(n - 20, n)
    ]
    median_tv = round(statistics.median(traded_values_cr), 2)
    turnover_ok = median_tv >= min_turnover_cr

    median_del_value: float | None = None
    delivery_ok: bool | None = None
    if delivery_series:
        del_values = [
            (float(p.get("delivery_qty") or 0) * float(closes[-1])) / 1e7
            for p in delivery_series[-20:]
            if (p.get("delivery_qty") or 0) > 0
        ]
        if len(del_values) >= 10:
            median_del_value = round(statistics.median(del_values), 2)
            delivery_ok = median_del_value >= min_delivery_value_cr
    return LiquidityMetrics(median_tv, median_del_value, turnover_ok, delivery_ok, "AVAILABLE")


def base_tier_for_symbol(symbol: str) -> str:
    sym = symbol.strip().upper().removesuffix("-EQ")
    if sym in _CORE_SYMBOLS:
        return TIER_CORE
    if sym in _MOMENTUM_SYMBOLS:
        return TIER_MOMENTUM
    return TIER_WATCH_ONLY


def evaluate_universe_candidate(
    candidate: EquityCandidate,
    *,
    closes: list[float],
    volumes: list[float],
    delivery_series: list[dict[str, Any]] | None = None,
    surveillance_symbols: set[str] | None = None,
    surveillance_status: str = "UNAVAILABLE",
) -> UniverseVerdict:
    liquidity = compute_liquidity(
        closes,
        volumes,
        delivery_series,
        min_turnover_cr=max(MIN_MEDIAN_TURNOVER_CR, min(candidate.min_avg_turnover_cr, 25.0)),
    )
    sym = candidate.symbol.strip().upper()
    surveillance: bool | None = None
    if surveillance_status == "AVAILABLE" and surveillance_symbols is not None:
        surveillance = sym in surveillance_symbols

    vetoes: list[str] = []
    tier = base_tier_for_symbol(sym)
    if tier == TIER_WATCH_ONLY:
        vetoes.append("WATCH_ONLY_TIER: not in Core/Momentum universe")
    if liquidity.turnover_ok is False:
        vetoes.append(
            f"LIQUIDITY_FLOOR: 20d median traded value ₹{liquidity.median_turnover_cr}cr below floor"
        )
    elif liquidity.turnover_ok is None:
        vetoes.append("LIQUIDITY_UNKNOWN: insufficient candle history")
    if liquidity.delivery_ok is False:
        vetoes.append(
            f"DELIVERY_FLOOR: median delivery value ₹{liquidity.median_delivery_value_cr}cr below floor"
        )
    if surveillance is True:
        vetoes.append("SURVEILLANCE: symbol on NSE ASM/GSM list")

    tradeable = (
        tier != TIER_WATCH_ONLY
        and liquidity.turnover_ok is True
        and liquidity.delivery_ok is not False
        and surveillance is not True
    )
    if not tradeable and tier != TIER_WATCH_ONLY:
        tier = TIER_WATCH_ONLY
    return UniverseVerdict(
        symbol=sym,
        tier=tier,
        liquidity=liquidity,
        surveillance=surveillance,
        surveillance_status=surveillance_status,
        tradeable=tradeable,
        veto_reasons=tuple(vetoes),
    )


# ---------------------------------------------------------------------------
# ASM/GSM surveillance lists (defensive; honest-empty on failure)
# ---------------------------------------------------------------------------

_ASM_URL = "https://www.nseindia.com/api/reportASM"
_GSM_URL = "https://www.nseindia.com/api/reportGSM"


def parse_surveillance_payload(payload: Any) -> set[str]:
    """Extract symbols from NSE ASM/GSM API payloads (list or nested dicts)."""
    symbols: set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("symbol", "Symbol", "SYMBOL"):
                val = node.get(key)
                if isinstance(val, str) and val.strip():
                    symbols.add(val.strip().upper())
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)
    return symbols


def parse_surveillance_csv(csv_text: str) -> set[str]:
    if not csv_text or "SYMBOL" not in csv_text.upper():
        return set()
    symbols: set[str] = set()
    reader = csv.DictReader(io.StringIO(csv_text))
    for raw_row in reader:
        row = {str(k or "").strip().upper(): str(v or "").strip() for k, v in raw_row.items()}
        sym = row.get("SYMBOL", "").upper()
        if sym:
            symbols.add(sym)
    return symbols


class SurveillanceFetcher:
    """Fetches NSE ASM + GSM symbol sets; honest UNAVAILABLE on any failure."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def get_surveillance_symbols(self) -> tuple[set[str] | None, str]:
        cache_key = f"delivery:surveillance:{utc_now().astimezone(IST).strftime('%Y%m%d')}"
        if self._transport is None:
            cached = await shared_cache.get_json(cache_key)
            if isinstance(cached, dict) and isinstance(cached.get("symbols"), list):
                return set(cached["symbols"]), "AVAILABLE"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json,*/*",
            "Referer": "https://www.nseindia.com/reports/asm",
        }
        symbols: set[str] = set()
        ok = False
        try:
            async with httpx.AsyncClient(
                timeout=4.5, headers=headers, transport=self._transport, follow_redirects=True
            ) as client:
                for url in (_ASM_URL, _GSM_URL):
                    try:
                        res = await client.get(url)
                        if res.status_code != 200:
                            continue
                        try:
                            parsed = parse_surveillance_payload(res.json())
                        except Exception:
                            parsed = parse_surveillance_csv(res.text)
                        if parsed:
                            symbols |= parsed
                            ok = True
                    except Exception as exc:
                        logger.debug("surveillance_fetch_failed", url=url, error=str(exc))
        except Exception as exc:
            logger.debug("surveillance_client_failed", error=str(exc))
        if not ok:
            return None, "UNAVAILABLE"
        if self._transport is None:
            await shared_cache.set_json(cache_key, {"symbols": sorted(symbols)}, ttl_seconds=21600)
        return symbols, "AVAILABLE"


# ---------------------------------------------------------------------------
# Corporate actions: adjustment + ex-date blackout
# ---------------------------------------------------------------------------

_SPLIT_RE = re.compile(r"split|sub-?division", re.IGNORECASE)
_BONUS_RE = re.compile(r"bonus", re.IGNORECASE)
_RATIO_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[:/]\s*(\d+(?:\.\d+)?)")


@dataclass(frozen=True)
class CorporateAction:
    symbol: str
    ex_date: date
    action_type: str  # SPLIT | BONUS | DIVIDEND | OTHER
    factor: float  # price divisor for SPLIT/BONUS (e.g. 2.0 for 1:1 bonus); 1.0 otherwise
    raw_subject: str = ""


def parse_corporate_action_subject(subject: str) -> tuple[str, float]:
    """Classify an NSE CA subject line and extract the price factor."""
    text = subject or ""
    m = _RATIO_RE.search(text)
    if _SPLIT_RE.search(text):
        # "Split 1:5" / FV 10 -> 2: factor = new shares per old share.
        if m:
            a, b = float(m.group(1)), float(m.group(2))
            factor = max(a, b) / min(a, b) if min(a, b) > 0 else 1.0
            return "SPLIT", round(factor, 4)
        return "SPLIT", 1.0
    if _BONUS_RE.search(text):
        if m:
            a, b = float(m.group(1)), float(m.group(2))
            # "Bonus 1:1" -> 1 new per 1 held -> factor 2.
            factor = (a + b) / b if b > 0 else 1.0
            return "BONUS", round(factor, 4)
        return "BONUS", 1.0
    if "dividend" in text.lower():
        return "DIVIDEND", 1.0
    return "OTHER", 1.0


def adjust_ohlc_for_actions(
    bars: list[dict[str, Any]],
    actions: list[CorporateAction],
) -> list[dict[str, Any]]:
    """Adjust pre-ex-date OHLC/volume for splits & bonuses.

    bars: chronological dicts with keys date (date), open, high, low, close,
    volume. Dividends are NOT price-adjusted (documented limitation).
    """
    price_actions = [a for a in actions if a.action_type in {"SPLIT", "BONUS"} and a.factor > 1.0]
    if not price_actions:
        return [dict(b) for b in bars]
    adjusted: list[dict[str, Any]] = []
    for bar in bars:
        factor = 1.0
        for act in price_actions:
            if bar["date"] < act.ex_date:
                factor *= act.factor
        out = dict(bar)
        if factor != 1.0:
            for key in ("open", "high", "low", "close"):
                out[key] = round(float(out[key]) / factor, 4)
            out["volume"] = int(float(out["volume"]) * factor)
            out["ca_adjusted"] = True
        adjusted.append(out)
    return adjusted


def ex_date_blackout(
    actions: list[CorporateAction],
    *,
    today: date,
    sessions_before: int = 1,
) -> tuple[bool, str]:
    """Block new entries within ``sessions_before`` sessions of an ex-date."""
    for act in actions:
        delta = (act.ex_date - today).days
        if 0 <= delta <= sessions_before + 2:  # calendar approximation incl. weekend
            return True, f"EX_DATE_BLACKOUT: {act.action_type} ex-date {act.ex_date.isoformat()}"
    return False, ""


class CorporateActionFetcher:
    """Defensive NSE corporate-actions fetcher; honest-empty on failure."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def get_actions(self, symbol: str, *, lookback_days: int = 400) -> tuple[list[CorporateAction], str]:
        sym = symbol.strip().upper().removesuffix("-EQ")
        cache_key = f"delivery:corp_actions:{sym}:{utc_now().astimezone(IST).strftime('%Y%m%d')}"
        if self._transport is None:
            cached = await shared_cache.get_json(cache_key)
            if isinstance(cached, dict) and isinstance(cached.get("actions"), list):
                return [self._from_dict(a) for a in cached["actions"]], "AVAILABLE"
        today = utc_now().astimezone(IST).date()
        from_dt = (today - timedelta(days=lookback_days)).strftime("%d-%m-%Y")
        to_dt = (today + timedelta(days=30)).strftime("%d-%m-%Y")
        url = (
            "https://www.nseindia.com/api/corporates-corporateActions"
            f"?index=equities&symbol={sym}&from_date={from_dt}&to_date={to_dt}"
        )
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json,*/*",
            "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-actions",
        }
        actions: list[CorporateAction] = []
        status = "UNAVAILABLE"
        try:
            async with httpx.AsyncClient(
                timeout=4.5, headers=headers, transport=self._transport, follow_redirects=True
            ) as client:
                res = await client.get(url)
                if res.status_code == 200:
                    payload = res.json()
                    rows = payload if isinstance(payload, list) else payload.get("data") or []
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        ex_raw = str(row.get("exDate") or row.get("ex_date") or "")[:10]
                        try:
                            ex_dt = date.fromisoformat(ex_raw)
                        except ValueError:
                            continue
                        subject = str(row.get("subject") or row.get("purpose") or "")
                        action_type, factor = parse_corporate_action_subject(subject)
                        actions.append(
                            CorporateAction(sym, ex_dt, action_type, factor, subject[:160])
                        )
                    status = "AVAILABLE"
        except Exception as exc:
            logger.debug("corp_actions_fetch_failed", symbol=sym, error=str(exc))
        if status == "AVAILABLE" and self._transport is None:
            await shared_cache.set_json(
                cache_key,
                {"actions": [self._to_dict(a) for a in actions]},
                ttl_seconds=21600,
            )
        return actions, status

    @staticmethod
    def _to_dict(act: CorporateAction) -> dict[str, Any]:
        return {
            "symbol": act.symbol,
            "ex_date": act.ex_date.isoformat(),
            "action_type": act.action_type,
            "factor": act.factor,
            "raw_subject": act.raw_subject,
        }

    @staticmethod
    def _from_dict(raw: dict[str, Any]) -> CorporateAction:
        return CorporateAction(
            symbol=str(raw.get("symbol") or ""),
            ex_date=date.fromisoformat(str(raw["ex_date"])[:10]),
            action_type=str(raw.get("action_type") or "OTHER"),
            factor=float(raw.get("factor") or 1.0),
            raw_subject=str(raw.get("raw_subject") or ""),
        )
