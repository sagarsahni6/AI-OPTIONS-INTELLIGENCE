from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.service import record_audit_log
from app.brokers.base import BrokerAdapter, BrokerCandle, BrokerQuote, DepthLevel
from app.core.cache import shared_cache
from app.core.config import DataProvenance, get_settings
from app.core.exceptions import BrokerError, NotFoundError
from app.core.locks import run_best_effort_sqlite_write
from app.core.logging import get_logger
from app.core.time_utils import IST, to_utc, utc_now
from app.indicators.engine import compute_order_flow_imbalance
from app.market_data.quality.validator import validate_quote_quality
from app.models.market import Instrument, InstrumentExpiry, MarketCandle, MarketQuote
from app.models.system import AuditLog
from app.models.user import User
from app.notifications.service import NotificationService, NotificationType

logger = get_logger(__name__)

INDEX_SYMBOLS = ("NIFTY", "BANKNIFTY", "FINNIFTY")
SUPPORTED_TIMEFRAMES = {"1m", "3m", "5m", "15m", "30m", "60m", "1D"}
_CANDLE_WRITE_LOCK = asyncio.Lock()
_CANDLE_FETCH_LOCKS: dict[tuple[int, str, str, str], asyncio.Lock] = {}
_QUOTE_FETCH_LOCKS: dict[int, asyncio.Lock] = {}
_LIVE_CANDLE_CACHE_TTL_S = 15


def _get_quote_fetch_lock() -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    lock = _QUOTE_FETCH_LOCKS.get(loop_id)
    if lock is None:
        lock = asyncio.Lock()
        _QUOTE_FETCH_LOCKS[loop_id] = lock
    return lock


def _get_candle_fetch_lock(exchange: str, token: str, timeframe: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), exchange, token, timeframe)
    lock = _CANDLE_FETCH_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _CANDLE_FETCH_LOCKS[key] = lock
    return lock


def _known_quote_ts(quote: BrokerQuote) -> datetime | None:
    """Exchange timestamp, or None for the epoch sentinel (unknown ts, H1)."""
    ts = to_utc(quote.quote_ts_utc)
    return ts if ts.year >= 2000 else None


def _expected_latest_daily_session_date(now_ist: datetime) -> date:
    """Latest completed NSE daily session date expected in historical 1D bars."""
    wd = now_ist.weekday()
    if wd >= 5:  # Saturday / Sunday -> Friday
        return now_ist.date() - timedelta(days=wd - 4)
    if now_ist.time() < dt_time(15, 45):
        return now_ist.date() - timedelta(days=3 if wd == 0 else 1)
    return now_ist.date()


_instrument_sync_lock = asyncio.Lock()


