"""Track 2D audit regression tests (market data / intel / option-chain).

Each test pins one audit finding (C1-C3, H1-H6, H8, M3-M5, M7, M9,
M11-M13) so the fabricated-data paths stay closed. Numeric expectations
are hand-computed where the finding is numeric.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, update

from app.analytics.service import AnalyticsService
from app.brokers.angel_one.client import UNKNOWN_EXCHANGE_TS, AngelOneAdapter
from app.brokers.angel_one.websocket import DuplicateTickFilter, TickCandleAggregator, normalize_smartapi_tick
from app.brokers.base import BrokerQuote, InstrumentSpec
from app.core.cache import shared_cache
from app.core.config import DataProvenance
from app.core.exceptions import NotFoundError
from app.core.time_utils import IST
from app.greeks.bsm import (
    bsm_price_and_greeks,
    compute_synthetic_forward,
    implied_carry_yield,
    solve_implied_volatility,
    time_to_expiry_years,
)
from app.intel.intraday_proxies import compute_intraday_institutional_proxies
from app.intel.service import _parse_nse_cash_payload, _parse_nse_participant_oi_csv
from app.market_data import recorder as recorder_mod
from app.market_data.ingestion.service import MarketDataService
from app.market_data.quality.validator import validate_quote_quality
from app.market_data.recorder import (
    _record_gap_if_any,
    _record_trailing_gap_if_any,
    _upsert_spot_candle,
    get_recorder_health,
    record_market_history_snapshot,
)
from app.models.analytics import GreeksSnapshot
from app.models.market import (
    Instrument,
    InstrumentExpiry,
    MarketCandle,
    OptionChainSnapshot,
    OptionContractHistory,
    RecordingGap,
)
from app.models.system import AuditLog
from app.option_chain.analyzer import enrich_option_chain
from app.option_chain.gex_v2 import compute_gex_v2_profile
from app.volatility.svi import durrleman_g, fit_svi_surface

EXP1 = date(2026, 12, 22)
EXP2 = date(2026, 12, 29)
NOW = datetime(2026, 12, 21, 10, 0, tzinfo=IST).astimezone(UTC)  # Monday 10:00 IST


# --------------------------------------------------------------------------
# Fakes / seeding helpers
# --------------------------------------------------------------------------


class _StubBroker:
    adapter_name = "mock"

    def __init__(self, specs: list[InstrumentSpec] | None = None) -> None:
        self._specs = specs or []
        self.instrument_calls = 0
        self.quotes: dict[tuple[str, str], BrokerQuote] = {}

    async def get_instruments(self) -> list[InstrumentSpec]:
        self.instrument_calls += 1
        return list(self._specs)

    async def get_quote(self, exchange: str, token: str, trading_symbol: str) -> BrokerQuote:
        return self.quotes[(exchange, token)]

    async def get_quotes_batch(self, items: list[tuple[str, str, str]]) -> dict[tuple[str, str], BrokerQuote]:
        return {k: v for k, v in self.quotes.items() if k in {(e, t) for e, t, _ in items}}


def _quote(token: str, symbol: str, *, ltp: str = "100", ts: datetime | None = None, **over: Any) -> BrokerQuote:
    q = BrokerQuote(
        exchange="NFO",
        token=token,
        trading_symbol=symbol,
        ltp=Decimal(ltp),
        bid_price=Decimal("99"),
        ask_price=Decimal("101"),
        volume=1000,
        open_interest=1000,
        # Chain-builder freshness is judged against the real clock.
        quote_ts_utc=ts or datetime.now(UTC),
        provenance=DataProvenance.LIVE,
    )
    for k, v in over.items():
        setattr(q, k, v)
    return q


async def _seed_sync_marker(db: Any, *, days_ago: int = 0) -> None:
    db.add(
        AuditLog(
            action="SCRIP_MASTER_SYNCED",
            resource_type="instrument_master",
            occurred_at=datetime.now(UTC) - timedelta(days=days_ago),
            details={},
        )
    )
    await db.commit()


async def _seed_chain_master(
    db: Any, broker: _StubBroker, *, strikes: list[int], spot_ts: datetime | None = None
) -> None:
    spot_ts = spot_ts or datetime.now(UTC)
    active_expiry = datetime.now(IST).date() + timedelta(days=7)
    """Seed INDEX + OPTIDX instruments/expiry and matching stub quotes."""
    await _seed_sync_marker(db)
    db.add(
        Instrument(
            exchange="NSE", token="99926000", trading_symbol="NIFTY", underlying_name="NIFTY",
            instrument_type="INDEX", lot_size=1,
        )
    )
    db.add(
        InstrumentExpiry(
            underlying_name="NIFTY", instrument_type="OPTIDX", expiry_date=active_expiry,
            is_weekly=True, is_monthly=False, is_active=True,
        )
    )
    broker.quotes[("NSE", "99926000")] = _quote("99926000", "NIFTY", ltp="24500", ts=spot_ts)
    broker.quotes[("NSE", "99926000")].exchange = "NSE"
    for strike in strikes:
        for opt in ("CE", "PE"):
            scrip_id = f"T{strike}{opt}"
            db.add(
                Instrument(
                    exchange="NFO", token=scrip_id, trading_symbol=f"NIFTY{strike}{opt}",
                    underlying_name="NIFTY", instrument_type="OPTIDX", option_type=opt,
                    expiry_date=active_expiry, strike_price=Decimal(strike), lot_size=65,
                )
            )
            broker.quotes[("NFO", scrip_id)] = _quote(scrip_id, f"NIFTY{strike}{opt}")
    await db.commit()


# --------------------------------------------------------------------------
# C1 — scrip-master re-sync + expired-expiry honesty
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c1_second_day_call_resyncs(db_session):
    specs = [
        InstrumentSpec(
            exchange="NSE", token="99926000", trading_symbol="NIFTY", underlying_name="NIFTY",
            instrument_type="INDEX", lot_size=1, tick_size=Decimal("0.05"),
        )
    ]
    broker = _StubBroker(specs)
    svc = MarketDataService(broker)  # type: ignore[arg-type]
    await svc.ensure_instruments_synced(db_session)
    assert broker.instrument_calls == 1
    # Same IST day: no re-sync.
    await MarketDataService(broker).ensure_instruments_synced(db_session)  # type: ignore[arg-type]
    assert broker.instrument_calls == 1
    # Next IST day (marker backdated): must re-sync.
    await db_session.execute(
        update(AuditLog).values(occurred_at=datetime.now(UTC) - timedelta(days=1))
    )
    await db_session.commit()
    await MarketDataService(broker).ensure_instruments_synced(db_session)  # type: ignore[arg-type]
    assert broker.instrument_calls == 2


@pytest.mark.asyncio
async def test_c1_all_expired_master_yields_no_chain(db_session):
    past = date(2026, 12, 15)
    specs = [
        InstrumentSpec(
            exchange="NSE", token="99926000", trading_symbol="NIFTY", underlying_name="NIFTY",
            instrument_type="INDEX", lot_size=1, tick_size=Decimal("0.05"),
        ),
        InstrumentSpec(
            exchange="NFO", token="T1", trading_symbol="NIFTY24500CE", underlying_name="NIFTY",
            instrument_type="OPTIDX", option_type="CE", expiry_date=past,
            strike_price=Decimal("24500"), lot_size=65, tick_size=Decimal("0.05"),
        ),
    ]
    broker = _StubBroker(specs)
    broker.quotes[("NSE", "99926000")] = _quote("99926000", "NIFTY", ltp="24500")
    broker.quotes[("NSE", "99926000")].exchange = "NSE"
    svc = MarketDataService(broker)  # type: ignore[arg-type]
    with pytest.raises(NotFoundError):
        await svc.get_option_chain_raw(db_session, "NIFTY")


# --------------------------------------------------------------------------
# C2 — recorder per-underlying isolation
# --------------------------------------------------------------------------


def _rec_leg(sym: str, **over: Any) -> dict[str, Any]:
    leg: dict[str, Any] = {
        "trading_symbol": sym, "ltp": "120.50", "prev_close": "118.00",
        "bid_price": "120.00", "ask_price": "121.00", "bid_qty": 650, "ask_qty": 325,
        "spread_pct": "0.83", "volume": 1000, "open_interest": 50000,
        "quote_ts_utc": (NOW - timedelta(seconds=3)).isoformat(), "provenance": "LIVE",
        "warnings": [], "iv": "13.25", "iv_status": "VALID", "pricing_model": "BSM_FORWARD_ADJUSTED",
        "delta": "0.52", "gamma": "0.0011", "theta": "-8.40", "vega": "11.20", "rho": "2.35",
        "prob_itm": "0.51", "gex": "1000", "liquidity_score": "80", "lot_size": 65,
    }
    leg.update(over)
    return leg


def _rec_chain(u_name: str, exp: date = EXP1, **leg_over: Any) -> dict[str, Any]:
    strikes = []
    for strike in (24400, 24500, 24600):
        strikes.append(
            {
                "strike_price": str(strike),
                "CE": _rec_leg(f"{u_name}{strike}CE", **leg_over),
                "PE": _rec_leg(f"{u_name}{strike}PE", **leg_over),
            }
        )
    return {
        "underlying_name": u_name, "expiry_date": exp.isoformat(), "spot_price": "24510.00",
        "atm_strike": "24500", "atm_index": 1, "pcr_oi": "0.95", "pcr_volume": "0.9",
        "atm_iv": "13.25", "available_expiries": [exp.isoformat()], "provenance": "LIVE",
        "forward_source": "PARITY_TWO_SIDED", "synthetic_forward_price": "24520.00",
        "strikes": strikes,
    }


class _FakeAnalyticsC2:
    spots: dict[str, Instrument] = {}
    fail: set[str] = set()

    def __init__(self, broker: Any) -> None:
        outer = self

        class _Svc:
            async def get_instrument(self, db: Any, underlying: str) -> Instrument:
                return outer.spots[underlying]

        self.market_svc = _Svc()

    async def get_enriched_option_chain(
        self, db: Any, underlying: str, expiry_date: Any = None, **kw: Any
    ) -> dict[str, Any]:
        if underlying in self.fail:
            raise RuntimeError(f"chain build exploded for {underlying}")
        return _rec_chain(underlying)

    async def get_volatility(self, db: Any, underlying: str, preloaded_chain: Any = None) -> dict[str, Any]:
        return {}


async def _seed_recorder_instruments(db: Any, u_name: str) -> Instrument:
    spot = Instrument(
        exchange="NSE", token=f"SPOT{u_name}", trading_symbol=u_name, underlying_name=u_name,
        instrument_type="INDEX", lot_size=65,
    )
    db.add(spot)
    for strike in (24400, 24500, 24600):
        for opt in ("CE", "PE"):
            db.add(
                Instrument(
                    exchange="NFO", token=f"{u_name}{strike}{opt}T", trading_symbol=f"{u_name}{strike}{opt}",
                    underlying_name=u_name, instrument_type="OPTIDX", option_type=opt,
                    expiry_date=EXP1, strike_price=Decimal(strike), lot_size=65,
                )
            )
    await db.commit()
    return spot


@pytest.mark.asyncio
async def test_c2_one_failing_underlying_keeps_others_committed(db_session, monkeypatch):
    db = db_session
    _FakeAnalyticsC2.spots = {
        "NIFTY": await _seed_recorder_instruments(db, "NIFTY"),
        "BANKNIFTY": await _seed_recorder_instruments(db, "BANKNIFTY"),
    }
    _FakeAnalyticsC2.fail = {"BANKNIFTY"}
    monkeypatch.setattr(recorder_mod, "AnalyticsService", _FakeAnalyticsC2)
    out = await record_market_history_snapshot(
        db, broker=object(), underlyings=("NIFTY", "BANKNIFTY"), now_override_utc=NOW, acquire_lease=False
    )
    assert out["recorded_underlyings"] == ["NIFTY"]
    nifty_snaps = int(
        await db.scalar(
            select(func.count(OptionChainSnapshot.id)).where(OptionChainSnapshot.underlying_name == "NIFTY")
        )
        or 0
    )
    bank_snaps = int(
        await db.scalar(
            select(func.count(OptionChainSnapshot.id)).where(OptionChainSnapshot.underlying_name == "BANKNIFTY")
        )
        or 0
    )
    assert nifty_snaps == 1
    assert bank_snaps == 0
    assert out["contracts_saved"] > 0


@pytest.mark.asyncio
async def test_c2_spot_candle_upsert_conflict_safe(db_session):
    db = db_session
    spot = await _seed_recorder_instruments(db, "NIFTY")
    assert await _upsert_spot_candle(
        db, spot_inst_id=spot.id, timeframe="1m", candle_ts=NOW, spot_px=Decimal("24500"), provenance="LIVE"
    )
    await db.commit()
    assert not await _upsert_spot_candle(
        db, spot_inst_id=spot.id, timeframe="1m", candle_ts=NOW, spot_px=Decimal("24520"), provenance="LIVE"
    )
    await db.commit()
    candle = await db.scalar(select(MarketCandle).where(MarketCandle.instrument_id == spot.id))
    assert candle is not None
    assert candle.high_price == Decimal("24520")
    assert candle.low_price == Decimal("24500")
    assert candle.close_price == Decimal("24520")
    # Broker-authoritative bars are never degraded by the recorder upsert.
    candle.provenance = "LIVE"
    await db.commit()
    await _upsert_spot_candle(
        db, spot_inst_id=spot.id, timeframe="1m", candle_ts=NOW, spot_px=Decimal("24000"), provenance="LIVE"
    )
    await db.commit()
    await db.refresh(candle)
    assert candle.close_price == Decimal("24520")


# --------------------------------------------------------------------------
# C3 — analytics snapshots cannot mask recorder gaps
# --------------------------------------------------------------------------


async def _seed_snapshot(db: Any, spot_id: Any, ts: datetime, *, recorder: bool) -> None:
    db.add(
        OptionChainSnapshot(
            snapshot_ts=ts, underlying_instrument_id=spot_id, underlying_name="NIFTY",
            expiry_date=EXP1, spot_price=Decimal("24510"), atm_strike=Decimal("24500"),
            chain_payload={"strikes": []}, provenance="LIVE",
            build_started_ts=ts if recorder else None,
            build_finished_ts=ts if recorder else None,
        )
    )


@pytest.mark.asyncio
async def test_c3_analytics_snapshot_does_not_mask_gap(db_session):
    db = db_session
    spot = await _seed_recorder_instruments(db, "NIFTY")
    t1000 = NOW  # 10:00 IST
    await _seed_snapshot(db, spot.id, t1000, recorder=True)
    await _seed_snapshot(db, spot.id, t1000 + timedelta(minutes=5, seconds=37), recorder=False)
    await db.commit()
    missing = await _record_gap_if_any(db, underlying_name="NIFTY", bar_ts=t1000 + timedelta(minutes=6))
    await db.commit()
    # Recorder missed 10:01-10:05 (5 minutes); the 10:05:37 analytics
    # snapshot must not hide them (audit repro scenario).
    assert missing == 5
    gap = await db.scalar(select(RecordingGap))
    assert gap is not None
    assert gap.missing_minutes == 5
    from app.core.time_utils import to_utc

    assert to_utc(gap.gap_start_ts) == t1000 + timedelta(minutes=1)


@pytest.mark.asyncio
async def test_c3_health_ignores_analytics_only_snapshots(db_session):
    db = db_session
    spot = await _seed_recorder_instruments(db, "NIFTY")
    await _seed_snapshot(db, spot.id, NOW - timedelta(seconds=30), recorder=False)
    await db.commit()
    health = await get_recorder_health(db, now_utc=NOW)
    assert health["stalled"] is True
    assert health["last_snapshot_age_seconds"] is None
    nifty = next(u for u in health["underlyings"] if u["underlying_name"] == "NIFTY")
    assert nifty["recorded_minutes_today"] == 0
    assert nifty["completeness_pct"] == 0.0


@pytest.mark.asyncio
async def test_c3_trailing_gap_recorded_at_close(db_session):
    db = db_session
    spot = await _seed_recorder_instruments(db, "NIFTY")
    open_ts = datetime(2026, 12, 21, 9, 15, tzinfo=IST).astimezone(UTC)
    await _seed_snapshot(db, spot.id, open_ts, recorder=True)
    await _seed_snapshot(db, spot.id, NOW, recorder=True)  # last bar 10:00
    await db.commit()
    missing = await _record_trailing_gap_if_any(db, underlying_name="NIFTY", session_date=date(2026, 12, 21))
    await db.commit()
    assert missing == 329  # 10:01..15:29 inclusive
    gap = await db.scalar(select(RecordingGap))
    assert gap is not None and gap.reason == "SESSION_END_TRAILING"


# --------------------------------------------------------------------------
# H1 — missing exchange timestamps are never fabricated as now
# --------------------------------------------------------------------------


def test_h1_missing_exchange_timestamp_is_stale_sentinel():
    assert AngelOneAdapter._parse_exchange_timestamp({}) is None
    assert AngelOneAdapter._parse_exchange_timestamp({"exchFeedTime": "garbage"}) is None
    quote = AngelOneAdapter._parse_quote_item("NFO", "T1", "NIFTY24500CE", {"ltp": "100"})
    assert quote.quote_ts_utc == UNKNOWN_EXCHANGE_TS
    assert quote.provenance == DataProvenance.STALE
    quality = validate_quote_quality(quote, now_utc=NOW)
    assert quality.is_fresh is False
    assert quality.is_valid is False
    assert "UNKNOWN_EXCHANGE_TIMESTAMP" in quality.warnings
    assert quality.provenance == DataProvenance.STALE


def test_h1_microsecond_epoch_parses():
    parsed = AngelOneAdapter._parse_exchange_timestamp({"exchange_timestamp": 1766296800000000})
    assert parsed is not None and parsed.year == 2025


def test_h1_tick_without_exchange_ts_is_dropped():
    tick = normalize_smartapi_tick({"exchange_type": 2, "token": "T1", "last_traded_price": 10000})
    assert tick.exchange_ts_utc is None
    assert DuplicateTickFilter().accept(tick) is False
    assert TickCandleAggregator().ingest(tick) is None


# --------------------------------------------------------------------------
# H2/H3 — IV honesty, Greeks availability, forward quality
# --------------------------------------------------------------------------


def _raw_chain(*, atm_two_sided: bool = True, corrupt: bool = True) -> dict[str, Any]:
    as_of = datetime(2026, 12, 21, 4, 0, tzinfo=UTC)
    t = time_to_expiry_years(EXP2, as_of_utc=as_of)

    def px(k: int, ot: str) -> float:
        p, *_ = bsm_price_and_greeks(spot=24500, strike=k, t_years=t, volatility=0.14, option_type=ot)
        return round(p, 2)

    def leg(k: int, ot: str) -> dict[str, Any]:
        p = px(k, ot)
        return {
            "trading_symbol": f"NIFTY{k}{ot}", "lot_size": 65, "ltp": Decimal(str(p)),
            "prev_close": Decimal("100"), "bid_price": Decimal(str(round(p - 0.5, 2))),
            "ask_price": Decimal(str(round(p + 0.5, 2))), "bid_qty": 650, "ask_qty": 325,
            "spread_pct": Decimal("0.5"), "volume": 1000, "open_interest": 50000,
            "quote_ts_utc": as_of, "provenance": "LIVE", "warnings": [],
        }

    strikes = []
    for k in (24300, 24400, 24500, 24600, 24700):
        strikes.append({"strike_price": Decimal(k), "CE": leg(k, "CE"), "PE": leg(k, "PE")})
    if corrupt:
        strikes[1]["CE"]["bid_price"] = None  # LTP-only leg
        strikes[1]["CE"]["ask_price"] = None
        strikes[3]["PE"]["bid_price"] = Decimal("0")  # zero two-sided quote
        strikes[3]["PE"]["ask_price"] = Decimal("0")
    if not atm_two_sided:
        strikes[2]["CE"]["bid_price"] = None
        strikes[2]["CE"]["ask_price"] = None
    return {
        "underlying_name": "NIFTY", "expiry_date": EXP2, "available_expiries": [EXP2],
        "spot_price": Decimal("24500"), "atm_strike": Decimal("24500"),
        "pcr_oi": Decimal("1.0"), "pcr_volume": Decimal("1.0"),
        "snapshot_ts_utc": as_of, "provenance": "LIVE", "strikes": strikes,
    }


def test_h2_no_two_sided_quote_means_no_greeks():
    enriched = enrich_option_chain(_raw_chain())
    by_strike = {r["strike_price"]: r for r in enriched["strikes"]}
    ltp_only = by_strike["24400"]["CE"]
    assert ltp_only["iv_status"] == "NO_TWO_SIDED_QUOTE"
    assert ltp_only["iv"] is None and ltp_only["delta"] is None and ltp_only["gamma"] is None
    assert ltp_only["gex"] is None
    zero_quote = by_strike["24600"]["PE"]
    assert zero_quote["iv_status"] == "NO_TWO_SIDED_QUOTE"
    assert zero_quote["delta"] is None
    valid = by_strike["24500"]["CE"]
    assert valid["iv_status"] == "VALID"
    assert valid["iv"] is not None and valid["delta"] is not None
    assert enriched["greeks_excluded_legs"] == 2


def test_h3_forward_requires_two_sided_atm():
    enriched = enrich_option_chain(_raw_chain(atm_two_sided=False, corrupt=False))
    assert enriched["synthetic_forward_price"] is None
    assert enriched["forward_source"] == "UNAVAILABLE_NO_TWO_SIDED_ATM"
    ok = enrich_option_chain(_raw_chain(corrupt=False))
    assert ok["forward_source"] == "PARITY_TWO_SIDED"
    assert ok["synthetic_forward_price"] is not None


def test_h3_synthetic_forward_deviation_and_carry_shrink():
    assert compute_synthetic_forward(spot=24500, strike=24500, call_price=5000, put_price=100, t_years=7 / 365) is None
    # Hand-computed: q_raw = 0.068 - ln(1.001)*365 = -0.2968 at T=1d;
    # cap shrinks to 0.25 * (1/7) = 0.0357.
    q = implied_carry_yield(spot=24500, forward=24500 * 1.001, t_years=1 / 365)
    assert q == pytest.approx(-0.25 / 7, abs=1e-9)
    q30 = implied_carry_yield(spot=24500, forward=24500 * 1.001, t_years=30 / 365)
    assert q30 == pytest.approx(0.068 - 0.0009995 * 365 / 30, abs=1e-3)


@pytest.mark.asyncio
async def test_h2_recorder_persists_iv_status_and_null_greeks(db_session, monkeypatch):
    db = db_session
    _FakeAnalyticsC2.spots = {"NIFTY": await _seed_recorder_instruments(db, "NIFTY")}
    _FakeAnalyticsC2.fail = set()
    monkeypatch.setattr(recorder_mod, "AnalyticsService", _FakeAnalyticsC2)

    async def _chain_with_bad_leg(
        self: Any, db_: Any, underlying: str, expiry_date: Any = None, **kw: Any
    ) -> dict[str, Any]:
        chain = _rec_chain(underlying)
        # Smuggled fallback Greeks: gamma present but iv_status non-VALID.
        chain["strikes"][0]["CE"].update({"iv": None, "iv_status": "NO_TWO_SIDED_QUOTE", "gamma": "0.0099"})
        return chain

    monkeypatch.setattr(_FakeAnalyticsC2, "get_enriched_option_chain", _chain_with_bad_leg)
    await record_market_history_snapshot(
        db, broker=object(), underlyings=("NIFTY",), now_override_utc=NOW, acquire_lease=False
    )
    rows = (await db.scalars(select(GreeksSnapshot))).all()
    by_status = {r.iv_status for r in rows}
    assert "NO_TWO_SIDED_QUOTE" in by_status
    bad = next(r for r in rows if r.iv_status == "NO_TWO_SIDED_QUOTE")
    assert bad.delta is None and bad.gamma is None and bad.implied_volatility is None
    good = next(r for r in rows if r.iv_status == "VALID")
    assert good.delta is not None
    assert good.pricing_model == "BSM_FORWARD_ADJUSTED"
    bad_bar = await db.scalar(
        select(OptionContractHistory).where(
            OptionContractHistory.strike_price == Decimal("24400"),
            OptionContractHistory.option_type == "CE",
        )
    )
    assert bad_bar is not None and bad_bar.implied_volatility is None


# --------------------------------------------------------------------------
# H4 — GEX units, flip honesty (hand-computed)
# --------------------------------------------------------------------------


def test_h4_gex_v2_lot_size_hand_computed():
    # S=24500: S^2 * 0.01 / 1e7 = 0.60025. gamma .001 * OI 10000 * lot 65
    # * 0.60025 = 390.1625 crore.
    chain = {
        "spot_price": "24500", "expiry_date": "2026-12-22", "atm_strike": "24500",
        "strikes": [
            {
                "strike_price": "24500",
                "CE": {"gamma": "0.001", "open_interest": 10000, "lot_size": 65, "iv": "14.0", "iv_status": "VALID"},
                "PE": {"gamma": "0.001", "open_interest": 10000, "lot_size": 65, "iv": "14.0", "iv_status": "VALID"},
            }
        ],
    }
    g = compute_gex_v2_profile(chain)
    assert g["strike_profile"][0]["call_gex_cr"] == pytest.approx(390.1625, abs=1e-4)
    assert g["strike_profile"][0]["put_gex_cr"] == pytest.approx(-390.1625, abs=1e-4)
    assert g["total_net_gex_cr"] == pytest.approx(0.0, abs=1e-6)


def test_h4_zero_oi_chain_has_no_flip():
    leg = {"gamma": "0.001", "open_interest": 0, "lot_size": 65, "iv": "14.0", "iv_status": "VALID"}
    chain = {
        "spot_price": "24500", "expiry_date": "2026-12-22",
        "strikes": [
            {"strike_price": "24400", "CE": dict(leg), "PE": dict(leg)},
            {"strike_price": "24600", "CE": dict(leg), "PE": dict(leg)},
        ],
    }
    g = compute_gex_v2_profile(chain)
    assert g["gamma_flip_level"] is None
    assert g["dealer_regime"] == "NO_POSITIONING"
    assert g["intraday_bias_signal"] == "UNAVAILABLE"


def test_h4_swept_flip_brackets_sign_change():
    def leg(oi: int) -> dict[str, Any]:
        return {"gamma": "0.001", "open_interest": oi, "lot_size": 65, "iv": "14.0", "iv_status": "VALID"}

    chain = {
        "spot_price": "24500", "expiry_date": "2026-12-29",
        "strikes": [
            {"strike_price": "24000", "CE": leg(1000), "PE": leg(200000)},
            {"strike_price": "24500", "CE": leg(50000), "PE": leg(50000)},
            {"strike_price": "25000", "CE": leg(200000), "PE": leg(1000)},
        ],
    }
    g = compute_gex_v2_profile(chain)
    assert g["flip_method"] == "SPOT_SWEPT_CUMULATIVE_GAMMA"
    profile = {p["spot"]: p["gex_cr"] for p in g["cumulative_gamma_profile"]}
    assert profile["24000.0"] < 0 < profile["24500.0"]
    assert 24000 < float(g["gamma_flip_level"]) < 24500


def test_h4_analyzer_and_v2_units_agree():
    enriched = enrich_option_chain(_raw_chain(corrupt=False))
    analyzer_cr = float(enriched["total_net_gex"]) / 1e7
    v2_cr = float(enriched["gex_v2"]["total_net_gex_cr"])
    assert analyzer_cr == pytest.approx(v2_cr, rel=0.02)


# --------------------------------------------------------------------------
# H5 — SVI arbitrage / RMSE gates
# --------------------------------------------------------------------------


def test_h5_durrleman_g_hand_computed():
    import numpy as np

    # a=0.01 b=0.1 rho=0 m=0 sigma=0.1, k=0: w=0.02, w'=0, w''=1.0
    # g = (1-0)^2 - 0 + 1.0/2 = 1.5
    g = durrleman_g(np.array([0.0]), a=0.01, b=0.1, rho=0.0, m=0.0, sigma=0.1)
    assert float(g[0]) == pytest.approx(1.5, abs=1e-9)


def test_h5_flat_5pct_1d_never_fit_ok_with_arbitrage():
    pairs = [(Decimal(str(k)), 5.0) for k in range(24000, 25100, 100)]
    r = fit_svi_surface(pairs, forward_price=24500.0, t_years=1 / 365, expiry_label="x")
    if r.fit_ok:
        assert r.durrleman_min_g is not None and r.durrleman_min_g >= 0
        assert r.rmse_iv_pct <= 1.5


def test_h5_arbitrageable_and_noisy_surfaces_rejected():
    ivs = [25, 8, 22, 9, 14, 9, 23, 8, 26]
    noisy = [(Decimal(str(k)), float(iv)) for k, iv in zip(range(24100, 25000, 100), ivs, strict=True)]
    r = fit_svi_surface(noisy, forward_price=24500.0, t_years=2 / 365, expiry_label="x")
    assert r.fit_ok is False
    assert r.fit_reject_reason in {"DURRLEMAN_BUTTERFLY_ARBITRAGE", "RMSE_EXCEEDED", "NEGATIVE_TOTAL_VARIANCE"}
    spike = [(Decimal(str(k)), 30.0 if k == 24500 else 5.0) for k in range(24000, 25100, 100)]
    r2 = fit_svi_surface(spike, forward_price=24500.0, t_years=1 / 365, expiry_label="x")
    assert r2.fit_ok is False
    # Rejected fits fall back to raw IVs, never clamped model IVs.
    assert r2.surface_iv_by_strike[Decimal("24500")] == pytest.approx(30.0)


def test_h5_clean_smile_still_fits():
    pairs = [(Decimal(str(k)), 14.0 + 40 * abs(k - 24500) / 24500) for k in range(23800, 25300, 100)]
    r = fit_svi_surface(pairs, forward_price=24500.0, t_years=14 / 365, expiry_label="x")
    assert r.fit_ok is True
    assert r.rmse_iv_pct <= 1.5


# --------------------------------------------------------------------------
# H6/M11 — intraday proxies scoped to front expiry, honest basis
# --------------------------------------------------------------------------


def _proxy_snapshot(
    spot_id: Any, ts: datetime, exp: date, *, spot: str, ce_oi: int, pe_oi: int, fwd: str | None
) -> OptionChainSnapshot:
    strikes = []
    for k in (24400, 24500, 24600):
        strikes.append(
            {
                "strike_price": str(k),
                "CE": {"open_interest": ce_oi},
                "PE": {"open_interest": pe_oi},
            }
        )
    payload: dict[str, Any] = {"strikes": strikes}
    if fwd is not None:
        payload["synthetic_forward_price"] = fwd
        payload["forward_source"] = "PARITY_TWO_SIDED"
    return OptionChainSnapshot(
        snapshot_ts=ts, underlying_instrument_id=spot_id, underlying_name="NIFTY",
        expiry_date=exp, spot_price=Decimal(spot), atm_strike=Decimal("24500"),
        chain_payload=payload, provenance="LIVE", build_started_ts=ts, build_finished_ts=ts,
    )


@pytest.mark.asyncio
async def test_h6_proxies_use_front_expiry_only(db_session):
    db = db_session
    spot = await _seed_recorder_instruments(db, "NIFTY")
    # IST-aware seed timestamps mirror the existing proxy tests (SQLite
    # stores them verbatim; the session filter compares in IST terms).
    t_open = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    t_late = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    # Front expiry: ATM-band OI 3000 -> 4500 (+1500), spot up.
    db.add(_proxy_snapshot(spot.id, t_open, EXP1, spot="24500", ce_oi=500, pe_oi=500, fwd="24510"))
    db.add(_proxy_snapshot(spot.id, t_late, EXP1, spot="24560", ce_oi=750, pe_oi=750, fwd="24572"))
    # Next expiry at the same minutes with huge constant OI: must not leak in.
    db.add(_proxy_snapshot(spot.id, t_open, EXP2, spot="24500", ce_oi=99999, pe_oi=99999, fwd="24510"))
    db.add(_proxy_snapshot(spot.id, t_late, EXP2, spot="24560", ce_oi=99999, pe_oi=99999, fwd="24572"))
    await db.commit()
    out = await compute_intraday_institutional_proxies(db, underlying_name="NIFTY", now_utc=NOW)
    assert out["status"] == "AVAILABLE"
    assert out["expiry_date"] == EXP1.isoformat()
    assert out["atm_band_oi_change"] == 1500
    assert out["oi_buildup"] == "LONG_BUILDUP"
    assert out["futures_basis_pts"] == pytest.approx(12.0)


@pytest.mark.asyncio
async def test_m11_basis_none_when_forward_not_measured(db_session):
    db = db_session
    spot = await _seed_recorder_instruments(db, "NIFTY")
    t_open = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    t_late = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    db.add(_proxy_snapshot(spot.id, t_open, EXP1, spot="24500", ce_oi=500, pe_oi=500, fwd=None))
    db.add(_proxy_snapshot(spot.id, t_late, EXP1, spot="24560", ce_oi=750, pe_oi=750, fwd=None))
    await db.commit()
    out = await compute_intraday_institutional_proxies(db, underlying_name="NIFTY", now_utc=NOW)
    assert out["status"] == "AVAILABLE"
    assert out["futures_basis_pts"] is None


# --------------------------------------------------------------------------
# H8/M3/M4 — chain builder honesty
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m3_pcr_and_max_pain_full_chain(db_session):
    db = db_session
    broker = _StubBroker()
    strikes = list(range(23000, 26050, 50))  # 61 strikes, window keeps 35
    await _seed_chain_master(db, broker, strikes=strikes)
    for k in strikes:
        broker.quotes[("NFO", f"T{k}PE")].open_interest = 1000
        broker.quotes[("NFO", f"T{k}CE")].open_interest = 100
    broker.quotes[("NFO", "T26000CE")].open_interest = 10_000_000
    svc = MarketDataService(broker)  # type: ignore[arg-type]
    raw = await svc.get_option_chain_raw(db, "NIFTY")
    assert raw["pcr_oi_scope"] == "FULL_CHAIN"
    # Hand-computed: PE OI 61*1000=61000; CE OI 60*100 + 10,000,000.
    assert raw["pcr_oi"] == (Decimal(61000) / Decimal(10006000)).quantize(Decimal("0.0001"))
    # Hand-computed max pain: payout(settle) minimized at 25750
    # (CE payout 100*50*(1+..+55)=7.70M + PE payout 1000*50*(1+..+5)=0.75M
    # = 8.45M, vs 9.125M at 25500 and 9.15M at 26000), outside the quoted
    # ±17-strike window (max 25350).
    assert raw["max_pain_strike"] == Decimal("25750")
    assert raw["max_pain_scope"] == "FULL_CHAIN"
    assert len(raw["strikes"]) == 35


@pytest.mark.asyncio
async def test_h8_zero_ltp_leg_dropped(db_session):
    db = db_session
    broker = _StubBroker()
    await _seed_chain_master(db, broker, strikes=[24400, 24500, 24600])
    broker.quotes[("NFO", "T24500CE")].ltp = Decimal("0")
    svc = MarketDataService(broker)  # type: ignore[arg-type]
    raw = await svc.get_option_chain_raw(db, "NIFTY")
    atm = next(s for s in raw["strikes"] if s["strike_price"] == Decimal("24500"))
    assert atm["CE"] is None
    assert atm["PE"] is not None
    assert raw["dropped_nonpositive_ltp_legs"] == 1


@pytest.mark.asyncio
async def test_m4_stale_spot_downgrades_chain(db_session):
    db = db_session
    broker = _StubBroker()
    await _seed_chain_master(
        db, broker, strikes=[24400, 24500, 24600], spot_ts=datetime.now(UTC) - timedelta(minutes=10)
    )
    svc = MarketDataService(broker)  # type: ignore[arg-type]
    raw = await svc.get_option_chain_raw(db, "NIFTY")
    assert raw["provenance"] == "STALE"


@pytest.mark.asyncio
async def test_m4_stale_legs_downgrade_chain(db_session):
    db = db_session
    broker = _StubBroker()
    await _seed_chain_master(db, broker, strikes=[24400, 24500, 24600])
    for key, q in broker.quotes.items():
        if key[0] == "NFO":
            q.quote_ts_utc = datetime.now(UTC) - timedelta(minutes=5)
    svc = MarketDataService(broker)  # type: ignore[arg-type]
    raw = await svc.get_option_chain_raw(db, "NIFTY")
    assert raw["provenance"] == "STALE"


# --------------------------------------------------------------------------
# M5 — FII/DII parsing honesty
# --------------------------------------------------------------------------


def test_m5_cash_payload_requires_both_categories_same_date():
    dii_only = [{"category": "DII", "date": "19-Dec-2026", "netValue": "1,000.50"}]
    assert _parse_nse_cash_payload(dii_only, today_ist=date(2026, 12, 19)) is None
    mismatched = [
        {"category": "FII/FPI", "date": "19-Dec-2026", "netValue": "-500.25"},
        {"category": "DII", "date": "18-Dec-2026", "netValue": "700.00"},
    ]
    assert _parse_nse_cash_payload(mismatched, today_ist=date(2026, 12, 19)) is None
    ok = [
        {"category": "FII/FPI", "date": "19-Dec-2026", "netValue": "-1,500.25"},
        {"category": "DII", "date": "19-Dec-2026", "netValue": "2,000.00"},
    ]
    parsed = _parse_nse_cash_payload(ok, today_ist=date(2026, 12, 19))
    assert parsed is not None
    assert parsed["fii_net_cash_inr"] == Decimal("-1500.25")
    assert parsed["dii_net_cash_inr"] == Decimal("2000.00")


def test_m5_participant_oi_missing_column_fails_and_commas_parse():
    header = (
        "Client Type,Future Index Long,Future Index Short,Option Index Call Long,"
        "Option Index Call Short,Option Index Put Long,Option Index Put Short"
    )
    good = header + "\nFII,\"1,50,000\",\"1,00,000\",200000,150000,180000,120000\n"
    parsed = _parse_nse_participant_oi_csv(good)
    assert parsed is not None
    assert parsed["fii_idx_fut_net_contracts"] == 50000
    assert parsed["fii_idx_opt_net_bullish_contracts"] == (200000 - 150000) - (180000 - 120000)
    missing_col = "Client Type,Future Index Long,Future Index Short\nFII,100,50\n"
    assert _parse_nse_participant_oi_csv(missing_col) is None
    blank_val = header + "\nFII,100,50,,150000,180000,120000\n"
    assert _parse_nse_participant_oi_csv(blank_val) is None


# --------------------------------------------------------------------------
# M7 — session close handling
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m7_recorder_skips_after_close(db_session, monkeypatch):
    _FakeAnalyticsC2.spots = {"NIFTY": await _seed_recorder_instruments(db_session, "NIFTY")}
    _FakeAnalyticsC2.fail = set()
    monkeypatch.setattr(recorder_mod, "AnalyticsService", _FakeAnalyticsC2)
    after_close = datetime(2026, 12, 21, 15, 31, tzinfo=IST).astimezone(UTC)
    out = await record_market_history_snapshot(
        db_session, broker=object(), underlyings=("NIFTY",), now_override_utc=after_close, acquire_lease=False
    )
    assert out["status"] == "skipped_after_close"
    assert out["recorded_underlyings"] == []


@pytest.mark.asyncio
async def test_m7_completeness_capped_at_100(db_session):
    db = db_session
    spot = await _seed_recorder_instruments(db, "NIFTY")
    open_ts = datetime(2026, 12, 21, 9, 15, tzinfo=IST).astimezone(UTC)
    for i in range(375):
        await _seed_snapshot(db, spot.id, open_ts + timedelta(minutes=i), recorder=True)
    # Post-close rows must not inflate completeness beyond 100%.
    await _seed_snapshot(db, spot.id, open_ts + timedelta(minutes=375), recorder=True)
    await _seed_snapshot(db, spot.id, open_ts + timedelta(minutes=376), recorder=True)
    await db.commit()
    close_now = datetime(2026, 12, 21, 15, 45, tzinfo=IST).astimezone(UTC)
    health = await get_recorder_health(db, now_utc=close_now)
    nifty = next(u for u in health["underlyings"] if u["underlying_name"] == "NIFTY")
    assert nifty["recorded_minutes_today"] == 375
    assert nifty["completeness_pct"] == 100.0
    assert health["stalled"] is False  # post-close buffer is not a stall


# --------------------------------------------------------------------------
# M9 — 25-delta IV reads the analyzer's iv key
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m9_volatility_25d_iv_populated(db_session):
    from app.analytics.service import AnalyticsService

    db = db_session
    spot = await _seed_recorder_instruments(db, "NIFTY")
    enriched = enrich_option_chain(_raw_chain(corrupt=False))
    svc = AnalyticsService(_StubBroker())  # type: ignore[arg-type]
    out = await svc.get_volatility(
        db, "NIFTY", preloaded_daily_candles=(spot, []), preloaded_chain=enriched
    )
    assert out["call_25d_iv_pct"] is not None
    assert out["put_25d_iv_pct"] is not None


# --------------------------------------------------------------------------
# M12 — recorder slice centred on ATM strike
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m12_recorder_slice_centres_on_atm(db_session, monkeypatch):
    db = db_session
    spot = Instrument(
        exchange="NSE", token="SPOTN", trading_symbol="NIFTY", underlying_name="NIFTY",
        instrument_type="INDEX", lot_size=65,
    )
    db.add(spot)
    strikes = list(range(24000, 24900, 100))  # 24000..24800, ATM 24700 (idx 7 of 9)
    for strike in strikes:
        for opt in ("CE", "PE"):
            db.add(
                Instrument(
                    exchange="NFO", token=f"N{strike}{opt}", trading_symbol=f"NIFTY{strike}{opt}",
                    underlying_name="NIFTY", instrument_type="OPTIDX", option_type=opt,
                    expiry_date=EXP1, strike_price=Decimal(strike), lot_size=65,
                )
            )
    await db.commit()

    class _Fake:
        def __init__(self, broker: Any) -> None:
            class _Svc:
                async def get_instrument(self, db_: Any, underlying: str) -> Instrument:
                    return spot

            self.market_svc = _Svc()

        async def get_enriched_option_chain(
            self, db_: Any, underlying: str, expiry_date: Any = None, **kw: Any
        ) -> dict[str, Any]:
            rows = []
            for strike in strikes:
                rows.append(
                    {
                        "strike_price": str(strike),
                        "CE": _rec_leg(f"NIFTY{strike}CE", open_interest=0, volume=0),
                        "PE": _rec_leg(f"NIFTY{strike}PE", open_interest=0, volume=0),
                    }
                )
            return {
                "underlying_name": "NIFTY", "expiry_date": EXP1.isoformat(), "spot_price": "24680.00",
                "atm_strike": "24700", "pcr_oi": "1.0", "pcr_volume": "1.0", "atm_iv": "13.0",
                "available_expiries": [EXP1.isoformat()], "provenance": "LIVE", "strikes": rows,
            }

        async def get_volatility(self, db_: Any, underlying: str, preloaded_chain: Any = None) -> dict[str, Any]:
            return {}

    monkeypatch.setattr(recorder_mod, "AnalyticsService", _Fake)
    await record_market_history_snapshot(
        db, broker=object(), underlyings=("NIFTY",), strike_radius=2,
        now_override_utc=NOW, acquire_lease=False,
    )
    bar_strikes = {
        Decimal(str(s))
        for s in (await db.scalars(select(OptionContractHistory.strike_price).distinct())).all()
    }
    # ATM idx 7 radius 2 -> 24500..24800; median-centred would be 24300..24600.
    assert bar_strikes == {Decimal("24500"), Decimal("24600"), Decimal("24700"), Decimal("24800")}


# --------------------------------------------------------------------------
# M13 — IV solver half-tick tolerance
# --------------------------------------------------------------------------


def test_m13_solver_half_tick_tolerance():
    import math

    lower = 24500 - 24000 * math.exp(-0.068 * 7 / 365)  # discounted intrinsic, q=0
    iv, status = solve_implied_volatility(
        market_price=lower - 0.02, spot=24500, strike=24000, t_years=7 / 365, option_type="CE"
    )
    assert status == "VALID"
    assert iv == pytest.approx(1e-4)
    iv2, status2 = solve_implied_volatility(
        market_price=lower - 0.10, spot=24500, strike=24000, t_years=7 / 365, option_type="CE"
    )
    assert iv2 is None and status2 == "BELOW_NO_ARBITRAGE_BOUND"


@pytest.mark.asyncio
async def test_get_option_chain_raw_max_quote_strikes_shrinks_quotes(db_session):
    db = db_session
    broker = _StubBroker()
    strikes = list(range(24000, 25500, 100))  # 15 strikes = 30 contracts
    await _seed_chain_master(db, broker, strikes=strikes)

    orig_batch = broker.get_quotes_batch
    quoted_tokens: list[str] = []

    async def _counting_batch(items: list[tuple[str, str, str]]):
        quoted_tokens.extend(tok for _, tok, _ in items)
        return await orig_batch(items)

    broker.get_quotes_batch = _counting_batch  # type: ignore[method-assign]
    svc = MarketDataService(broker)  # type: ignore[arg-type]
    raw = await svc.get_option_chain_raw(db, "NIFTY", max_quote_strikes=5)
    assert len(raw["strikes"]) == 5
    # 1 spot quote + 5*2 option legs = 11 quotes instead of 31
    assert len(quoted_tokens) == 11


@pytest.mark.asyncio
async def test_fetch_quotes_map_refreshes_pre_cached_quotes_after_slow_batch(db_session):
    """Pre-cached ATM WS quotes captured before a slow REST batch must refresh afterward."""
    db = db_session
    broker = _StubBroker()
    broker.adapter_name = "angel_one"  # type: ignore[misc]
    strikes = [24400, 24500, 24600]
    await _seed_chain_master(db, broker, strikes=strikes)

    now = datetime.now(UTC)
    atm_tokens = {"T24500CE", "T24500PE"}
    for tok in atm_tokens:
        await shared_cache.set_json(
            f"quote:{tok}",
            {
                "exchange": "NFO",
                "ltp": "120.00",
                "bid_price": "119.50",
                "ask_price": "120.50",
                "bid_qty": 100,
                "ask_qty": 100,
                "volume": 5000,
                "open_interest": 10000,
                # Cached timestamp is valid at t=0 (< 4s? wait: older if we advance, or simulate newer push)
                "quote_ts_utc": (now - timedelta(seconds=2)).isoformat(),
                "provenance": "LIVE",
            },
            ttl_seconds=10,
        )

    orig_batch = broker.get_quotes_batch

    async def _slow_batch_with_ws_update(items: list[tuple[str, str, str]]):
        # Verify ATM pre-cached tokens were skipped from initial REST batch
        req_toks = {tok for _, tok, _ in items}
        assert not (req_toks & atm_tokens)
        # Simulate live_streamer pushing fresh ticks while REST batch runs
        fresh_ts = datetime.now(UTC).isoformat()
        for tok in atm_tokens:
            await shared_cache.set_json(
                f"quote:{tok}",
                {
                    "exchange": "NFO",
                    "ltp": "121.00",
                    "bid_price": "120.50",
                    "ask_price": "121.50",
                    "bid_qty": 100,
                    "ask_qty": 100,
                    "volume": 5100,
                    "open_interest": 10000,
                    "quote_ts_utc": fresh_ts,
                    "provenance": "LIVE",
                },
                ttl_seconds=10,
            )
        return await orig_batch(items)

    broker.get_quotes_batch = _slow_batch_with_ws_update  # type: ignore[method-assign]
    insts = (
        await db.scalars(
            select(Instrument).where(Instrument.underlying_name == "NIFTY", Instrument.instrument_type == "OPTIDX")
        )
    ).all()
    try:
        svc = MarketDataService(broker)  # type: ignore[arg-type]
        qmap = await svc._fetch_quotes_map(list(insts))
        for tok in atm_tokens:
            assert qmap[("NFO", tok)].ltp == Decimal("121.00")
            assert qmap[("NFO", tok)].provenance == DataProvenance.LIVE
    finally:
        for tok in [*atm_tokens, "T24400CE", "T24400PE", "T24600CE", "T24600PE", "99926000"]:
            await shared_cache.delete(f"quote:{tok}")


@pytest.mark.asyncio
async def test_get_option_chain_raw_window_fetched_after_outer_and_trimmed_spread(db_session):
    """Outer OI fetches happen before window quotes, and isolated deep-wing lag does not mark active chain STALE."""
    db = db_session
    broker = _StubBroker()
    strikes = list(range(23500, 25600, 50))  # 42 strikes -> 7 outer + 35 window
    await _seed_chain_master(db, broker, strikes=strikes)

    # 1) Confirm outer contracts are queried before window contracts, and isolated
    # zero-volume deep wing timestamp (e.g. 5 min old) stays LIVE while half-stale triggers STALE.
    batch_order: list[list[str]] = []
    orig_batch = broker.get_quotes_batch

    async def _recording_batch(items: list[tuple[str, str, str]]):
        batch_order.append([tok for _, tok, _ in items])
        return await orig_batch(items)

    broker.get_quotes_batch = _recording_batch  # type: ignore[method-assign]
    now = datetime.now(UTC)
    # Mark two far-wing legs (23700) 5 minutes old to emulate illiquid OPTSTK quotes
    broker.quotes[("NFO", "T23700CE")].quote_ts_utc = now - timedelta(minutes=5)
    broker.quotes[("NFO", "T23700PE")].quote_ts_utc = now - timedelta(minutes=5)

    svc = MarketDataService(broker)  # type: ignore[arg-type]
    raw = await svc.get_option_chain_raw(db, "NIFTY")
    assert raw["pcr_oi_scope"] == "FULL_CHAIN"
    assert raw["provenance"] == "LIVE"
    assert len(batch_order) >= 3  # spot, outer, window
    assert any("T23500CE" in b for b in batch_order[1:-1])
    assert "T24500CE" in batch_order[-1]

    # Torn/split fetch (>20% of window legs lagged by >90s) must still flip to STALE
    for k in strikes[7:20]:
        broker.quotes[("NFO", f"T{k}CE")].quote_ts_utc = now - timedelta(minutes=3)
    raw_split = await svc.get_option_chain_raw(db, "NIFTY")
    assert raw_split["provenance"] == "STALE"


@pytest.mark.asyncio
async def test_analytics_never_caches_stale_chain(db_session):
    """STALE chains must not be cached for 20s so Retry generation can recover immediately."""
    db = db_session
    broker = _StubBroker()
    strikes = [24400, 24500, 24600]
    await _seed_chain_master(db, broker, strikes=strikes, spot_ts=datetime.now(UTC) - timedelta(minutes=5))
    cache_key = "chain:NIFTY:nearest:0"
    await shared_cache.delete(cache_key)
    try:
        analytics = AnalyticsService(broker)  # type: ignore[arg-type]
        stale_chain = await analytics.get_enriched_option_chain(db, "NIFTY", include_term_structure=False)
        assert stale_chain["provenance"] == "STALE"
        assert await shared_cache.get_json(cache_key) is None

        # Broker recovers -> immediate retry sees LIVE without waiting 20s for cache expiry
        broker.quotes[("NSE", "99926000")].quote_ts_utc = datetime.now(UTC)
        live_chain = await analytics.get_enriched_option_chain(db, "NIFTY", include_term_structure=False)
        assert live_chain["provenance"] == "LIVE"
    finally:
        await shared_cache.delete(cache_key)


@pytest.mark.asyncio
async def test_best_effort_sqlite_write_isolation_prevents_missing_greenlet(db_session):
    """Best-effort telemetry failures must never roll back or expire caller ORM instances."""
    from sqlalchemy import text

    from app.core.locks import run_best_effort_sqlite_write
    from app.models.market import Instrument
    from app.strategies.registry import sync_strategy_catalog

    db = db_session
    versions = await sync_strategy_catalog(db)
    inst = Instrument(
        exchange="NSE",
        token="99926099",
        trading_symbol="NIFTY-ISO-TEST",
        underlying_name="NIFTY",
        instrument_type="INDEX",
        lot_size=65,
        tick_size=Decimal("0.05"),
        is_active=True,
    )
    db.add(inst)
    await db.commit()

    async def _failing_write(_wdb):
        raise RuntimeError("(sqlite3.OperationalError) database is locked")

    # 1. Clean caller session uses isolated AsyncSession so failure never expires loaded ORM rows
    saved = await run_best_effort_sqlite_write(db, _failing_write)
    assert saved is False
    ver = versions["LONG_CALL_MOMENTUM"]
    assert ver.lifecycle_mode in {"LIVE_ELIGIBLE", "PAPER_ONLY", "PAPER", "SHADOW", "SHADOW_ONLY", "RESEARCH"}
    assert inst.trading_symbol == "NIFTY-ISO-TEST"

    # 2. Caller session with uncommitted DML uses SAVEPOINT, keeping both flushed writes and ORM state intact
    await db.execute(text("UPDATE instruments SET lot_size = 75 WHERE id = :iid"), {"iid": inst.id.hex})
    saved_nested = await run_best_effort_sqlite_write(db, _failing_write)
    assert saved_nested is False
    assert ver.lifecycle_mode in {"LIVE_ELIGIBLE", "PAPER_ONLY", "PAPER", "SHADOW", "SHADOW_ONLY", "RESEARCH"}
    assert inst.trading_symbol == "NIFTY-ISO-TEST"
    # 3. Re-entrant same-task acquire_sqlite_write_lock must never self-deadlock
    from app.core.locks import acquire_sqlite_write_lock

    async with acquire_sqlite_write_lock(db):
        async with acquire_sqlite_write_lock(db):
            assert inst.trading_symbol == "NIFTY-ISO-TEST"
    await db.rollback()


@pytest.mark.asyncio
async def test_telemetry_engine_isolated_from_main_pool(monkeypatch):
    """Telemetry engine must be a distinct small pool so it never deadlocks the main QueuePool."""
    from app.core.config import clear_runtime_overrides, get_settings
    from app.database import session as session_mod

    orig_engine = session_mod._engine
    orig_tel = session_mod._telemetry_engine
    orig_factory = session_mod._session_factory
    try:
        session_mod.reset_engine()
        settings = get_settings()
        if settings.database_url.startswith("sqlite") and ":memory:" not in settings.database_url:
            main_eng = session_mod.get_engine()
            tel_eng = session_mod.get_telemetry_engine()
            assert tel_eng is not None
            assert tel_eng is not main_eng
            assert main_eng.pool.size() == 25  # type: ignore[attr-defined]
            assert tel_eng.pool.size() == 3  # type: ignore[attr-defined]
    finally:
        session_mod._engine = orig_engine
        session_mod._telemetry_engine = orig_tel
        session_mod._session_factory = orig_factory
        clear_runtime_overrides()


@pytest.mark.asyncio
async def test_shared_rate_bucket_derates_only_in_multiprocess_mode(monkeypatch):
    """Single-process dev uses full local buckets; prod/multi-worker derates 4x without Redis."""
    from types import SimpleNamespace

    from app.brokers.angel_one import rate_limiter as rl

    async def _no_redis():
        return None

    monkeypatch.setattr(rl, "get_redis", _no_redis)
    rl.clear_shared_rate_limiters()

    import app.core.config as cfg_mod

    orig_get_settings = cfg_mod.get_settings
    try:
        # 1. Single-process dev with inprocess monitors -> no 4x derate
        monkeypatch.setattr(
            cfg_mod,
            "get_settings",
            lambda: SimpleNamespace(
                environment="development",
                inprocess_monitors_enabled=True,
                redis_url="redis://localhost:6379/0",
            ),
        )
        b_dev = rl.SharedRedisTokenBucket("test:dev_single", rate_per_second=1.0, capacity=1)
        assert await b_dev.try_acquire_wait_seconds() == 0.0
        wait_dev = await b_dev.try_acquire_wait_seconds()
        assert 0.8 <= wait_dev <= 1.1

        # 2. Multi-worker dev (inprocess_monitors_enabled=False) -> 4x derate active
        rl.clear_shared_rate_limiters()
        monkeypatch.setattr(
            cfg_mod,
            "get_settings",
            lambda: SimpleNamespace(
                environment="development",
                inprocess_monitors_enabled=False,
                redis_url="redis://localhost:6379/0",
            ),
        )
        b_multi = rl.SharedRedisTokenBucket("test:dev_multi", rate_per_second=1.0, capacity=1)
        assert await b_multi.try_acquire_wait_seconds() == 0.0
        wait_multi = await b_multi.try_acquire_wait_seconds()
        assert 3.5 <= wait_multi <= 4.1

        # 3. Production without Redis -> 4x derate active
        rl.clear_shared_rate_limiters()
        monkeypatch.setattr(
            cfg_mod,
            "get_settings",
            lambda: SimpleNamespace(
                environment="production",
                inprocess_monitors_enabled=True,
                redis_url="redis://localhost:6379/0",
            ),
        )
        b_prod = rl.SharedRedisTokenBucket("test:prod", rate_per_second=1.0, capacity=1)
        assert await b_prod.try_acquire_wait_seconds() == 0.0
        wait_prod = await b_prod.try_acquire_wait_seconds()
        assert 3.5 <= wait_prod <= 4.1
    finally:
        rl.clear_shared_rate_limiters()
        cfg_mod.get_settings = orig_get_settings
