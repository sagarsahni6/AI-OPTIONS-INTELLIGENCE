"""As-of feature collection for the Tomorrow Market Predictor.

Every input is read from existing platform services/models — nothing is
recomputed here that another service already owns:

- Regime Lab (``app.regimes.lab``): recorded ``RegimeLabSnapshot`` rows,
  or a live ``collect_regime_lab_inputs`` read when generating in real
  time on the live broker (ATR percentile, IVP, VRP, breadth, VIX, GEX
  summary, regime probabilities).
- GEX v2 (``app.option_chain.gex_v2.compute_gex_v2_profile``) over the
  latest History Recorder ``OptionChainSnapshot`` before the target
  session: net GEX, dealer regime, gamma flip, OI walls; max pain via
  ``app.option_chain.analyzer.calculate_max_pain_strike``.
- Participant-wise FII/DII flows + OI: ``FiiDiiSnapshot`` (institutional
  automation store).
- Event calendar: ``MarketEventEntry`` (``app.intel``).
- Price OHLC: ``MarketCandle`` daily bars; daily ATR via the existing
  indicator engine on those bars.

As-of rule (strict): a feature may only use data timestamped at or
before the forecast generation time AND strictly before the target
session's open. Future-dated rows are excluded even if present in the
database. Global overnight inputs (GIFT Nifty, US close, Brent,
USDINR) have no data source in the platform today; they are reported
UNAVAILABLE with null values — never scraped or invented — and the
feature names exist so a real feed can populate them later.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerCandle
from app.core.logging import get_logger
from app.core.time_utils import IST, to_utc, utc_now
from app.indicators.engine import calculate_indicators
from app.models.advanced_tools import RegimeLabSnapshot
from app.models.analytics import VolatilitySnapshot
from app.models.market import Instrument, MarketCandle, MarketQuote, OptionChainSnapshot
from app.models.market_intel import FiiDiiSnapshot, MarketEventEntry
from app.option_chain.analyzer import calculate_max_pain_strike
from app.option_chain.gex_v2 import compute_gex_v2_profile
from app.predictor.calendar import prev_trading_day, session_open_ist
from app.regimes.lab import RegimeLabInputs, classify_regime_lab, collect_regime_lab_inputs

logger = get_logger(__name__)

UNDERLYING = "NIFTY"

# Features with no platform data source today (honest UNAVAILABLE).
GLOBAL_UNAVAILABLE_FEATURES: tuple[str, ...] = (
    "gift_nifty_change_pct",
    "us_market_close_change_pct",
    "brent_change_pct",
    "usdinr_change_pct",
)


@dataclass(slots=True)
class FeatureSnapshot:
    reference_close: float | None
    features: dict[str, Any]  # name -> value (engine input)
    entries: list[dict[str, Any]]  # contract shape [{name, value, status, as_of}]
    regime_probabilities: dict[str, float] | None
    completeness: float  # share of non-global features with status ok


def _f(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _round(value: float | None, digits: int = 4) -> float | None:
    return round(value, digits) if value is not None else None


class _Collector:
    def __init__(self, *, target_date: date, generated_at: datetime) -> None:
        self.target_date = target_date
        self.generated_at = to_utc(generated_at)
        self.target_open_utc = session_open_ist(target_date).astimezone(UTC)
        self.cutoff = min(self.generated_at, self.target_open_utc)
        self.prev_session = prev_trading_day(target_date)
        self.values: dict[str, Any] = {}
        self.entries: list[dict[str, Any]] = []

    def add(
        self,
        name: str,
        value: Any,
        *,
        status: str,
        as_of: datetime | date | None,
    ) -> None:
        if value is None:
            status = "unavailable"
        self.values[name] = value
        if isinstance(as_of, datetime):
            as_of_text: str | None = to_utc(as_of).isoformat()
        elif isinstance(as_of, date):
            as_of_text = as_of.isoformat()
        else:
            as_of_text = None
        self.entries.append({"name": name, "value": value, "status": status, "as_of": as_of_text})

    def freshness(self, as_of: datetime | None) -> str:
        """ok when the read is from the previous session or later."""
        if as_of is None:
            return "unavailable"
        return "ok" if to_utc(as_of).astimezone(IST).date() >= self.prev_session else "stale"


async def _spot_instrument(db: AsyncSession) -> Instrument | None:
    return await db.scalar(
        select(Instrument)
        .where(
            Instrument.underlying_name == UNDERLYING,
            Instrument.instrument_type.in_(["INDEX", "EQ"]),
            Instrument.is_active.is_(True),
        )
        .order_by(Instrument.exchange)
        .limit(1)
    )


async def _daily_candles(db: AsyncSession, instrument_id: Any, collector: _Collector) -> list[MarketCandle]:
    rows = (
        await db.scalars(
            select(MarketCandle)
            .where(
                MarketCandle.instrument_id == instrument_id,
                MarketCandle.timeframe == "1D",
                MarketCandle.candle_ts <= collector.cutoff,
            )
            .order_by(desc(MarketCandle.candle_ts))
            .limit(60)
        )
    ).all()
    # Strictly before the target session (a same-day daily bar stamped at
    # the open would otherwise leak the target day itself).
    rows = [r for r in rows if to_utc(r.candle_ts).astimezone(IST).date() < collector.target_date]
    return list(reversed(rows))


async def _regime_read(
    db: AsyncSession, collector: _Collector, *, kind: str
) -> tuple[RegimeLabInputs | None, dict[str, float] | None, datetime | None, str]:
    """Regime Lab inputs + probabilities, live when honest, else recorded.

    A live collect is only attempted when generating in real time
    (generated_at ~ now), before the target open, on the live Angel One
    broker — the mock broker synthesises data and must never feed a
    stored forecast. Otherwise the latest recorded snapshot at/before
    the cutoff is used, which keeps backdated/manual runs as-of pure.
    """
    now = utc_now()
    live_ok = abs((now - collector.generated_at).total_seconds()) <= 180 and now < collector.target_open_utc
    if live_ok:
        try:
            from app.brokers.factory import get_broker_adapter

            broker = get_broker_adapter()
            if getattr(broker, "adapter_name", "mock") == "angel_one":
                inputs = await collect_regime_lab_inputs(db, underlying=UNDERLYING, timeframe="5m")
                result = classify_regime_lab(inputs)
                probs = result.get("probabilities") or {}
                clean = {k: float(v) for k, v in probs.items() if v is not None} or None
                return inputs, clean, now, "ok"
        except Exception as exc:  # regime is an input, never a blocker
            logger.warning("predictor_regime_live_failed", error=str(exc))

    snap = await db.scalar(
        select(RegimeLabSnapshot)
        .where(
            RegimeLabSnapshot.underlying_name == UNDERLYING,
            RegimeLabSnapshot.snapshot_ts <= collector.cutoff,
            RegimeLabSnapshot.snapshot_ts < collector.target_open_utc,
        )
        .order_by(desc(RegimeLabSnapshot.snapshot_ts))
        .limit(1)
    )
    if snap is None:
        return None, None, None, "unavailable"
    raw_inputs = snap.inputs or {}
    inputs = RegimeLabInputs(
        base_regime=str(raw_inputs.get("base_regime") or "INSUFFICIENT_DATA"),
        bias=str(raw_inputs.get("bias") or "NEUTRAL"),
        trend_strength=_f(raw_inputs.get("trend_strength")),
        volatility_regime=raw_inputs.get("volatility_regime"),
        adx_14=_f(raw_inputs.get("adx_14")),
        plus_di=_f(raw_inputs.get("plus_di")),
        minus_di=_f(raw_inputs.get("minus_di")),
        choppiness=_f(raw_inputs.get("choppiness")),
        atr_14=_f(raw_inputs.get("atr_14")),
        atr_pctile=_f(raw_inputs.get("atr_pctile")),
        iv_percentile=_f(raw_inputs.get("iv_percentile")),
        vrp_pct=_f(raw_inputs.get("vrp_pct")),
        breadth_score=_f(raw_inputs.get("breadth_score")),
        breadth_provenance=raw_inputs.get("breadth_provenance"),
        vix_level=_f(raw_inputs.get("vix_level")),
        vix_change_pct=_f(raw_inputs.get("vix_change_pct")),
        vix_regime=raw_inputs.get("vix_regime"),
        gex_net_cr=_f(raw_inputs.get("gex_net_cr")),
        gex_dealer_regime=raw_inputs.get("gex_dealer_regime"),
        spot_vs_flip=raw_inputs.get("spot_vs_flip"),
        days_until_event=raw_inputs.get("days_until_event"),
        event_risk_active=bool(raw_inputs.get("event_risk_active")),
        event_titles=list(raw_inputs.get("event_titles") or []),
    )
    probs = {k: float(v) for k, v in (snap.probabilities or {}).items() if _f(v) is not None} or None
    return inputs, probs, to_utc(snap.snapshot_ts), collector.freshness(snap.snapshot_ts)


async def collect_features(
    db: AsyncSession,
    *,
    kind: str,
    target_date: date,
    generated_at: datetime,
) -> FeatureSnapshot:
    """Build the as-of feature snapshot for one forecast."""
    c = _Collector(target_date=target_date, generated_at=generated_at)
    spot_inst = await _spot_instrument(db)

    # --- price history / reference close ---------------------------------
    reference_close: float | None = None
    reference_as_of: datetime | None = None
    reference_status = "unavailable"
    candles: list[MarketCandle] = []
    if spot_inst is not None:
        candles = await _daily_candles(db, spot_inst.id, c)
    if candles:
        last = candles[-1]
        reference_close = _f(last.close_price)
        reference_as_of = to_utc(last.candle_ts)
        reference_status = c.freshness(reference_as_of)
    if reference_close is None:
        # Fall back to the recorder's last chain spot before the target
        # open, then the last stored quote — both strictly pre-target.
        chain_snap = await db.scalar(
            select(OptionChainSnapshot)
            .where(
                OptionChainSnapshot.underlying_name == UNDERLYING,
                OptionChainSnapshot.snapshot_ts <= c.cutoff,
                OptionChainSnapshot.snapshot_ts < c.target_open_utc,
            )
            .order_by(desc(OptionChainSnapshot.snapshot_ts))
            .limit(1)
        )
        if chain_snap is not None and _f(chain_snap.spot_price):
            reference_close = _f(chain_snap.spot_price)
            reference_as_of = to_utc(chain_snap.snapshot_ts)
            reference_status = c.freshness(reference_as_of)
        elif spot_inst is not None:
            quote = await db.scalar(
                select(MarketQuote)
                .where(
                    MarketQuote.instrument_id == spot_inst.id,
                    MarketQuote.quote_ts <= c.cutoff,
                    MarketQuote.quote_ts < c.target_open_utc,
                )
                .order_by(desc(MarketQuote.quote_ts))
                .limit(1)
            )
            if quote is not None and _f(quote.ltp):
                reference_close = _f(quote.ltp)
                reference_as_of = to_utc(quote.quote_ts)
                reference_status = c.freshness(reference_as_of)
    c.add("reference_close", _round(reference_close, 2), status=reference_status, as_of=reference_as_of)

    closes = [_f(r.close_price) for r in candles]
    closes = [x for x in closes if x]
    ret_1d = (closes[-1] / closes[-2] - 1.0) * 100.0 if len(closes) >= 2 else None
    ret_5d = (closes[-1] / closes[-6] - 1.0) * 100.0 if len(closes) >= 6 else None
    c.add("prev_day_return_pct", _round(ret_1d), status=reference_status, as_of=reference_as_of)
    c.add("return_5d_pct", _round(ret_5d), status=reference_status, as_of=reference_as_of)

    daily_atr_pct: float | None = None
    mean_range_pct: float | None = None
    if len(candles) >= 5 and reference_close:
        ranges = [
            (float(r.high_price) - float(r.low_price)) / float(r.close_price) * 100.0
            for r in candles[-14:]
            if _f(r.close_price)
        ]
        if ranges:
            mean_range_pct = sum(ranges) / len(ranges)
        try:
            bundle = calculate_indicators(
                [
                    BrokerCandle(
                        candle_ts_utc=to_utc(r.candle_ts),
                        open_price=Decimal(str(r.open_price)),
                        high_price=Decimal(str(r.high_price)),
                        low_price=Decimal(str(r.low_price)),
                        close_price=Decimal(str(r.close_price)),
                        volume=int(r.volume or 0),
                    )
                    for r in candles
                ],
                timeframe="1D",
            )
            atr = _f(bundle.atr_14)
            if atr:
                daily_atr_pct = atr / reference_close * 100.0
        except Exception as exc:
            logger.debug("predictor_daily_atr_failed", error=str(exc))
    c.add("daily_atr_pct", _round(daily_atr_pct), status=reference_status, as_of=reference_as_of)
    c.add("mean_range_pct_14d", _round(mean_range_pct), status=reference_status, as_of=reference_as_of)

    # --- Regime Lab ---------------------------------------------------------
    regime_inputs, regime_probs, regime_as_of, regime_status = await _regime_read(db, c, kind=kind)
    ri = regime_inputs
    c.add(
        "regime",
        (max(regime_probs, key=lambda k: regime_probs[k]) if regime_probs else None),
        status=regime_status,
        as_of=regime_as_of,
    )
    c.add("atr_percentile", _round(ri.atr_pctile if ri else None), status=regime_status, as_of=regime_as_of)
    c.add("iv_percentile", _round(ri.iv_percentile if ri else None), status=regime_status, as_of=regime_as_of)
    c.add("vrp_pct", _round(ri.vrp_pct if ri else None), status=regime_status, as_of=regime_as_of)
    breadth = ri.breadth_score if ri else None
    if ri is not None and (not ri.breadth_provenance or str(ri.breadth_provenance).upper() == "UNAVAILABLE"):
        breadth = None  # provenance-less breadth is not evidence (Regime Lab rule)
    c.add("breadth_score", _round(breadth, 2), status=regime_status, as_of=regime_as_of)
    c.add("india_vix", _round(ri.vix_level if ri else None, 2), status=regime_status, as_of=regime_as_of)
    c.add(
        "india_vix_change_pct", _round(ri.vix_change_pct if ri else None, 2), status=regime_status, as_of=regime_as_of
    )

    # --- volatility snapshot (ATM IV) ---------------------------------------
    atm_iv: float | None = None
    vol_as_of: datetime | None = None
    vol_status = "unavailable"
    if spot_inst is not None:
        vol = await db.scalar(
            select(VolatilitySnapshot)
            .where(
                VolatilitySnapshot.instrument_id == spot_inst.id,
                VolatilitySnapshot.snapshot_ts <= c.cutoff,
                VolatilitySnapshot.snapshot_ts < c.target_open_utc,
            )
            .order_by(desc(VolatilitySnapshot.snapshot_ts))
            .limit(1)
        )
        if vol is not None:
            atm_iv = _f(vol.atm_iv)
            vol_as_of = to_utc(vol.snapshot_ts)
            vol_status = c.freshness(vol_as_of)
            if c.values.get("iv_percentile") is None and _f(vol.iv_percentile) is not None:
                # Backfill IVP from the vol store when Regime Lab had none.
                for entry in c.entries:
                    if entry["name"] == "iv_percentile":
                        entry["value"] = _round(_f(vol.iv_percentile))
                        entry["status"] = vol_status
                        entry["as_of"] = vol_as_of.isoformat()
                c.values["iv_percentile"] = _round(_f(vol.iv_percentile))
    c.add("atm_iv_pct", _round(atm_iv, 2), status=vol_status, as_of=vol_as_of)

    # --- GEX / positioning from the recorded chain --------------------------
    chain = await db.scalar(
        select(OptionChainSnapshot)
        .where(
            OptionChainSnapshot.underlying_name == UNDERLYING,
            OptionChainSnapshot.snapshot_ts <= c.cutoff,
            OptionChainSnapshot.snapshot_ts < c.target_open_utc,
        )
        .order_by(desc(OptionChainSnapshot.snapshot_ts))
        .limit(1)
    )
    gex_net = ri.gex_net_cr if ri else None
    dealer = ri.gex_dealer_regime if ri else None
    spot_vs_flip = ri.spot_vs_flip if ri else None
    gamma_flip: float | None = None
    call_wall: float | None = None
    put_wall: float | None = None
    max_pain: float | None = None
    pcr_oi: float | None = None
    chain_as_of: datetime | None = None
    chain_status = regime_status
    if chain is not None:
        chain_as_of = to_utc(chain.snapshot_ts)
        chain_status = c.freshness(chain_as_of)
        payload = chain.chain_payload if isinstance(chain.chain_payload, dict) else {}
        strikes = payload.get("strikes") or []
        profile = compute_gex_v2_profile(
            {
                "spot_price": str(chain.spot_price),
                "expiry_date": chain.expiry_date.isoformat(),
                "atm_strike": str(chain.atm_strike),
                "max_pain_strike": payload.get("max_pain_strike"),
                "synthetic_forward_price": payload.get("synthetic_forward_price"),
                "strikes": strikes,
            }
        )
        if profile.get("dealer_regime") not in (None, "NO_POSITIONING"):
            gex_net = _f(profile.get("total_net_gex_cr"))
            dealer = profile.get("dealer_regime")
            gamma_flip = _f(profile.get("gamma_flip_level"))
            if gamma_flip is not None and reference_close is not None:
                spot_vs_flip = "ABOVE" if reference_close >= gamma_flip else "BELOW"
            walls = profile.get("zero_dte_strike_inputs") or {}
            call_wall = _f(walls.get("recommended_short_call_strike"))
            put_wall = _f(walls.get("recommended_short_put_strike"))
        if gamma_flip is None:
            gamma_flip = _f(payload.get("gamma_flip_strike"))
        if call_wall is None and payload.get("oi_resistance_walls"):
            call_wall = _f((payload["oi_resistance_walls"] or [None])[0])
        if put_wall is None and payload.get("oi_support_walls"):
            put_wall = _f((payload["oi_support_walls"] or [None])[0])
        max_pain = _f(payload.get("max_pain_strike"))
        if max_pain is None and strikes:
            pain = calculate_max_pain_strike(strikes)
            max_pain = _f(pain)
        pcr_oi = _f(chain.pcr_oi) or _f(payload.get("pcr_oi"))
        if atm_iv is None and _f(payload.get("atm_iv")) is not None:
            for entry in c.entries:
                if entry["name"] == "atm_iv_pct":
                    entry["value"] = _round(_f(payload.get("atm_iv")), 2)
                    entry["status"] = chain_status
                    entry["as_of"] = chain_as_of.isoformat()
            c.values["atm_iv_pct"] = _round(_f(payload.get("atm_iv")), 2)
    gex_as_of = chain_as_of or regime_as_of
    c.add("gex_net_cr", _round(gex_net, 2), status=chain_status, as_of=gex_as_of)
    c.add("gex_dealer_regime", dealer, status=chain_status, as_of=gex_as_of)
    c.add("gamma_flip", _round(gamma_flip, 2), status=chain_status, as_of=gex_as_of)
    c.add("spot_vs_flip", spot_vs_flip, status=chain_status, as_of=gex_as_of)
    c.add("call_wall", _round(call_wall, 2), status=chain_status, as_of=gex_as_of)
    c.add("put_wall", _round(put_wall, 2), status=chain_status, as_of=gex_as_of)
    c.add("max_pain", _round(max_pain, 2), status=chain_status, as_of=gex_as_of)
    c.add("pcr_oi", _round(pcr_oi, 4), status=chain_status, as_of=gex_as_of)

    # --- FII/DII flows + participant OI -------------------------------------
    fii = await db.scalar(
        select(FiiDiiSnapshot)
        .where(
            FiiDiiSnapshot.trade_date < target_date,
            FiiDiiSnapshot.created_at <= c.generated_at,
            FiiDiiSnapshot.updated_at <= c.generated_at,
        )
        .order_by(desc(FiiDiiSnapshot.trade_date))
        .limit(1)
    )
    fii_status = "unavailable"
    fii_as_of: date | None = None
    if fii is not None:
        fii_as_of = fii.trade_date
        # FII/DII for a session publishes that evening; a read a few
        # sessions old is normal, older than 5 calendar days is stale.
        fii_status = "ok" if (target_date - fii.trade_date).days <= 5 else "stale"
    c.add(
        "fii_net_cash_cr",
        _round(float(fii.fii_net_cash_inr) / 1e7, 2) if fii else None,
        status=fii_status,
        as_of=fii_as_of,
    )
    c.add(
        "dii_net_cash_cr",
        _round(float(fii.dii_net_cash_inr) / 1e7, 2) if fii else None,
        status=fii_status,
        as_of=fii_as_of,
    )
    c.add(
        "fii_index_fut_net_contracts",
        float(fii.fii_idx_fut_net_contracts) if fii and fii.fii_idx_fut_net_contracts is not None else None,
        status=fii_status,
        as_of=fii_as_of,
    )
    c.add(
        "fii_index_opt_net_bullish_contracts",
        float(fii.fii_idx_opt_net_bullish_contracts)
        if fii and fii.fii_idx_opt_net_bullish_contracts is not None
        else None,
        status=fii_status,
        as_of=fii_as_of,
    )

    # --- event calendar -------------------------------------------------------
    # Events are known in advance; only entries that existed at generation
    # time count (created_at <= generated_at), dated on/after the target.
    events = (
        await db.scalars(
            select(MarketEventEntry)
            .where(
                MarketEventEntry.is_active.is_(True),
                MarketEventEntry.event_date >= target_date,
                MarketEventEntry.event_date <= target_date + timedelta(days=14),
                MarketEventEntry.created_at <= c.generated_at,
                MarketEventEntry.updated_at <= c.generated_at,
            )
            .order_by(MarketEventEntry.event_date.asc())
        )
    ).all()
    event_title: str | None = None
    days_until_event: float | None = None
    for ev in events:
        affected = [str(s).strip().upper() for s in (ev.affected_symbols or []) if str(s).strip()]
        if affected and "ALL" not in affected and UNDERLYING not in affected:
            continue
        days_until_event = float((ev.event_date - target_date).days)
        if ev.event_date == target_date:
            event_title = ev.title
        break
    c.add("event_on_target_day", event_title, status="ok" if event_title else "unavailable", as_of=None)
    c.add(
        "days_until_event", days_until_event, status="ok" if days_until_event is not None else "unavailable", as_of=None
    )

    # --- global overnight: no platform source exists -------------------------
    for name in GLOBAL_UNAVAILABLE_FEATURES:
        c.add(name, None, status="unavailable", as_of=None)

    non_global = [e for e in c.entries if e["name"] not in GLOBAL_UNAVAILABLE_FEATURES]
    ok_count = sum(1 for e in non_global if e["status"] == "ok")
    completeness = ok_count / len(non_global) if non_global else 0.0

    return FeatureSnapshot(
        reference_close=reference_close,
        features=dict(c.values),
        entries=c.entries,
        regime_probabilities=regime_probs,
        completeness=round(completeness, 4),
    )


@dataclass(slots=True)
class OutcomeOhlc:
    open: float
    high: float
    low: float
    close: float
    source: str = field(default="daily_candle")


async def load_session_outcome(db: AsyncSession, *, target_date: date) -> OutcomeOhlc | None:
    """Realised OHLC for a closed session, or None when not recorded yet.

    Prefers the stored 1D candle; otherwise aggregates intraday candles
    for that IST date, requiring bars through 15:30 IST so a partial
    session is never mistaken for a close. Never guesses.
    """
    spot_inst = await _spot_instrument(db)
    if spot_inst is None:
        return None
    day_start = datetime.combine(target_date, datetime.min.time(), tzinfo=IST).astimezone(UTC)
    day_end = day_start + timedelta(days=1)
    daily = (
        await db.scalars(
            select(MarketCandle)
            .where(
                MarketCandle.instrument_id == spot_inst.id,
                MarketCandle.timeframe == "1D",
                MarketCandle.candle_ts >= day_start,
                MarketCandle.candle_ts < day_end,
            )
            .order_by(MarketCandle.candle_ts.asc())
        )
    ).all()
    if daily:
        row = daily[-1]
        return OutcomeOhlc(
            open=float(row.open_price),
            high=float(row.high_price),
            low=float(row.low_price),
            close=float(row.close_price),
        )
    intraday = (
        await db.scalars(
            select(MarketCandle)
            .where(
                MarketCandle.instrument_id == spot_inst.id,
                MarketCandle.timeframe.in_(["1m", "5m", "15m"]),
                MarketCandle.candle_ts >= day_start,
                MarketCandle.candle_ts < day_end,
            )
            .order_by(MarketCandle.candle_ts.asc())
        )
    ).all()
    if not intraday:
        return None
    # Use the finest timeframe present to avoid double-counting bars.
    for tf in ("1m", "5m", "15m"):
        bars = [b for b in intraday if b.timeframe == tf]
        if bars:
            intraday = bars
            break
    last_ist = to_utc(intraday[-1].candle_ts).astimezone(IST)
    if last_ist.time() < datetime.min.time().replace(hour=15, minute=30):
        return None
    return OutcomeOhlc(
        open=float(intraday[0].open_price),
        high=max(float(b.high_price) for b in intraday),
        low=min(float(b.low_price) for b in intraday),
        close=float(intraday[-1].close_price),
        source=f"intraday_{intraday[0].timeframe}_aggregate",
    )
