from __future__ import annotations

import asyncio
import time
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.base import BrokerAdapter, BrokerCandle, BrokerQuote
from app.core.config import DataProvenance, get_settings
from app.core.exceptions import NotFoundError
from app.core.time_utils import IST, to_utc, utc_now
from app.market_data.quality.validator import validate_quote_quality
from app.models.market import Instrument, InstrumentExpiry, MarketCandle, MarketQuote

INDEX_SYMBOLS = ("NIFTY", "BANKNIFTY", "FINNIFTY")
SUPPORTED_TIMEFRAMES = {"1m", "3m", "5m", "15m", "30m", "60m", "1D"}
_CANDLE_WRITE_LOCK = asyncio.Lock()
_LIVE_CANDLE_CACHE: dict[tuple[str, str, str], tuple[float, list[BrokerCandle]]] = {}
_LIVE_CANDLE_CACHE_TTL_S = 15.0


class MarketDataService:
    """Coordinates instrument master sync, quotes, candles, and option chain assembly."""

    def __init__(self, broker: BrokerAdapter) -> None:
        self.broker = broker

    async def ensure_instruments_synced(self, db: AsyncSession) -> int:
        if getattr(self.broker, "adapter_name", "mock") == "angel_one":
            sample = await db.scalar(
                select(Instrument.raw_spec)
                .where(Instrument.instrument_type == "INDEX", Instrument.is_active.is_(True))
                .limit(1)
            )
            has_live_master = isinstance(sample, dict) and sample.get("source") == "angel_one"
            if has_live_master:
                count = await db.scalar(
                    select(func.count()).select_from(Instrument).where(Instrument.is_active.is_(True))
                )
                return int(count or 0)
            await db.execute(update(Instrument).values(is_active=False))
            await db.execute(update(InstrumentExpiry).values(is_active=False))
            await db.commit()
            return await self.sync_instruments(db)

        count = await db.scalar(select(func.count()).select_from(Instrument).where(Instrument.is_active.is_(True)))
        if count and count > 0:
            return int(count)
        return await self.sync_instruments(db)

    async def sync_instruments(self, db: AsyncSession) -> int:
        specs = await self.broker.get_instruments()
        existing_rows = (await db.scalars(select(Instrument))).all()
        by_key = {(r.exchange, r.token): r for r in existing_rows}

        expiries_seen: set[tuple[str, str, date]] = set()
        for spec in specs:
            row = by_key.get((spec.exchange, spec.token))
            if row is None:
                row = Instrument(
                    exchange=spec.exchange,
                    token=spec.token,
                    trading_symbol=spec.trading_symbol,
                    underlying_name=spec.underlying_name,
                    instrument_type=spec.instrument_type,
                    option_type=spec.option_type,
                    expiry_date=spec.expiry_date,
                    strike_price=spec.strike_price,
                    lot_size=spec.lot_size,
                    tick_size=spec.tick_size,
                    freeze_quantity=spec.freeze_quantity,
                    is_eligible_fno=spec.is_eligible_fno,
                    is_active=True,
                    raw_spec=spec.raw_spec,
                )
                db.add(row)
            else:
                row.trading_symbol = spec.trading_symbol
                row.underlying_name = spec.underlying_name
                row.instrument_type = spec.instrument_type
                row.lot_size = spec.lot_size
                row.tick_size = spec.tick_size
                row.freeze_quantity = spec.freeze_quantity
                row.expiry_date = spec.expiry_date
                row.strike_price = spec.strike_price
                row.is_eligible_fno = spec.is_eligible_fno
                row.raw_spec = spec.raw_spec
                row.is_active = True

            if spec.expiry_date is not None:
                expiries_seen.add((spec.underlying_name, spec.instrument_type, spec.expiry_date))

        existing_exp = (await db.scalars(select(InstrumentExpiry))).all()
        exp_by_key = {(e.underlying_name, e.instrument_type, e.expiry_date): e for e in existing_exp}
        for underlying, inst_type, exp_dt in expiries_seen:
            existing_row = exp_by_key.get((underlying, inst_type, exp_dt))
            if existing_row is None:
                db.add(
                    InstrumentExpiry(
                        underlying_name=underlying,
                        instrument_type=inst_type,
                        expiry_date=exp_dt,
                        is_weekly=True,
                        is_monthly=False,
                        is_active=True,
                    )
                )
            else:
                existing_row.is_active = True

        await db.commit()
        return len(specs)

    async def get_instrument(self, db: AsyncSession, symbol_or_underlying: str) -> Instrument:
        await self.ensure_instruments_synced(db)
        key = symbol_or_underlying.strip().upper()
        inst = await db.scalar(
            select(Instrument).where(Instrument.trading_symbol == key, Instrument.is_active.is_(True))
        )
        if inst is None:
            inst = await db.scalar(
                select(Instrument)
                .where(
                    Instrument.underlying_name == key,
                    Instrument.instrument_type.in_(["INDEX", "EQ"]),
                    Instrument.is_active.is_(True),
                )
                .order_by(Instrument.exchange)
            )
        if inst is None:
            raise NotFoundError("Instrument", symbol_or_underlying)
        return inst

    async def _fetch_quotes_map(self, instruments: list[Instrument]) -> dict[tuple[str, str], BrokerQuote]:
        batch_fn = getattr(self.broker, "get_quotes_batch", None)
        if batch_fn is not None and instruments:
            items = [(inst.exchange, inst.token, inst.trading_symbol) for inst in instruments]
            return cast(dict[tuple[str, str], BrokerQuote], await batch_fn(items))
        out: dict[tuple[str, str], BrokerQuote] = {}
        for inst in instruments:
            out[(inst.exchange, inst.token)] = await self.broker.get_quote(
                inst.exchange, inst.token, inst.trading_symbol
            )
        return out

    async def get_indices_quotes(self, db: AsyncSession) -> list[dict[str, Any]]:
        await self.ensure_instruments_synced(db)
        settings = get_settings()
        rows = (
            await db.scalars(
                select(Instrument).where(
                    Instrument.underlying_name.in_(INDEX_SYMBOLS),
                    Instrument.instrument_type == "INDEX",
                    Instrument.is_active.is_(True),
                )
            )
        ).all()

        quotes_map = await self._fetch_quotes_map(list(rows))
        results: list[dict[str, Any]] = []
        for inst in rows:
            quote = quotes_map.get((inst.exchange, inst.token))
            if quote is None:
                quote = await self.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
            quality = validate_quote_quality(quote, max_stale_ms=settings.market_data_stale_ms)
            change = (
                (quote.ltp - quote.prev_close)
                if quote.prev_close and quote.prev_close > Decimal("0")
                else Decimal("0.00")
            )
            change_pct = (
                ((change / quote.prev_close) * Decimal("100")).quantize(Decimal("0.01"))
                if quote.prev_close and quote.prev_close > Decimal("0")
                else Decimal("0.00")
            )
            results.append(
                {
                    "exchange": inst.exchange,
                    "token": inst.token,
                    "trading_symbol": inst.trading_symbol,
                    "underlying_name": inst.underlying_name,
                    "ltp": quote.ltp,
                    "prev_close": quote.prev_close,
                    "change": change,
                    "change_pct": change_pct,
                    "quote_ts_utc": quote.quote_ts_utc,
                    "provenance": quality.provenance.value,
                    "is_fresh": quality.is_fresh,
                }
            )
        return results

    async def get_watchlist(self, db: AsyncSession) -> list[dict[str, Any]]:
        await self.ensure_instruments_synced(db)
        settings = get_settings()
        spot_rows = (
            await db.scalars(
                select(Instrument)
                .where(
                    Instrument.instrument_type.in_(["INDEX", "EQ"]),
                    Instrument.is_eligible_fno.is_(True),
                    Instrument.is_active.is_(True),
                )
                .order_by(Instrument.instrument_type.desc(), Instrument.underlying_name)
                .limit(20)
            )
        ).all()

        quotes_map = await self._fetch_quotes_map(list(spot_rows))
        items: list[dict[str, Any]] = []
        for inst in spot_rows:
            quote = quotes_map.get((inst.exchange, inst.token))
            if quote is None:
                quote = await self.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
            quality = validate_quote_quality(quote, max_stale_ms=settings.market_data_stale_ms)
            fno_lot = await db.scalar(
                select(Instrument.lot_size).where(
                    Instrument.underlying_name == inst.underlying_name,
                    Instrument.instrument_type.in_(["OPTIDX", "OPTSTK"]),
                )
            )
            items.append(
                {
                    "exchange": inst.exchange,
                    "token": inst.token,
                    "trading_symbol": inst.trading_symbol,
                    "underlying_name": inst.underlying_name,
                    "instrument_type": inst.instrument_type,
                    "lot_size": fno_lot or inst.lot_size,
                    "tick_size": inst.tick_size,
                    "freeze_quantity": inst.freeze_quantity,
                    "ltp": quote.ltp,
                    "bid_price": quote.bid_price,
                    "ask_price": quote.ask_price,
                    "spread_pct": quality.spread_pct,
                    "volume": quote.volume,
                    "quote_ts_utc": quote.quote_ts_utc,
                    "provenance": quality.provenance.value,
                    "is_fresh": quality.is_fresh,
                }
            )
        return items

    async def get_candles(
        self,
        db: AsyncSession,
        symbol: str,
        timeframe: str = "5m",
        limit: int = 120,
    ) -> tuple[Instrument, list[BrokerCandle]]:
        if timeframe not in SUPPORTED_TIMEFRAMES:
            timeframe = "5m"
        inst = await self.get_instrument(db, symbol)
        to_dt = utc_now()
        step_min = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "60m": 60, "1D": 1440}[timeframe]
        is_live_broker = getattr(self.broker, "adapter_name", "mock") == "angel_one"
        cache_key = (inst.exchange, inst.token, timeframe)

        # Deduplicate concurrent UI /candles + /indicators + /market-regime live historical fetches
        if is_live_broker:
            cached = _LIVE_CANDLE_CACHE.get(cache_key)
            if cached and (time.monotonic() - cached[0]) < _LIVE_CANDLE_CACHE_TTL_S:
                return inst, cached[1][-limit:]

        async with _CANDLE_WRITE_LOCK:
            if is_live_broker:
                cached = _LIVE_CANDLE_CACHE.get(cache_key)
                if cached and (time.monotonic() - cached[0]) < _LIVE_CANDLE_CACHE_TTL_S:
                    return inst, cached[1][-limit:]
                min_lookback = timedelta(days=180 if timeframe == "1D" else 5)
                from_dt = min(to_dt - timedelta(minutes=step_min * limit), to_dt - min_lookback)
            else:
                from_dt = to_dt - timedelta(minutes=step_min * limit)

            candles = await self.broker.get_historical_candles(inst.exchange, inst.token, timeframe, from_dt, to_dt)
            if is_live_broker and candles:
                _LIVE_CANDLE_CACHE[cache_key] = (time.monotonic(), list(candles))

            if candles:
                min_ts = min(to_utc(c.candle_ts_utc) for c in candles) - timedelta(seconds=1)
                existing_ts = {
                    to_utc(row_ts)
                    for row_ts in (
                        await db.scalars(
                            select(MarketCandle.candle_ts).where(
                                MarketCandle.instrument_id == inst.id,
                                MarketCandle.timeframe == timeframe,
                                MarketCandle.candle_ts >= min_ts,
                            )
                        )
                    ).all()
                }
                added = False
                for c in candles:
                    ts = to_utc(c.candle_ts_utc)
                    if ts not in existing_ts:
                        db.add(
                            MarketCandle(
                                candle_ts=ts,
                                instrument_id=inst.id,
                                timeframe=timeframe,
                                open_price=c.open_price,
                                high_price=c.high_price,
                                low_price=c.low_price,
                                close_price=c.close_price,
                                volume=c.volume,
                                open_interest=c.open_interest,
                                provenance=c.provenance.value,
                            )
                        )
                        existing_ts.add(ts)
                        added = True
                if added:
                    try:
                        await db.commit()
                    except IntegrityError:
                        await db.rollback()
        return inst, candles[-limit:]

    async def get_quote_for_symbol(self, db: AsyncSession, symbol: str) -> dict[str, Any]:
        settings = get_settings()
        inst = await self.get_instrument(db, symbol)
        quote: BrokerQuote = await self.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
        quality = validate_quote_quality(quote, max_stale_ms=settings.market_data_stale_ms)
        db.add(
            MarketQuote(
                quote_ts=to_utc(quote.quote_ts_utc),
                instrument_id=inst.id,
                ltp=quote.ltp,
                open_price=quote.open_price,
                high_price=quote.high_price,
                low_price=quote.low_price,
                prev_close=quote.prev_close,
                bid_price=quote.bid_price,
                ask_price=quote.ask_price,
                bid_qty=quote.bid_qty,
                ask_qty=quote.ask_qty,
                volume=quote.volume,
                open_interest=quote.open_interest,
                depth_payload={
                    "bids": [b.model_dump(mode="json") for b in quote.bids],
                    "asks": [a.model_dump(mode="json") for a in quote.asks],
                },
                provenance=quality.provenance.value,
            )
        )
        await db.commit()
        return {
            "instrument_id": str(inst.id),
            "exchange": inst.exchange,
            "token": inst.token,
            "trading_symbol": inst.trading_symbol,
            "underlying_name": inst.underlying_name,
            "lot_size": inst.lot_size,
            "tick_size": inst.tick_size,
            "ltp": quote.ltp,
            "bid_price": quote.bid_price,
            "ask_price": quote.ask_price,
            "bid_qty": quote.bid_qty,
            "ask_qty": quote.ask_qty,
            "spread_points": quality.spread_points,
            "spread_pct": quality.spread_pct,
            "volume": quote.volume,
            "open_interest": quote.open_interest,
            "quote_ts_utc": quote.quote_ts_utc,
            "quote_ts_ist": to_utc(quote.quote_ts_utc).astimezone(IST).isoformat(),
            "provenance": quality.provenance.value,
            "is_valid": quality.is_valid,
            "warnings": quality.warnings,
        }

    async def get_option_chain_raw(
        self,
        db: AsyncSession,
        underlying: str,
        expiry_date: date | None = None,
    ) -> dict[str, Any]:
        await self.ensure_instruments_synced(db)
        u_name = underlying.strip().upper()
        spot_inst = await self.get_instrument(db, u_name)
        spot_quote = await self.broker.get_quote(spot_inst.exchange, spot_inst.token, spot_inst.trading_symbol)

        today_ist = utc_now().astimezone(IST).date()
        exp_rows = (
            await db.scalars(
                select(InstrumentExpiry.expiry_date)
                .where(
                    InstrumentExpiry.underlying_name == u_name,
                    InstrumentExpiry.is_active.is_(True),
                    InstrumentExpiry.expiry_date >= today_ist,
                )
                .order_by(InstrumentExpiry.expiry_date)
            )
        ).all()
        if not exp_rows:
            exp_rows = (
                await db.scalars(
                    select(InstrumentExpiry.expiry_date)
                    .where(InstrumentExpiry.underlying_name == u_name, InstrumentExpiry.is_active.is_(True))
                    .order_by(InstrumentExpiry.expiry_date)
                )
            ).all()
        if not exp_rows:
            raise NotFoundError("Option expiries", u_name)
        target_expiry = expiry_date or exp_rows[0]

        all_contracts = (
            await db.scalars(
                select(Instrument)
                .where(
                    Instrument.underlying_name == u_name,
                    Instrument.expiry_date == target_expiry,
                    Instrument.instrument_type.in_(["OPTIDX", "OPTSTK"]),
                    Instrument.is_active.is_(True),
                )
                .order_by(Instrument.strike_price, Instrument.option_type)
            )
        ).all()

        # Trim wide chains to the nearest 25 strikes around ATM (max 50 contracts) for single-batch quote speed
        valid_strikes = sorted({c.strike_price for c in all_contracts if c.strike_price is not None})
        if len(valid_strikes) > 25:
            atm_idx = min(range(len(valid_strikes)), key=lambda idx: abs(valid_strikes[idx] - spot_quote.ltp))
            lo = max(0, atm_idx - 12)
            hi = min(len(valid_strikes), lo + 25)
            lo = max(0, hi - 25)
            kept_strikes = set(valid_strikes[lo:hi])
            contracts = [c for c in all_contracts if c.strike_price in kept_strikes]
        else:
            contracts = list(all_contracts)

        quotes_map = await self._fetch_quotes_map(contracts)
        strikes_map: dict[Decimal, dict[str, Any]] = {}
        total_call_oi = 0
        total_put_oi = 0
        total_call_vol = 0
        total_put_vol = 0
        settings = get_settings()

        has_batch = getattr(self.broker, "get_quotes_batch", None) is not None
        for c in contracts:
            if c.strike_price is None or c.option_type not in {"CE", "PE"}:
                continue
            q = quotes_map.get((c.exchange, c.token))
            if q is None:
                if has_batch:
                    continue
                q = await self.broker.get_quote(c.exchange, c.token, c.trading_symbol)
            qual = validate_quote_quality(q, max_stale_ms=settings.market_data_stale_ms)
            bucket = strikes_map.setdefault(
                c.strike_price,
                {"strike_price": c.strike_price, "CE": None, "PE": None},
            )
            oi = q.open_interest or 0
            vol = q.volume or 0
            if c.option_type == "CE":
                total_call_oi += oi
                total_call_vol += vol
            else:
                total_put_oi += oi
                total_put_vol += vol

            bucket[c.option_type] = {
                "instrument_id": str(c.id),
                "token": c.token,
                "trading_symbol": c.trading_symbol,
                "lot_size": c.lot_size,
                "ltp": q.ltp,
                "bid_price": q.bid_price,
                "ask_price": q.ask_price,
                "spread_pct": qual.spread_pct,
                "volume": vol,
                "open_interest": oi,
                "quote_ts_utc": q.quote_ts_utc,
                "provenance": qual.provenance.value,
                "warnings": qual.warnings,
            }

        sorted_strikes = [strikes_map[k] for k in sorted(strikes_map.keys())]
        atm_strike = min(strikes_map.keys(), key=lambda s: abs(s - spot_quote.ltp)) if strikes_map else spot_quote.ltp
        pcr_oi = (
            (Decimal(total_put_oi) / Decimal(total_call_oi)).quantize(Decimal("0.0001")) if total_call_oi > 0 else None
        )
        pcr_vol = (
            (Decimal(total_put_vol) / Decimal(total_call_vol)).quantize(Decimal("0.0001"))
            if total_call_vol > 0
            else None
        )

        return {
            "underlying_name": u_name,
            "expiry_date": target_expiry,
            "available_expiries": list(exp_rows),
            "spot_price": spot_quote.ltp,
            "atm_strike": atm_strike,
            "pcr_oi": pcr_oi,
            "pcr_volume": pcr_vol,
            "snapshot_ts_utc": utc_now(),
            "provenance": spot_quote.provenance.value if spot_quote.provenance != DataProvenance.STALE else "STALE",
            "strikes": sorted_strikes,
        }