class MarketDataService:
    """Coordinates instrument master sync, quotes, candles, and option chain assembly."""

    def __init__(self, broker: BrokerAdapter) -> None:
        self.broker = broker
        self.last_sync_summary: dict[str, Any] = {
            "synced_count": 0,
            "deactivated_count": 0,
            "lot_size_changes": [],
        }
        self._last_sync_ist_date: date | None = None
        self.allow_broker_candle_fetch: bool = True
        self.broker_candle_fetch_count: int = 0

    async def ensure_instruments_synced(self, db: AsyncSession) -> int:
        # Serialize first-run syncs: concurrent requests on a fresh database
        # otherwise race to insert the same instruments (unique exchange+token)
        # and the losers 500. The lock is process-wide; the IntegrityError
        # guard in sync_instruments covers cross-process races.
        async with _instrument_sync_lock:
            return await self._ensure_instruments_synced_locked(db)

    async def _lookup_last_sync_ist_date(self, db: AsyncSession) -> date | None:
        """IST date of the last scrip-master sync (audit marker, cached in-process).

        Falls back to the newest InstrumentExpiry touch for databases synced
        before the audit marker existed.
        """
        if self._last_sync_ist_date is not None:
            return self._last_sync_ist_date
        last_ts = await db.scalar(
            select(func.max(AuditLog.occurred_at)).where(AuditLog.action == "SCRIP_MASTER_SYNCED")
        )
        if last_ts is None:
            last_ts = await db.scalar(select(func.max(InstrumentExpiry.updated_at)))
        if last_ts is not None:
            self._last_sync_ist_date = to_utc(last_ts).astimezone(IST).date()
        return self._last_sync_ist_date

    async def _ensure_instruments_synced_locked(self, db: AsyncSession) -> int:
        # Staleness guard (audit C1): the scrip master must re-sync on the
        # first call of each IST day. Without it weekly expiries stop
        # rolling and lot-size revisions never land over a long shadow.
        today_ist = utc_now().astimezone(IST).date()
        synced_today = (await self._lookup_last_sync_ist_date(db)) == today_ist

        if getattr(self.broker, "adapter_name", "mock") == "angel_one":
            sample = await db.scalar(
                select(Instrument.raw_spec)
                .where(Instrument.instrument_type == "INDEX", Instrument.is_active.is_(True))
                .limit(1)
            )
            has_live_master = isinstance(sample, dict) and sample.get("source") == "angel_one"
            if has_live_master:
                if synced_today:
                    count = await db.scalar(
                        select(func.count()).select_from(Instrument).where(Instrument.is_active.is_(True))
                    )
                    return int(count or 0)
                logger.info("scrip_master_daily_resync", today_ist=today_ist.isoformat())
                return await self.sync_instruments(db)
            # M-24: fetch first and sanity-check before wiping the current
            # universe; a truncated master must not empty the tradable set.
            specs = await self.broker.get_instruments()
            current_active = int(
                await db.scalar(select(func.count()).select_from(Instrument).where(Instrument.is_active.is_(True)))
                or 0
            )
            if not self._specs_plausible(specs, current_active):
                logger.critical(
                    "scrip_master_sync_aborted_implausible",
                    fetched=len(specs),
                    current_active=current_active,
                )
                return current_active
            await db.execute(update(Instrument).values(is_active=False))
            await db.execute(update(InstrumentExpiry).values(is_active=False))
            await db.commit()
            return await self.sync_instruments(db, specs=specs)

        # M-24: re-sync when the stored master came from a different broker
        # (tokens are broker-specific; stale Angel tokens break Kite calls).
        adapter_name = getattr(self.broker, "adapter_name", "mock")
        sample = await db.scalar(
            select(Instrument.raw_spec)
            .where(Instrument.instrument_type == "INDEX", Instrument.is_active.is_(True))
            .limit(1)
        )
        stored_source = sample.get("source") if isinstance(sample, dict) else None
        count = await db.scalar(select(func.count()).select_from(Instrument).where(Instrument.is_active.is_(True)))
        if count and count > 0 and synced_today and stored_source in (None, adapter_name):
            return int(count)
        if stored_source is not None and stored_source != adapter_name:
            logger.info("scrip_master_resync_broker_switch", stored=stored_source, current=adapter_name)
        return await self.sync_instruments(db)

    @staticmethod
    def _specs_plausible(specs: list[Any], current_active: int) -> bool:
        """M-24 sanity guard: refuse masters that would wipe the universe."""
        if not specs:
            return current_active == 0
        if current_active >= 100 and len(specs) < int(current_active * 0.5):
            return False
        return True

    async def sync_instruments(self, db: AsyncSession, specs: list[Any] | None = None) -> int:
        if specs is None:
            specs = await self.broker.get_instruments()
        current_active = int(
            await db.scalar(select(func.count()).select_from(Instrument).where(Instrument.is_active.is_(True))) or 0
        )
        if not self._specs_plausible(specs, current_active):
            logger.critical(
                "scrip_master_sync_aborted_implausible",
                fetched=len(specs),
                current_active=current_active,
            )
            self.last_sync_summary = {
                "synced_count": 0,
                "deactivated_count": 0,
                "lot_size_changes": [],
                "aborted_implausible_master": True,
            }
            return current_active
        today_ist = utc_now().astimezone(IST).date()
        existing_rows = (await db.scalars(select(Instrument))).all()
        by_key = {(r.exchange, r.token): r for r in existing_rows}

        expiries_seen: set[tuple[str, str, date]] = set()
        seen_keys: set[tuple[str, str]] = set()
        lot_size_changes: list[dict[str, Any]] = []
        lot_change_notified: set[tuple[str, int, int]] = set()
        deactivated_count = 0

        for spec in specs:
            key = (spec.exchange, spec.token)
            seen_keys.add(key)
            is_expired = spec.expiry_date is not None and spec.expiry_date < today_ist
            row = by_key.get(key)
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
                    is_active=not is_expired,
                    raw_spec=spec.raw_spec,
                )
                db.add(row)
            else:
                if row.lot_size != spec.lot_size:
                    chg_key = (spec.underlying_name, row.lot_size, spec.lot_size)
                    if chg_key not in lot_change_notified:
                        lot_change_notified.add(chg_key)
                        lot_size_changes.append(
                            {
                                "underlying": spec.underlying_name,
                                "instrument_type": spec.instrument_type,
                                "old_lot_size": row.lot_size,
                                "new_lot_size": spec.lot_size,
                            }
                        )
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
                row.is_active = not is_expired

            if spec.expiry_date is not None and not is_expired:
                expiries_seen.add((spec.underlying_name, spec.instrument_type, spec.expiry_date))

        # Deactivate expired contracts and stale F&O instruments omitted from latest scrip master
        for key, existing in by_key.items():
            if existing.is_active and (
                (existing.expiry_date is not None and existing.expiry_date < today_ist)
                or (
                    key not in seen_keys
                    and existing.instrument_type in {"OPTIDX", "OPTSTK", "FUTIDX", "FUTSTK"}
                )
            ):
                existing.is_active = False
                deactivated_count += 1

        # Classify weekly vs monthly strictly from active scrip-master expiries (last expiry per month = monthly)
        month_max_expiry: dict[tuple[str, str, int, int], date] = {}
        underlyings_multi_expiry: set[tuple[str, str, int, int]] = set()
        month_counts: dict[tuple[str, str, int, int], int] = {}
        for underlying, inst_type, exp_dt in expiries_seen:
            ym_key = (underlying, inst_type, exp_dt.year, exp_dt.month)
            month_counts[ym_key] = month_counts.get(ym_key, 0) + 1
            if ym_key not in month_max_expiry or exp_dt > month_max_expiry[ym_key]:
                month_max_expiry[ym_key] = exp_dt
        for ym_key, cnt in month_counts.items():
            if cnt > 1:
                underlyings_multi_expiry.add(ym_key)

        existing_exp = (await db.scalars(select(InstrumentExpiry))).all()
        exp_by_key = {(e.underlying_name, e.instrument_type, e.expiry_date): e for e in existing_exp}
        for underlying, inst_type, exp_dt in expiries_seen:
            ym_key = (underlying, inst_type, exp_dt.year, exp_dt.month)
            is_monthly = exp_dt == month_max_expiry.get(ym_key)
            is_weekly = (ym_key in underlyings_multi_expiry) and not is_monthly
            existing_row = exp_by_key.get((underlying, inst_type, exp_dt))
            if existing_row is None:
                db.add(
                    InstrumentExpiry(
                        underlying_name=underlying,
                        instrument_type=inst_type,
                        expiry_date=exp_dt,
                        is_weekly=is_weekly,
                        is_monthly=is_monthly,
                        is_active=True,
                    )
                )
            else:
                existing_row.is_weekly = is_weekly
                existing_row.is_monthly = is_monthly
                existing_row.is_active = True

        for exp_key, existing_row in exp_by_key.items():
            if existing_row.is_active and (exp_key[2] < today_ist or exp_key not in expiries_seen):
                existing_row.is_active = False

        if lot_size_changes:
            logger.warning("scrip_master_lot_size_changed", changes=lot_size_changes)
            await record_audit_log(
                db,
                action="SCRIP_MASTER_LOT_SIZE_CHANGED",
                resource_type="instrument_master",
                actor_user_id=None,
                details={"changes": lot_size_changes, "deactivated_contracts": deactivated_count},
            )
            notifier = NotificationService()
            active_users = (await db.scalars(select(User).where(User.is_active.is_(True)))).all()
            summary = ", ".join(
                f"{c['underlying']}: {c['old_lot_size']}->{c['new_lot_size']}" for c in lot_size_changes[:5]
            )
            for u in active_users:
                await notifier.emit(
                    db,
                    user_id=u.id,
                    event_type=NotificationType.SCRIP_MASTER_UPDATE,
                    severity="WARNING",
                    title="F&O Lot Size Changed in Scrip Master",
                    message=f"Exchange scrip-master lot size update detected: {summary}",
                    dedup_key=f"lot-chg-{today_ist.isoformat()}-{summary[:40]}",
                    payload={"changes": lot_size_changes},
                )

        if deactivated_count > 0:
            logger.info("scrip_master_deactivated_expired", deactivated=deactivated_count)

        self.last_sync_summary = {
            "synced_count": len(specs),
            "deactivated_count": deactivated_count,
            "lot_size_changes": lot_size_changes,
        }
        # Daily-sync marker for the C1 staleness guard (same transaction).
        await record_audit_log(
            db,
            action="SCRIP_MASTER_SYNCED",
            resource_type="instrument_master",
            actor_user_id=None,
            details={
                "ist_date": today_ist.isoformat(),
                "synced_count": len(specs),
                "deactivated_count": deactivated_count,
            },
        )
        try:
            await db.commit()
        except IntegrityError:
            # Another process synced first; its rows win. Roll back our copy
            # and report the stored count instead of failing the request.
            await db.rollback()
            self._last_sync_ist_date = today_ist
            count = await db.scalar(
                select(func.count()).select_from(Instrument).where(Instrument.is_active.is_(True))
            )
            return int(count or 0)
        self._last_sync_ist_date = today_ist
        return len(specs)

    async def get_instrument(self, db: AsyncSession, symbol_or_underlying: str) -> Instrument:
        await self.ensure_instruments_synced(db)
        key = symbol_or_underlying.strip().upper()
        # Prefer exact non-BSE trading_symbol matches first so a bare BSE ticker
        # (e.g. "COFORGE") never shadows the primary NSE EQ row ("COFORGE-EQ").
        inst = await db.scalar(
            select(Instrument)
            .where(
                func.upper(Instrument.trading_symbol) == key,
                Instrument.is_active.is_(True),
                Instrument.exchange != "BSE",
            )
            .order_by(
                case((Instrument.exchange == "NSE", 0), else_=1),
                Instrument.exchange,
            )
        )
        if inst is None:
            inst = await db.scalar(
                select(Instrument)
                .where(
                    func.upper(Instrument.underlying_name) == key,
                    Instrument.instrument_type.in_(["INDEX", "EQ"]),
                    Instrument.is_active.is_(True),
                )
                .order_by(
                    case((Instrument.exchange == "NSE", 0), (Instrument.exchange == "BSE", 1), else_=2),
                    Instrument.exchange,
                )
            )
        if inst is None:
            inst = await db.scalar(
                select(Instrument).where(
                    func.upper(Instrument.trading_symbol) == key,
                    Instrument.is_active.is_(True),
                )
            )
        if inst is None:
            raise NotFoundError("Instrument", symbol_or_underlying)
        return inst

    async def _get_cached_live_quote(self, inst: Instrument, max_stale_ms: int) -> BrokerQuote | None:
        """Read fresh streaming tick from Redis (`quote:{token}`) populated by market_stream worker."""
        cached = await shared_cache.get_json(f"quote:{inst.token}")
        if not isinstance(cached, dict) or cached.get("ltp") is None:
            return None
        ts_raw = cached.get("quote_ts_utc")
        if not ts_raw:
            return None
        try:
            q_ts = to_utc(datetime.fromisoformat(str(ts_raw)))
        except ValueError:
            return None
        age_ms = max(0, int((utc_now() - q_ts).total_seconds() * 1000))
        if age_ms > max_stale_ms:
            return None
        prov_str = str(cached.get("provenance") or "LIVE")
        prov = DataProvenance(prov_str) if prov_str in DataProvenance.__members__ else DataProvenance.LIVE
        bids = [
            DepthLevel(price=Decimal(str(b["price"])), quantity=int(b["quantity"]), orders=int(b.get("orders", 1)))
            for b in (cached.get("bids") or [])
            if isinstance(b, dict) and b.get("price") is not None
        ]
        asks = [
            DepthLevel(price=Decimal(str(a["price"])), quantity=int(a["quantity"]), orders=int(a.get("orders", 1)))
            for a in (cached.get("asks") or [])
            if isinstance(a, dict) and a.get("price") is not None
        ]
        return BrokerQuote(
            exchange=str(cached.get("exchange") or inst.exchange),
            token=inst.token,
            trading_symbol=inst.trading_symbol,
            ltp=Decimal(str(cached["ltp"])),
            prev_close=Decimal(str(cached["prev_close"])) if cached.get("prev_close") is not None else None,
            bid_price=Decimal(str(cached["bid_price"])) if cached.get("bid_price") is not None else None,
            ask_price=Decimal(str(cached["ask_price"])) if cached.get("ask_price") is not None else None,
            bid_qty=int(cached["bid_qty"]) if cached.get("bid_qty") is not None else None,
            ask_qty=int(cached["ask_qty"]) if cached.get("ask_qty") is not None else None,
            volume=int(cached.get("volume") or 0),
            open_interest=int(cached["open_interest"]) if cached.get("open_interest") is not None else None,
            quote_ts_utc=q_ts,
            provenance=prov,
            bids=bids,
            asks=asks,
        )

    async def _fetch_quotes_map(self, instruments: list[Instrument]) -> dict[tuple[str, str], BrokerQuote]:
        settings = get_settings()
        out: dict[tuple[str, str], BrokerQuote] = {}
        missing: list[Instrument] = []
        pre_cached: dict[tuple[str, str], Instrument] = {}
        is_live_broker = getattr(self.broker, "adapter_name", "mock") == "angel_one"

        def _stale_ms_for(inst: Instrument) -> int:
            return (
                max(settings.market_data_stale_ms, 4_000)
                if inst.option_type in {"CE", "PE"}
                else min(settings.market_data_stale_ms, 3_000)
            )

        for inst in instruments:
            if is_live_broker:
                cached_q = await self._get_cached_live_quote(inst, _stale_ms_for(inst))
                if cached_q is not None:
                    key = (inst.exchange, inst.token)
                    out[key] = cached_q
                    pre_cached[key] = inst
                    continue
            missing.append(inst)

        if not missing:
            return out

        async with _get_quote_fetch_lock():
            still_missing: list[Instrument] = []
            for inst in missing:
                if is_live_broker:
                    cached_q = await self._get_cached_live_quote(inst, _stale_ms_for(inst))
                    if cached_q is not None:
                        key = (inst.exchange, inst.token)
                        out[key] = cached_q
                        pre_cached[key] = inst
                        continue
                still_missing.append(inst)

            if not still_missing:
                return out

            fetched_map: dict[tuple[str, str], BrokerQuote] = {}
            batch_fn = getattr(self.broker, "get_quotes_batch", None)
            if batch_fn is not None:
                items = [(inst.exchange, inst.token, inst.trading_symbol) for inst in still_missing]
                fetched_map = cast(dict[tuple[str, str], BrokerQuote], await batch_fn(items))
                out.update(fetched_map)
            else:
                for inst in still_missing:
                    q = await self.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
                    fetched_map[(inst.exchange, inst.token)] = q
                    out[(inst.exchange, inst.token)] = q

            # Multi-batch broker fetches can take several seconds; pre-cached
            # WebSocket quotes read before the fetch have aged relative to the
            # freshly fetched legs. Pull newer streaming ticks first, and re-fetch
            # any pre-cached leg whose cached tick aged past its limit.
            if is_live_broker and pre_cached:
                stale_pre_cached: list[Instrument] = []
                now_after_fetch = utc_now()
                for key, inst in pre_cached.items():
                    max_ms = _stale_ms_for(inst)
                    refreshed = await self._get_cached_live_quote(inst, max_ms)
                    if refreshed is not None and refreshed.provenance != DataProvenance.STALE:
                        if to_utc(refreshed.quote_ts_utc) >= to_utc(out[key].quote_ts_utc):
                            out[key] = refreshed
                        continue
                    cur_age_ms = max(0, int((now_after_fetch - to_utc(out[key].quote_ts_utc)).total_seconds() * 1000))
                    if cur_age_ms > max(max_ms, 8_000):
                        stale_pre_cached.append(inst)
                if stale_pre_cached:
                    if batch_fn is not None:
                        refreshed_items = [
                            (inst.exchange, inst.token, inst.trading_symbol) for inst in stale_pre_cached
                        ]
                        refreshed_map = cast(dict[tuple[str, str], BrokerQuote], await batch_fn(refreshed_items))
                        fetched_map.update(refreshed_map)
                        out.update(refreshed_map)
                    else:
                        for inst in stale_pre_cached:
                            q = await self.broker.get_quote(inst.exchange, inst.token, inst.trading_symbol)
                            key = (inst.exchange, inst.token)
                            fetched_map[key] = q
                            out[key] = q

            if is_live_broker and fetched_map:
                latest_q = max(fetched_map.values(), key=lambda q: to_utc(q.quote_ts_utc))
                latest_ts = to_utc(latest_q.quote_ts_utc)
                if latest_ts.year >= 2000:
                    await shared_cache.set_json(
                        "market:latest_quote_ts",
                        {"ts_utc": latest_ts.isoformat(), "ts_ist": latest_ts.astimezone(IST).isoformat()},
                        ttl_seconds=30,
                    )
                inst_by_key = {(inst.exchange, inst.token): inst for inst in still_missing}
                for (q_ex, tok), q in fetched_map.items():
                    if _known_quote_ts(q) is None:
                        continue  # unknown exchange ts: never cache as a fresh quote (H1)
                    inst_meta = inst_by_key.get((q_ex, tok))
                    ttl_s = 4 if (inst_meta is not None and inst_meta.option_type in {"CE", "PE"}) else 3
                    await shared_cache.set_json(
                        f"quote:{tok}",
                        {
                            "exchange": q.exchange,
                            "ltp": str(q.ltp),
                            "prev_close": str(q.prev_close) if q.prev_close is not None else None,
                            "bid_price": str(q.bid_price) if q.bid_price is not None else None,
                            "ask_price": str(q.ask_price) if q.ask_price is not None else None,
                            "bid_qty": q.bid_qty,
                            "ask_qty": q.ask_qty,
                            "volume": q.volume,
                            "open_interest": q.open_interest,
                            "quote_ts_utc": to_utc(q.quote_ts_utc).isoformat(),
                            "provenance": q.provenance.value,
                            "bids": [
                                {"price": str(b.price), "quantity": b.quantity, "orders": b.orders} for b in q.bids
                            ],
                            "asks": [
                                {"price": str(a.price), "quantity": a.quantity, "orders": a.orders} for a in q.asks
                            ],
                        },
                        ttl_seconds=ttl_s,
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
                    "order_flow": compute_order_flow_imbalance(quote.bids, quote.asks),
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
        # Prevent short-limit callers (e.g. analytics/vrp limit=60) from
        # poisoning the shared 1D cache needed by equity-delivery RS (>=64 bars).
        fetch_limit = max(limit, 260) if (is_live_broker and timeframe == "1D") else limit
        cache_key = f"candles:{inst.exchange}:{inst.token}:{timeframe}"

        def _serialize_candles(bars_list: list[BrokerCandle]) -> list[dict[str, Any]]:
            return [
                {
                    "candle_ts_utc": c.candle_ts_utc.isoformat(),
                    "open_price": str(c.open_price),
                    "high_price": str(c.high_price),
                    "low_price": str(c.low_price),
                    "close_price": str(c.close_price),
                    "volume": c.volume,
                    "open_interest": c.open_interest,
                    "provenance": c.provenance.value,
                }
                for c in bars_list
            ]

        def _deserialize_candles(raw_list: Any) -> list[BrokerCandle] | None:
            if not isinstance(raw_list, list) or not raw_list:
                return None
            return [
                BrokerCandle(
                    candle_ts_utc=datetime.fromisoformat(str(item["candle_ts_utc"])),
                    open_price=Decimal(str(item["open_price"])),
                    high_price=Decimal(str(item["high_price"])),
                    low_price=Decimal(str(item["low_price"])),
                    close_price=Decimal(str(item["close_price"])),
                    volume=int(item.get("volume", 0)),
                    open_interest=int(item["open_interest"]) if item.get("open_interest") is not None else None,
                    provenance=DataProvenance(str(item.get("provenance", "LIVE"))),
                )
                for item in raw_list
            ]

        # Deduplicate concurrent UI /candles + /indicators + /market-regime live historical fetches across workers
        if is_live_broker:
            cached_raw = await shared_cache.get_json(cache_key)
            cached = _deserialize_candles(cached_raw)
            if cached:
                return inst, await self._overlay_live_tick_on_candles(
                    inst, cached[-limit:], settings_stale_ms=30_000, timeframe=timeframe
                )

        async def _set_candle_cache(
            bars_to_cache: list[BrokerCandle],
            ttl_s: int,
            *,
            preserve_longer: bool = False,
        ) -> None:
            if not is_live_broker or not bars_to_cache:
                return
            if preserve_longer:
                existing = _deserialize_candles(await shared_cache.get_json(cache_key))
                if existing and len(existing) > len(bars_to_cache):
                    return
            await shared_cache.set_json(cache_key, _serialize_candles(bars_to_cache), ttl_s)

        async def _load_db_candles(provenance: DataProvenance) -> list[BrokerCandle]:
            sql_limit = max(fetch_limit * 4, 1200) if timeframe == "1D" else fetch_limit
            stmt = select(MarketCandle).where(
                MarketCandle.instrument_id == inst.id,
                MarketCandle.timeframe == timeframe,
            )
            if is_live_broker:
                stmt = stmt.where(MarketCandle.provenance != DataProvenance.PAPER.value)
            db_rows = (
                await db.scalars(
                    stmt.order_by(MarketCandle.candle_ts.desc()).limit(sql_limit)
                )
            ).all()
            if timeframe == "1D":
                dedup_rows: list[MarketCandle] = []
                seen_dates: set[date] = set()
                for r in db_rows:
                    ist_day = to_utc(r.candle_ts).astimezone(IST).date()
                    if ist_day in seen_dates:
                        continue
                    seen_dates.add(ist_day)
                    dedup_rows.append(r)
                    if len(dedup_rows) >= fetch_limit:
                        break
                selected_rows = dedup_rows
            else:
                selected_rows = list(db_rows)
            return [
                BrokerCandle(
                    candle_ts_utc=to_utc(r.candle_ts),
                    open_price=r.open_price,
                    high_price=r.high_price,
                    low_price=r.low_price,
                    close_price=r.close_price,
                    volume=int(r.volume or 0),
                    open_interest=int(r.open_interest) if r.open_interest is not None else None,
                    provenance=provenance,
                )
                for r in reversed(selected_rows)
            ]

        hist_rl_key = "candles:hist_rate_limited"
        fetch_lock = _get_candle_fetch_lock(inst.exchange, inst.token, timeframe)
        async with fetch_lock:
            if is_live_broker:
                cached_raw = await shared_cache.get_json(cache_key)
                cached = _deserialize_candles(cached_raw)
                if cached:
                    return inst, await self._overlay_live_tick_on_candles(
                        inst, cached[-limit:], settings_stale_ms=30_000, timeframe=timeframe
                    )
                if timeframe == "1D":
                    db_daily = await _load_db_candles(DataProvenance.LIVE)
                    expected_date = _expected_latest_daily_session_date(utc_now().astimezone(IST))
                    if (
                        len(db_daily) >= min(25, fetch_limit)
                        and to_utc(db_daily[-1].candle_ts_utc).astimezone(IST).date() >= expected_date
                    ):
                        await _set_candle_cache(db_daily, 1800)
                        return inst, await self._overlay_live_tick_on_candles(
                            inst, db_daily[-limit:], settings_stale_ms=30_000, timeframe=timeframe
                        )
                elif timeframe in {"5m", "15m", "30m", "60m"}:
                    db_intraday = await _load_db_candles(DataProvenance.LIVE)
                    if len(db_intraday) >= min(25, fetch_limit):
                        latest_age_s = (utc_now() - to_utc(db_intraday[-1].candle_ts_utc)).total_seconds()
                        if latest_age_s <= (step_min * 60 + 30):
                            await _set_candle_cache(db_intraday, 60)
                            return inst, await self._overlay_live_tick_on_candles(
                                inst, db_intraday[-limit:], settings_stale_ms=30_000, timeframe=timeframe
                            )
                if await shared_cache.get_json(hist_rl_key):
                    fallback_bars = await _load_db_candles(DataProvenance.DELAYED)
                    if len(fallback_bars) >= 5:
                        await _set_candle_cache(fallback_bars, 30, preserve_longer=True)
                        return inst, fallback_bars[-limit:]
                    raise BrokerError(
                        "SmartAPI historical rate limit cooldown active",
                        code="RATE_LIMITED",
                    )
                if not self.allow_broker_candle_fetch:
                    fallback_bars = await _load_db_candles(DataProvenance.DELAYED)
                    if len(fallback_bars) >= 25:
                        return inst, fallback_bars[-limit:]
                    raise BrokerError(
                        "Historical fetch skipped due to scan budget",
                        code="CANDLE_BUDGET_EXCEEDED",
                    )
                min_lookback = timedelta(days=280 if timeframe == "1D" else 5)
                from_dt = min(to_dt - timedelta(minutes=step_min * fetch_limit), to_dt - min_lookback)
            else:
                if not self.allow_broker_candle_fetch:
                    raise BrokerError(
                        "Historical fetch skipped due to scan budget",
                        code="CANDLE_BUDGET_EXCEEDED",
                    )
                from_dt = to_dt - timedelta(minutes=step_min * limit)

            try:
                self.broker_candle_fetch_count += 1
                candles = await self.broker.get_historical_candles(inst.exchange, inst.token, timeframe, from_dt, to_dt)
            except Exception as exc:
                if (
                    is_live_broker
                    and isinstance(exc, BrokerError)
                    and exc.code in {"HTTP_403", "HTTP_429", "RATE_LIMITED"}
                ):
                    await shared_cache.set_json(hist_rl_key, {"active": True}, ttl_seconds=25)
                fallback_bars = await _load_db_candles(DataProvenance.DELAYED)
                if len(fallback_bars) >= 5:
                    if is_live_broker:
                        await _set_candle_cache(fallback_bars, 30, preserve_longer=True)
                    return inst, fallback_bars[-limit:]
                raise

            cache_ttl_s = (
                1800
                if timeframe == "1D"
                else (600 if timeframe == "60m" else (300 if timeframe in {"15m", "30m"} else 60))
            )
            if is_live_broker and candles:
                await _set_candle_cache(candles, cache_ttl_s)

            if candles:
                inst_id = inst.id

                async def _write_candles(wdb: AsyncSession) -> bool:
                    min_ts = min(to_utc(c.candle_ts_utc) for c in candles) - timedelta(
                        days=1 if timeframe == "1D" else 0,
                        seconds=1,
                    )
                    existing_rows = (
                        await wdb.execute(
                            select(MarketCandle.candle_ts, MarketCandle.provenance).where(
                                MarketCandle.instrument_id == inst_id,
                                MarketCandle.timeframe == timeframe,
                                MarketCandle.candle_ts >= min_ts,
                            )
                        )
                    ).all()
                    existing_ts = {to_utc(row_ts) for row_ts, _ in existing_rows}
                    existing_daily_keys = (
                        {
                            (to_utc(row_ts).astimezone(IST).date(), str(row_prov))
                            for row_ts, row_prov in existing_rows
                        }
                        if timeframe == "1D"
                        else set()
                    )
                    added = False
                    for c in candles:
                        ts = to_utc(c.candle_ts_utc)
                        if timeframe == "1D":
                            daily_key = (ts.astimezone(IST).date(), c.provenance.value)
                            if daily_key in existing_daily_keys or ts in existing_ts:
                                continue
                            existing_daily_keys.add(daily_key)
                        elif ts in existing_ts:
                            continue
                        wdb.add(
                            MarketCandle(
                                candle_ts=ts,
                                instrument_id=inst_id,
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
                    return added

                async with _CANDLE_WRITE_LOCK:
                    await run_best_effort_sqlite_write(db, _write_candles)
        result_candles = candles[-limit:]
        if is_live_broker:
            return inst, await self._overlay_live_tick_on_candles(
                inst, result_candles, settings_stale_ms=30_000, timeframe=timeframe
            )
        return inst, result_candles

    async def get_candles_before(
        self,
        db: AsyncSession,
        symbol: str,
        *,
        timeframe: str,
        limit: int,
        before: datetime,
    ) -> tuple[Instrument, list[BrokerCandle], bool]:
        """Scroll-back page: bars strictly before ``before`` (newest last).

        DB-recorded bars first; when the DB page is short, one broker
        historical window ending at the cursor tops it up (subject to the
        broker's own rate limiter) and new bars are persisted so the next
        scroll-back is a pure DB read.  Returns ``has_more`` from a
        limit+1 probe of the merged source.
        """
        if timeframe not in SUPPORTED_TIMEFRAMES:
            timeframe = "5m"
        inst = await self.get_instrument(db, symbol)
        before_utc = to_utc(before)
        rows = (
            await db.scalars(
                select(MarketCandle)
                .where(
                    MarketCandle.instrument_id == inst.id,
                    MarketCandle.timeframe == timeframe,
                    MarketCandle.candle_ts < before_utc,
                )
                .order_by(MarketCandle.candle_ts.desc())
                .limit(limit + 1)
            )
        ).all()
        by_ts: dict[datetime, BrokerCandle] = {
            to_utc(r.candle_ts): BrokerCandle(
                candle_ts_utc=to_utc(r.candle_ts),
                open_price=r.open_price,
                high_price=r.high_price,
                low_price=r.low_price,
                close_price=r.close_price,
                volume=int(r.volume or 0),
                open_interest=int(r.open_interest) if r.open_interest is not None else None,
                provenance=DataProvenance(r.provenance)
                if r.provenance in DataProvenance.__members__
                else DataProvenance.DELAYED,
            )
            for r in rows
        }
        if len(by_ts) <= limit:
            step_min = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "60m": 60, "1D": 1440}[timeframe]
            # Intraday sessions are ~375m of a 1440m day: widen the window
            # so weekends/overnight gaps still yield a full page.
            window = timedelta(days=limit * 2) if timeframe == "1D" else timedelta(minutes=step_min * limit * 6)
            try:
                broker_bars = await self.broker.get_historical_candles(
                    inst.exchange, inst.token, timeframe, before_utc - window, before_utc
                )
            except Exception as exc:
                get_logger(__name__).warning(
                    "candles_before_broker_failed", symbol=symbol, timeframe=timeframe, error=str(exc)
                )
                broker_bars = []
            added = False
            for bar in broker_bars:
                ts = to_utc(bar.candle_ts_utc)
                if ts >= before_utc or ts in by_ts:
                    continue
                by_ts[ts] = bar
                db.add(
                    MarketCandle(
                        candle_ts=ts,
                        instrument_id=inst.id,
                        timeframe=timeframe,
                        open_price=bar.open_price,
                        high_price=bar.high_price,
                        low_price=bar.low_price,
                        close_price=bar.close_price,
                        volume=int(bar.volume or 0),
                        open_interest=bar.open_interest,
                        provenance=bar.provenance.value,
                    )
                )
                added = True
            if added:
                try:
                    await db.commit()
                except Exception:
                    await db.rollback()
        ordered = [by_ts[ts] for ts in sorted(by_ts)]
        has_more = len(ordered) > limit
        return inst, ordered[-limit:], has_more

    async def get_nearest_future_instrument(self, db: AsyncSession, underlying_name: str) -> Instrument | None:
        today_ist = utc_now().astimezone(IST).date()
        fut = await db.scalar(
            select(Instrument)
            .where(
                func.upper(Instrument.underlying_name) == underlying_name.strip().upper(),
                Instrument.instrument_type.in_(["FUTIDX", "FUTSTK"]),
                Instrument.is_active.is_(True),
                Instrument.expiry_date >= today_ist,
            )
            .order_by(Instrument.expiry_date.asc())
            .limit(1)
        )
        return fut

    async def attach_index_futures_proxy(
        self,
        db: AsyncSession,
        inst: Instrument,
        candles: list[BrokerCandle],
        timeframe: str,
    ) -> list[BrokerCandle]:
        """Populate zero-volume NSE index spot candles with nearest active FUTIDX bar volume for VWAP/profile."""
        if inst.instrument_type != "INDEX" or not candles:
            return candles
        if sum(int(c.volume or 0) for c in candles) > 0:
            return candles
        try:
            fut = await self.get_nearest_future_instrument(db, inst.underlying_name)
            if fut is None:
                return candles
            _, fut_candles = await self.get_candles(db, fut.trading_symbol, timeframe=timeframe, limit=len(candles))
            if not fut_candles:
                return candles
            fut_vol_by_ts = {to_utc(fc.candle_ts_utc): int(fc.volume or 0) for fc in fut_candles}
            return [
                c.model_copy(update={"volume": fut_vol_by_ts[to_utc(c.candle_ts_utc)]})
                if to_utc(c.candle_ts_utc) in fut_vol_by_ts
                else c
                for c in candles
            ]
        except Exception:
            return candles

    async def _overlay_live_tick_on_candles(
        self,
        inst: Instrument,
        candles: list[BrokerCandle],
        *,
        settings_stale_ms: int = 30_000,
        timeframe: str = "5m",
    ) -> list[BrokerCandle]:
        if not candles:
            return candles
        merged = list(candles)
        # Merge tick-aggregated live bars from SmartWebSocketV2 if available
        if timeframe in {"1m", "3m", "5m", "15m", "30m", "60m"}:
            try:
                from app.market_data.ingestion.streamer import live_streamer

                stream_bars = live_streamer.get_recent_candles(inst.token, timeframe=timeframe)
                if stream_bars:
                    by_ts = {to_utc(b.candle_ts_utc): b for b in merged}
                    for sb in stream_bars:
                        s_ts = to_utc(sb.candle_ts_utc)
                        if s_ts in by_ts:
                            prev = by_ts[s_ts]
                            by_ts[s_ts] = prev.model_copy(
                                update={
                                    "high_price": max(prev.high_price, sb.high_price),
                                    "low_price": min(prev.low_price, sb.low_price),
                                    "close_price": sb.close_price,
                                    "volume": max(prev.volume, sb.volume),
                                    "provenance": sb.provenance,
                                }
                            )
                        elif merged and s_ts > to_utc(merged[-1].candle_ts_utc):
                            by_ts[s_ts] = sb
                    merged = [by_ts[k] for k in sorted(by_ts.keys())][-len(candles) :]
            except Exception:
                pass

        live_q = await self._get_cached_live_quote(inst, settings_stale_ms)
        if live_q is None or live_q.ltp <= Decimal("0"):
            return merged
        last = merged[-1]
        if to_utc(live_q.quote_ts_utc) < to_utc(last.candle_ts_utc):
            return merged
        updated = last.model_copy(
            update={
                "close_price": live_q.ltp,
                "high_price": max(last.high_price, live_q.ltp),
                "low_price": min(last.low_price, live_q.ltp),
                "provenance": live_q.provenance,
            }
        )
        return [*merged[:-1], updated]

    async def get_quotes_for_symbols(
        self, db: AsyncSession, symbols: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Batched quotes for many symbols in one broker round-trip when supported.

        Returns {symbol: {ltp, prev_close, provenance, quote_ts_utc}} for
        symbols that resolved; unresolvable symbols are omitted, never faked.
        """
        settings = get_settings()
        instruments: list[Instrument] = []
        symbol_by_key: dict[tuple[str, str], str] = {}
        for sym in symbols:
            try:
                inst = await self.get_instrument(db, sym)
            except Exception as exc:
                get_logger(__name__).debug("batch_quote_symbol_unresolved", symbol=sym, error=str(exc))
                continue
            instruments.append(inst)
            symbol_by_key[(inst.exchange, inst.token)] = sym.strip().upper()
        if not instruments:
            return {}
        quote_map = await self._fetch_quotes_map(instruments)
        out: dict[str, dict[str, Any]] = {}
        for key, sym in symbol_by_key.items():
            quote = quote_map.get(key)
            if quote is None:
                continue
            quality = validate_quote_quality(quote, max_stale_ms=settings.market_data_stale_ms)
            out[sym] = {
                "ltp": quote.ltp,
                "prev_close": quote.prev_close,
                "volume": quote.volume,
                "open_interest": quote.open_interest,
                "provenance": quality.provenance.value,
                "quote_ts_utc": quote.quote_ts_utc,
            }
        return out

    async def get_quote_for_symbol(self, db: AsyncSession, symbol: str) -> dict[str, Any]:
        settings = get_settings()
        inst = await self.get_instrument(db, symbol)
        inst_id = inst.id
        inst_exchange = inst.exchange
        inst_token = inst.token
        inst_symbol = inst.trading_symbol
        inst_underlying = inst.underlying_name
        inst_lot_size = inst.lot_size
        inst_tick_size = inst.tick_size
        inst_type = inst.instrument_type
        quote_map = await self._fetch_quotes_map([inst])
        quote = quote_map.get((inst_exchange, inst_token))
        if quote is None:
            quote = await self.broker.get_quote(inst_exchange, inst_token, inst_symbol)
        quality = validate_quote_quality(quote, max_stale_ms=settings.market_data_stale_ms)
        persist_key = f"q_db:{inst_token}"
        # Never persist an epoch-sentinel quote timestamp as market evidence.
        if _known_quote_ts(quote) is not None and await shared_cache.get_json(persist_key) is None:
            quote_row = MarketQuote(
                quote_ts=to_utc(quote.quote_ts_utc),
                instrument_id=inst_id,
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

            async def _write_quote(wdb: AsyncSession) -> bool:
                wdb.add(quote_row)
                return True

            if await run_best_effort_sqlite_write(db, _write_quote):
                await shared_cache.set_json(persist_key, {"saved": True}, ttl_seconds=15)
        order_flow = compute_order_flow_imbalance(quote.bids, quote.asks)
        order_flow_source = "SPOT_L2"
        if (
            inst_type == "INDEX"
            and order_flow.get("bid_qty_total", 0) == 0
            and order_flow.get("ask_qty_total", 0) == 0
        ):
            try:
                fut = await self.get_nearest_future_instrument(db, inst_underlying)
                if fut is not None:
                    fut_map = await self._fetch_quotes_map([fut])
                    fq = fut_map.get((fut.exchange, fut.token))
                    if fq is None:
                        fq = await self.broker.get_quote(fut.exchange, fut.token, fut.trading_symbol)
                    fut_flow = compute_order_flow_imbalance(fq.bids, fq.asks)
                    if fut_flow.get("bid_qty_total", 0) > 0 or fut_flow.get("ask_qty_total", 0) > 0:
                        order_flow = fut_flow
                        order_flow_source = "FUTIDX_PROXY"
            except Exception:
                pass
        return {
            "instrument_id": str(inst_id),
            "exchange": inst_exchange,
            "token": inst_token,
            "trading_symbol": inst_symbol,
            "underlying_name": inst_underlying,
            "lot_size": inst_lot_size,
            "tick_size": inst_tick_size,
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
            "bids": [{"price": str(b.price), "quantity": b.quantity, "orders": b.orders} for b in quote.bids],
            "asks": [{"price": str(a.price), "quantity": a.quantity, "orders": a.orders} for a in quote.asks],
            "order_flow": order_flow,
            "order_flow_source": order_flow_source,
        }

    async def get_option_chain_raw(
        self,
        db: AsyncSession,
        underlying: str,
        expiry_date: date | None = None,
        *,
        max_quote_strikes: int | None = None,
    ) -> dict[str, Any]:
        await self.ensure_instruments_synced(db)
        u_name = underlying.strip().upper()
        spot_inst = await self.get_instrument(db, u_name)
        spot_map = await self._fetch_quotes_map([spot_inst])
        spot_quote = spot_map.get((spot_inst.exchange, spot_inst.token))
        if spot_quote is None:
            spot_quote = await self.broker.get_quote(spot_inst.exchange, spot_inst.token, spot_inst.trading_symbol)

        if spot_quote.ltp <= Decimal("0"):
            raise BrokerError(f"Spot quote for {u_name} has non-positive LTP; chain unavailable")

        today_ist = utc_now().astimezone(IST).date()
        exp_rows = (
            await db.scalars(
                select(InstrumentExpiry.expiry_date)
                .where(
                    InstrumentExpiry.underlying_name == u_name,
                    InstrumentExpiry.instrument_type.in_(["OPTIDX", "OPTSTK"]),
                    InstrumentExpiry.is_active.is_(True),
                    InstrumentExpiry.expiry_date >= today_ist,
                )
                .order_by(InstrumentExpiry.expiry_date)
            )
        ).all()
        unique_expiries = sorted(set(exp_rows))
        if not unique_expiries:
            # No fallback to expired expiries (audit C1): a chain built on
            # dead contracts is fabricated evidence. Fail loudly instead.
            logger.warning(
                "scrip_master_no_active_expiry",
                underlying=u_name,
                today_ist=today_ist.isoformat(),
            )
            raise NotFoundError("Option expiries (scrip master stale: no active expiry >= today)", u_name)
        target_expiry = expiry_date or unique_expiries[0]
        if target_expiry < today_ist or target_expiry not in unique_expiries:
            logger.warning(
                "scrip_master_expiry_unavailable",
                underlying=u_name,
                requested_expiry=target_expiry.isoformat(),
                nearest_active_expiry=unique_expiries[0].isoformat(),
            )
            raise NotFoundError("Option expiry", f"{u_name} {target_expiry.isoformat()}")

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

        # Quoted legs cover up to 35 strikes (±17 around ATM); PCR and max
        # pain are computed over the FULL contract set from the same batch
        # fetch so their scope labels stay honest (audit M3). Optional
        # max_quote_strikes shrinks the quote batch for auxiliary chains
        # (term-structure ATM IV, swing/pair helpers) without affecting FULL_CHAIN.
        strike_cap = max(3, int(max_quote_strikes)) if max_quote_strikes is not None else 35
        half_cap = strike_cap // 2
        valid_strikes = sorted({c.strike_price for c in all_contracts if c.strike_price is not None})
        spot_ltp = spot_quote.ltp
        if len(valid_strikes) > strike_cap:
            atm_idx = min(range(len(valid_strikes)), key=lambda idx: abs(valid_strikes[idx] - spot_ltp))
            lo = max(0, atm_idx - half_cap)
            hi = min(len(valid_strikes), lo + strike_cap)
            lo = max(0, hi - strike_cap)
            kept_strikes = set(valid_strikes[lo:hi])
        else:
            kept_strikes = set(valid_strikes)
        window_contracts = [c for c in all_contracts if c.strike_price in kept_strikes]

        settings = get_settings()
        is_live_broker = getattr(self.broker, "adapter_name", "mock") == "angel_one"
        chain_stale_ms = max(settings.market_data_stale_ms, 20_000)

        window_keys = {(c.exchange, c.token) for c in window_contracts}
        outer_contracts = [
            c
            for c in all_contracts
            if (c.exchange, c.token) not in window_keys
            and c.strike_price is not None
            and c.option_type in {"CE", "PE"}
        ]
        has_batch = getattr(self.broker, "get_quotes_batch", None) is not None

        async def _fetch_with_fallback(targets: list[Instrument]) -> dict[tuple[str, str], BrokerQuote]:
            if not targets:
                return {}
            q_map = await self._fetch_quotes_map(targets)
            if not has_batch:
                for inst in targets:
                    if (inst.exchange, inst.token) not in q_map:
                        q_map[(inst.exchange, inst.token)] = await self.broker.get_quote(
                            inst.exchange, inst.token, inst.trading_symbol
                        )
            return q_map

        quotes_map: dict[tuple[str, str], BrokerQuote] = {}
        outer_oi_stats: dict[tuple[str, str], tuple[int, int]] = {}
        if max_quote_strikes is not None or not outer_contracts:
            quotes_map = await _fetch_with_fallback(list(window_contracts))
        else:
            # Fetch outer strikes first (with short-lived OI/volume cache for live
            # broker calls so 200-450 contract chains do not exhaust rate limits or
            # age the quoted 35-strike window), then fetch window_contracts last.
            outer_oi_cache_key = f"chain:full_oi:{u_name}:{target_expiry.isoformat()}"
            need_outer_fetch = True
            if is_live_broker:
                cached_oi = await shared_cache.get_json(outer_oi_cache_key)
                if isinstance(cached_oi, dict):
                    loaded: dict[tuple[str, str], tuple[int, int]] = {}
                    for inst in outer_contracts:
                        entry = cached_oi.get(inst.token)
                        if isinstance(entry, list) and len(entry) >= 2:
                            loaded[(inst.exchange, inst.token)] = (int(entry[0]), int(entry[1]))
                        else:
                            loaded.clear()
                            break
                    if len(loaded) == len(outer_contracts):
                        outer_oi_stats = loaded
                        need_outer_fetch = False

            if need_outer_fetch:
                quotes_map.update(await _fetch_with_fallback(outer_contracts))

            quotes_map.update(await _fetch_with_fallback(list(window_contracts)))

            if is_live_broker and need_outer_fetch and quotes_map:
                oi_payload = {
                    c.token: [
                        int(quotes_map[(c.exchange, c.token)].open_interest or 0),
                        int(quotes_map[(c.exchange, c.token)].volume or 0),
                    ]
                    for c in all_contracts
                    if (c.exchange, c.token) in quotes_map
                }
                if oi_payload:
                    await shared_cache.set_json(outer_oi_cache_key, oi_payload, ttl_seconds=180)

        # Refresh spot right after fetching options so spot_qual reflects current time
        # and avoids spot/leg basis skew after multi-batch outer fetches.
        if is_live_broker and (utc_now() - to_utc(spot_quote.quote_ts_utc)).total_seconds() > 3.0:
            spot_stale_cap = min(settings.market_data_stale_ms, 3_000)
            refreshed_spot = await self._get_cached_live_quote(spot_inst, spot_stale_cap)
            if refreshed_spot is None or refreshed_spot.provenance == DataProvenance.STALE:
                spot_refresh_map = await self._fetch_quotes_map([spot_inst])
                refreshed_spot = spot_refresh_map.get((spot_inst.exchange, spot_inst.token))
            if refreshed_spot is not None and refreshed_spot.ltp > Decimal("0"):
                spot_quote = refreshed_spot

        spot_qual = validate_quote_quality(spot_quote, max_stale_ms=chain_stale_ms)

        # Full-chain OI/volume totals + max-pain OI map (OI is a fact even
        # for legs whose LTP is unusable and which are dropped below).
        total_call_oi = 0
        total_put_oi = 0
        total_call_vol = 0
        total_put_vol = 0
        oi_by_strike: dict[Decimal, dict[str, int]] = {}
        fetched_contracts = 0
        for c in all_contracts:
            if c.strike_price is None or c.option_type not in {"CE", "PE"}:
                continue
            key = (c.exchange, c.token)
            q = quotes_map.get(key)
            if q is not None:
                oi = q.open_interest or 0
                vol = q.volume or 0
            elif key in outer_oi_stats:
                oi, vol = outer_oi_stats[key]
            else:
                continue
            fetched_contracts += 1
            oi_by_strike.setdefault(c.strike_price, {"CE": 0, "PE": 0})[c.option_type] += oi
            if c.option_type == "CE":
                total_call_oi += oi
                total_call_vol += vol
            else:
                total_put_oi += oi
                total_put_vol += vol
        total_contracts = sum(
            1 for c in all_contracts if c.strike_price is not None and c.option_type in {"CE", "PE"}
        )
        pcr_scope = "FULL_CHAIN" if fetched_contracts >= total_contracts else "PARTIAL_CHAIN"

        max_pain_strike: Decimal | None = None
        if oi_by_strike and (total_call_oi + total_put_oi) > 0:
            best_payout: Decimal | None = None
            for settle in sorted(oi_by_strike):
                payout = Decimal("0")
                for k, sides in oi_by_strike.items():
                    if settle > k:
                        payout += (settle - k) * Decimal(sides["CE"])
                    elif settle < k:
                        payout += (k - settle) * Decimal(sides["PE"])
                if best_payout is None or payout < best_payout:
                    best_payout = payout
                    max_pain_strike = settle

        strikes_map: dict[Decimal, dict[str, Any]] = {}
        leg_ts_values: list[datetime] = []
        dropped_legs = 0
        for c in window_contracts:
            if c.strike_price is None or c.option_type not in {"CE", "PE"}:
                continue
            q = quotes_map.get((c.exchange, c.token))
            if q is None:
                continue
            # Non-positive LTP legs are dropped, never floored into fake
            # 0.05 bars downstream (audit H8).
            if q.ltp <= Decimal("0"):
                dropped_legs += 1
                continue
            qual = validate_quote_quality(q, max_stale_ms=chain_stale_ms)
            known_ts = _known_quote_ts(q)
            if known_ts is not None:
                leg_ts_values.append(known_ts)
            bucket = strikes_map.setdefault(
                c.strike_price,
                {"strike_price": c.strike_price, "CE": None, "PE": None},
            )
            bucket[c.option_type] = {
                "instrument_id": str(c.id),
                "token": c.token,
                "trading_symbol": c.trading_symbol,
                "lot_size": c.lot_size,
                "ltp": q.ltp,
                "prev_close": q.prev_close,
                "bid_price": q.bid_price,
                "ask_price": q.ask_price,
                "bid_qty": q.bid_qty,
                "ask_qty": q.ask_qty,
                "spread_pct": qual.spread_pct,
                "volume": q.volume or 0,
                "open_interest": q.open_interest or 0,
                "quote_ts_utc": known_ts,
                "provenance": qual.provenance.value,
                "warnings": qual.warnings,
            }
        if dropped_legs:
            logger.warning(
                "option_chain_legs_dropped_nonpositive_ltp",
                underlying=u_name,
                expiry=target_expiry.isoformat(),
                dropped_legs=dropped_legs,
            )
        if not strikes_map:
            raise BrokerError(f"No usable option legs for {u_name} {target_expiry.isoformat()}")

        sorted_strikes = [strikes_map[k] for k in sorted(strikes_map.keys())]
        atm_strike = min(strikes_map.keys(), key=lambda s: abs(s - spot_quote.ltp))
        pcr_oi = (
            (Decimal(total_put_oi) / Decimal(total_call_oi)).quantize(Decimal("0.0001")) if total_call_oi > 0 else None
        )
        pcr_vol = (
            (Decimal(total_put_vol) / Decimal(total_call_vol)).quantize(Decimal("0.0001"))
            if total_call_vol > 0
            else None
        )

        # Chain provenance reflects spot freshness and the median leg age,
        # not just the spot quote's own label (audit M4).
        now = utc_now()
        chain_stale = not spot_qual.is_fresh
        if leg_ts_values:
            ages_ms = sorted(int((now - ts).total_seconds() * 1000) for ts in leg_ts_values)
            median_age_ms = ages_ms[len(ages_ms) // 2]
            sorted_ts = sorted(leg_ts_values)
            if len(sorted_ts) >= 10:
                trim = max(1, len(sorted_ts) // 6)
                core_ts = sorted_ts[trim:-trim] if (len(sorted_ts) - 2 * trim) >= 4 else sorted_ts
            else:
                core_ts = sorted_ts
            spread_ms = int((core_ts[-1] - core_ts[0]).total_seconds() * 1000)
            if median_age_ms > chain_stale_ms or spread_ms > 90_000:
                chain_stale = True
        provenance = "STALE" if chain_stale else spot_quote.provenance.value

        return {
            "underlying_name": u_name,
            "expiry_date": target_expiry,
            "available_expiries": unique_expiries,
            "spot_price": spot_quote.ltp,
            "atm_strike": atm_strike,
            "pcr_oi": pcr_oi,
            "pcr_oi_scope": pcr_scope,
            "pcr_volume": pcr_vol,
            "max_pain_strike": max_pain_strike,
            "max_pain_scope": pcr_scope,
            "dropped_nonpositive_ltp_legs": dropped_legs,
            "snapshot_ts_utc": now,
            "provenance": provenance,
            "strikes": sorted_strikes,
        }
