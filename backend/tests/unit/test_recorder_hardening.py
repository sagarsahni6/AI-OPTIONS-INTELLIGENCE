"""History-recorder hardening tests (audit E1–E10, 2026-12-19)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select

from app.brokers.base import BrokerCandle
from app.core.config import DataProvenance, apply_runtime_overrides, clear_runtime_overrides
from app.core.time_utils import IST
from app.market_data import recorder as recorder_mod
from app.market_data.backfill import backfill_contract_history_gaps, backfill_historical_candles
from app.market_data.recorder import (
    check_recorder_stall,
    get_recorder_health,
    record_market_history_snapshot,
    record_tick_contract_bars,
    seconds_until_next_minute_boundary,
)
from app.market_data.storage_lifecycle import archive_old_chain_payloads, restore_archived_chain_payloads
from app.market_data.tick_store import AsyncTickBatchWriter, get_tick_writer_stats
from app.models.analytics import GreeksSnapshot
from app.models.market import (
    Instrument,
    MarketCandle,
    OptionChainSnapshot,
    OptionContractHistory,
    RecordingGap,
)
from app.models.system import NotificationEvent
from app.models.user import User

EXP1 = date(2026, 12, 22)
EXP2 = date(2026, 12, 29)
STRIKES = [24400, 24450, 24500, 24550, 24600]
# Monday 2026-12-21 10:00 IST
NOW = datetime(2026, 12, 21, 10, 0, tzinfo=IST).astimezone(UTC)


def _sym(exp: date, strike: int, opt: str) -> str:
    return f"NIFTY{exp:%y%m%d}{strike}{opt}"


def _leg(exp: date, strike: int, opt: str, **over: Any) -> dict[str, Any]:
    leg: dict[str, Any] = {
        "trading_symbol": _sym(exp, strike, opt),
        "ltp": "120.50",
        "prev_close": "118.00",
        "bid_price": "120.00",
        "ask_price": "121.00",
        "bid_qty": 650,
        "ask_qty": 325,
        "spread_pct": "0.83",
        "volume": 1000,
        "open_interest": 50000,
        "quote_ts_utc": (NOW - timedelta(seconds=3)).isoformat(),
        "provenance": "LIVE",
        "warnings": [],
        "iv": "13.25",
        "delta": "0.52",
        "gamma": "0.0011",
        "theta": "-8.40",
        "vega": "11.20",
        "rho": "2.35",
        "prob_itm": "0.51",
        "gex": "1000",
        "liquidity_score": "80",
    }
    leg.update(over)
    return leg


def _chain(exp: date, *, provenance: str = "LIVE", leg_over: dict[str, Any] | None = None) -> dict[str, Any]:
    strikes = []
    for strike in STRIKES:
        strikes.append(
            {
                "strike_price": str(strike),
                "CE": _leg(exp, strike, "CE", **(leg_over or {})),
                "PE": _leg(exp, strike, "PE", **(leg_over or {})),
            }
        )
    return {
        "underlying_name": "NIFTY",
        "expiry_date": exp.isoformat(),
        "spot_price": "24510.00",
        "atm_strike": "24500",
        "atm_index": 2,
        "pcr_oi": "0.9500",
        "pcr_volume": "0.9000",
        "atm_iv": "13.25",
        "next_expiry_atm_iv": "13.80",
        "iv_term_spread": "0.55",
        "iv_skew_25d": "2.10",
        "total_net_gex": "123456",
        "gamma_flip_strike": "24400",
        "oi_resistance_strike": "24600",
        "oi_support_strike": "24400",
        "oi_resistance_walls": [],
        "oi_support_walls": [],
        "wall_headroom": "90",
        "expected_move_points": "180",
        "available_expiries": [EXP1.isoformat(), EXP2.isoformat()],
        "provenance": provenance,
        "strikes": strikes,
    }


class _FakeMarketSvc:
    def __init__(self, spot: Instrument) -> None:
        self._spot = spot

    async def get_instrument(self, db: Any, underlying: str) -> Instrument:
        return self._spot


class _FakeAnalytics:
    chains: dict[str, dict[str, Any]] = {}

    def __init__(self, broker: Any) -> None:
        self.market_svc = _FakeMarketSvc(_FakeAnalytics.spot)  # type: ignore[attr-defined]

    async def get_enriched_option_chain(
        self, db: Any, underlying: str, expiry_date: date | None = None, *, include_term_structure: bool = True
    ) -> dict[str, Any]:
        key = expiry_date.isoformat() if expiry_date else EXP1.isoformat()
        return _FakeAnalytics.chains[key]

    async def get_volatility(self, db: Any, underlying: str, preloaded_chain: Any = None) -> dict[str, Any]:
        return {"iv_percentile": "55.0", "iv_hv_spread": "1.20"}


async def _seed_instruments(db: Any) -> Instrument:
    spot = Instrument(
        exchange="NSE",
        token="99926000",
        trading_symbol="NIFTY",
        underlying_name="NIFTY",
        instrument_type="INDEX",
        lot_size=65,
    )
    db.add(spot)
    for exp in (EXP1, EXP2):
        for strike in STRIKES:
            for opt in ("CE", "PE"):
                db.add(
                    Instrument(
                        exchange="NFO",
                        token=f"{exp:%y%m%d}{strike}{opt}",
                        trading_symbol=_sym(exp, strike, opt),
                        underlying_name="NIFTY",
                        instrument_type="OPTIDX",
                        option_type=opt,
                        expiry_date=exp,
                        strike_price=Decimal(strike),
                        lot_size=65,
                    )
                )
    await db.commit()
    return spot


@pytest.fixture
async def seeded(db_session, monkeypatch):
    spot = await _seed_instruments(db_session)
    _FakeAnalytics.spot = spot  # type: ignore[attr-defined]
    _FakeAnalytics.chains = {EXP1.isoformat(): _chain(EXP1), EXP2.isoformat(): _chain(EXP2)}
    monkeypatch.setattr(recorder_mod, "AnalyticsService", _FakeAnalytics)
    yield db_session, spot
    clear_runtime_overrides()


async def _record(db: Any, now: datetime = NOW) -> dict[str, Any]:
    return await record_market_history_snapshot(
        db, broker=object(), underlyings=("NIFTY",), now_override_utc=now, acquire_lease=False
    )


# ---------------------------------------------------------------- E1 / R1 / R7


@pytest.mark.asyncio
async def test_recorder_writes_real_iv_and_quote_quality(seeded):
    db, _spot = seeded
    out = await _record(db)
    assert out["contracts_saved"] > 0

    bars = (await db.scalars(select(OptionContractHistory))).all()
    assert bars
    assert all(b.implied_volatility == Decimal("13.2500") for b in bars)
    atm = next(b for b in bars if b.strike_price == Decimal("24500") and b.option_type == "CE")
    assert atm.bid_price == Decimal("120.0000")
    assert atm.bid_qty == 650
    assert atm.ask_qty == 325
    assert atm.has_two_sided_quote is True
    assert atm.quote_ts_utc is not None
    assert atm.quote_age_ms is not None

    greeks = (await db.scalars(select(GreeksSnapshot))).all()
    assert greeks
    assert all(g.implied_volatility is not None for g in greeks)
    assert all(g.rho == Decimal("2.350000") for g in greeks)


@pytest.mark.asyncio
async def test_recorder_missing_bid_ask_stays_null(seeded):
    db, _spot = seeded
    _FakeAnalytics.chains[EXP1.isoformat()] = _chain(EXP1, leg_over={"bid_price": None, "ask_price": None})
    _FakeAnalytics.chains[EXP2.isoformat()] = _chain(EXP2, leg_over={"bid_price": None, "ask_price": None})
    await _record(db)
    bars = (await db.scalars(select(OptionContractHistory))).all()
    assert bars
    assert all(b.bid_price is None and b.ask_price is None for b in bars)
    assert all(b.has_two_sided_quote is False for b in bars)


# ---------------------------------------------------------------- E2


@pytest.mark.asyncio
async def test_recorder_records_next_expiry(seeded):
    db, _spot = seeded
    await _record(db)
    expiries = set(
        (await db.scalars(select(OptionChainSnapshot.expiry_date).distinct())).all()
    )
    assert expiries == {EXP1, EXP2}
    bar_expiries = set((await db.scalars(select(OptionContractHistory.expiry_date).distinct())).all())
    assert bar_expiries == {EXP1, EXP2}


# ---------------------------------------------------------------- E3 / R4 / R6


@pytest.mark.asyncio
async def test_recorder_gap_detection_and_build_timestamps(seeded):
    db, _spot = seeded
    await _record(db, NOW)
    await _record(db, NOW + timedelta(minutes=3))
    gaps = (await db.scalars(select(RecordingGap).order_by(RecordingGap.gap_start_ts))).all()
    # Track 2D C3: the first bar lands at 10:00 IST, so 09:15-09:59 is a
    # recorded session-start gap (45m) in addition to the 2 missed minutes
    # between the two cycles — gap detection now compares against expected
    # session minutes, not just the previous snapshot.
    assert len(gaps) == 2
    assert gaps[0].reason == "SESSION_START_LATE"
    assert gaps[0].missing_minutes == 45
    assert gaps[1].reason == "MISSED_CYCLE"
    assert gaps[1].missing_minutes == 2
    assert all(g.underlying_name == "NIFTY" for g in gaps)

    snap = await db.scalar(
        select(OptionChainSnapshot).where(OptionChainSnapshot.snapshot_ts == NOW + timedelta(minutes=3))
    )
    assert snap is not None
    assert snap.build_started_ts is not None
    assert snap.build_finished_ts is not None
    assert snap.quotes_min_ts is not None
    assert snap.quotes_max_ts is not None


def test_minute_boundary_helper():
    at = datetime(2026, 12, 21, 4, 30, 25, tzinfo=UTC)
    assert seconds_until_next_minute_boundary(at) == pytest.approx(35.0, abs=0.01)


# ---------------------------------------------------------------- E5 / R5


@pytest.mark.asyncio
async def test_recorder_dedupes_same_minute(seeded):
    db, _spot = seeded
    first = await _record(db)
    second = await _record(db)
    assert first["chains_saved"] == 2
    assert second["chains_saved"] == 0
    assert second["contracts_saved"] == 0
    total = int(await db.scalar(select(func.count(OptionChainSnapshot.id))) or 0)
    assert total == 2


@pytest.mark.asyncio
async def test_recorder_lease_blocks_second_writer(seeded):
    from app.core.locks import release_lease, try_acquire_lease

    db, _spot = seeded
    assert await try_acquire_lease(recorder_mod.RECORDER_LEASE_KEY, "other-owner", ttl_seconds=60)
    try:
        out = await record_market_history_snapshot(
            db, broker=object(), underlyings=("NIFTY",), now_override_utc=NOW, acquire_lease=True
        )
        assert out["status"] == "skipped_lease_held"
        assert out["chains_saved"] == 0
    finally:
        await release_lease(recorder_mod.RECORDER_LEASE_KEY, "other-owner")


# ---------------------------------------------------------------- E6 / R9


@pytest.mark.asyncio
async def test_recorder_skips_paper_chains_by_default(seeded):
    db, _spot = seeded
    _FakeAnalytics.chains = {
        EXP1.isoformat(): _chain(EXP1, provenance="PAPER"),
        EXP2.isoformat(): _chain(EXP2, provenance="PAPER"),
    }
    out = await _record(db)
    assert out["skipped_non_live_underlyings"] == ["NIFTY"]
    assert int(await db.scalar(select(func.count(OptionChainSnapshot.id))) or 0) == 0

    apply_runtime_overrides(record_paper_chains=True)
    out2 = await _record(db)
    assert out2["chains_saved"] == 2
    provs = set((await db.scalars(select(OptionChainSnapshot.provenance).distinct())).all())
    assert provs == {"PAPER"}


# ---------------------------------------------------------------- R8 volume delta


@pytest.mark.asyncio
async def test_volume_delta_computed(seeded):
    db, _spot = seeded
    await _record(db, NOW)
    _FakeAnalytics.chains = {
        EXP1.isoformat(): _chain(EXP1, leg_over={"volume": 1250}),
        EXP2.isoformat(): _chain(EXP2, leg_over={"volume": 1250}),
    }
    await _record(db, NOW + timedelta(minutes=1))
    bar = await db.scalar(
        select(OptionContractHistory).where(
            OptionContractHistory.bar_ts == NOW + timedelta(minutes=1),
            OptionContractHistory.strike_price == Decimal("24500"),
            OptionContractHistory.option_type == "CE",
            OptionContractHistory.expiry_date == EXP1,
        )
    )
    assert bar is not None
    assert bar.volume == 1250
    assert bar.volume_delta == 250


# ---------------------------------------------------------------- E4 / R2


class _FakeBroker:
    def __init__(self, bars: list[BrokerCandle]) -> None:
        self._bars = bars

    async def get_historical_candles(self, exchange, token, tf, from_dt, to_dt):  # noqa: ANN001
        return list(self._bars)


@pytest.mark.asyncio
async def test_backfill_overwrites_provisional_candles(seeded, monkeypatch):
    db, spot = seeded
    ts = NOW
    db.add(
        MarketCandle(
            candle_ts=ts,
            instrument_id=spot.id,
            timeframe="5m",
            open_price=Decimal("24500"),
            high_price=Decimal("24500"),
            low_price=Decimal("24500"),
            close_price=Decimal("24500"),
            volume=0,
            provenance="RECORDER_PROVISIONAL",
        )
    )
    await db.commit()

    broker_bar = BrokerCandle(
        candle_ts_utc=ts,
        open_price=Decimal("24490"),
        high_price=Decimal("24540"),
        low_price=Decimal("24480"),
        close_price=Decimal("24520"),
        volume=123456,
        provenance=DataProvenance.LIVE,
    )
    broker = _FakeBroker([broker_bar])

    async def _noop_sync(self, db_):  # noqa: ANN001
        return None

    from app.market_data import backfill as backfill_mod

    monkeypatch.setattr(backfill_mod.MarketDataService, "ensure_instruments_synced", _noop_sync)
    out = await backfill_historical_candles(
        db, broker, underlyings=("NIFTY",), timeframes=("5m",), lookback_days=5
    )
    assert out["overwritten_provisional_candles"] == 1
    candle = await db.scalar(select(MarketCandle).where(MarketCandle.candle_ts == ts))
    assert candle is not None
    assert candle.high_price == Decimal("24540.0000")
    assert candle.volume == 123456
    assert candle.provenance == "LIVE"

    # A later backfill with different data must not degrade the broker bar.
    broker2 = _FakeBroker(
        [broker_bar.model_copy(update={"high_price": Decimal("99999")})]
    )
    out2 = await backfill_historical_candles(
        db, broker2, underlyings=("NIFTY",), timeframes=("5m",), lookback_days=5
    )
    assert out2["overwritten_provisional_candles"] == 0
    candle2 = await db.scalar(select(MarketCandle).where(MarketCandle.candle_ts == ts))
    assert candle2.high_price == Decimal("24540.0000")


# ---------------------------------------------------------------- E9 / R11


@pytest.mark.asyncio
async def test_contract_gap_backfill(seeded):
    db, spot = seeded
    await _record(db, NOW)
    await _record(db, NOW + timedelta(minutes=3))  # creates gap 10:01–10:02 IST
    gap_bars = [
        BrokerCandle(
            candle_ts_utc=NOW + timedelta(minutes=m),
            open_price=Decimal("121"),
            high_price=Decimal("123"),
            low_price=Decimal("120"),
            close_price=Decimal("122"),
            volume=500,
            open_interest=51000,
            provenance=DataProvenance.DELAYED,
        )
        for m in (1, 2)
    ]
    broker = _FakeBroker(gap_bars)
    out = await backfill_contract_history_gaps(db, broker, session_date=date(2026, 12, 21), pace_delay_seconds=0.0)
    assert out["rows_inserted"] > 0
    rows = (
        await db.scalars(
            select(OptionContractHistory).where(
                OptionContractHistory.data_source == "ANGEL_HISTORICAL_BACKFILL"
            )
        )
    ).all()
    assert rows
    assert all(r.bid_price is None and r.ask_price is None for r in rows)
    assert all(r.has_two_sided_quote is False for r in rows)


# ---------------------------------------------------------------- E6 consumers


@pytest.mark.asyncio
async def test_data_loader_provenance_filter(seeded):
    from app.backtesting.data_loader import load_dataset_from_recorded_history

    db, spot = seeded
    for i in range(30):
        ts = NOW + timedelta(minutes=i)
        db.add(
            OptionChainSnapshot(
                snapshot_ts=ts,
                underlying_instrument_id=spot.id,
                underlying_name="NIFTY",
                expiry_date=EXP1,
                spot_price=Decimal("24510"),
                atm_strike=Decimal("24500"),
                chain_payload={"strikes": _chain(EXP1)["strikes"]},
                provenance="LIVE",
            )
        )
        db.add(
            OptionChainSnapshot(
                snapshot_ts=ts + timedelta(days=1),
                underlying_instrument_id=spot.id,
                underlying_name="NIFTY",
                expiry_date=EXP1,
                spot_price=Decimal("24510"),
                atm_strike=Decimal("24500"),
                chain_payload={"strikes": _chain(EXP1)["strikes"]},
                provenance="PAPER",
            )
        )
    await db.commit()

    ds = await load_dataset_from_recorded_history(
        db, underlying_name="NIFTY", start_date=date(2026, 12, 21), end_date=date(2026, 12, 22)
    )
    assert ds is not None
    assert "PAPER" not in ds.provenance_mix
    assert ds.provenance_mix.get("LIVE", 0) >= 30

    ds2 = await load_dataset_from_recorded_history(
        db, underlying_name="NIFTY", start_date=date(2026, 12, 21), end_date=date(2026, 12, 22), include_paper=True
    )
    assert ds2 is not None
    assert ds2.provenance_mix.get("PAPER", 0) >= 30


@pytest.mark.asyncio
async def test_trainer_leg_price_no_ltp_fallback():
    from app.ml.trainer import _leg_price

    assert _leg_price({"bid_price": None, "ask_price": "10", "ltp": "9"}, "BUY", entry=False) is None
    assert _leg_price({"bid_price": "9", "ask_price": "10", "ltp": "9.5"}, "BUY", entry=True) == 10.0
    assert _leg_price({"bid_price": "9", "ask_price": "10"}, "SELL", entry=True) == 9.0


@pytest.mark.asyncio
async def test_trainer_excludes_paper_snapshots(seeded):
    from app.ml.trainer import build_option_chain_outcome_dataset

    db, spot = seeded
    for i in range(5):
        db.add(
            OptionChainSnapshot(
                snapshot_ts=NOW + timedelta(minutes=i),
                underlying_instrument_id=spot.id,
                underlying_name="NIFTY",
                expiry_date=EXP1,
                spot_price=Decimal("24510"),
                atm_strike=Decimal("24500"),
                chain_payload={"strikes": _chain(EXP1)["strikes"]},
                provenance="PAPER",
            )
        )
    await db.commit()
    _x, _y, _t, _r, stats = await build_option_chain_outcome_dataset(db)
    assert stats["snapshots_loaded"] == 0
    assert stats["provenance_mix"] == {}


# ---------------------------------------------------------------- E8 / R10


@pytest.mark.asyncio
async def test_recorder_health_and_stall_alert(seeded):
    db, spot = seeded
    db.add(
        User(
            email="admin@test.local",
            username="admin",
            full_name="Admin",
            password_hash="x",
            role="ADMIN",
        )
    )
    db.add(
        OptionChainSnapshot(
            snapshot_ts=NOW - timedelta(minutes=10),
            underlying_instrument_id=spot.id,
            underlying_name="NIFTY",
            expiry_date=EXP1,
            spot_price=Decimal("24510"),
            atm_strike=Decimal("24500"),
            chain_payload={"strikes": []},
            provenance="LIVE",
            # Recorder-written row (Track 2D C3: health/gap metrics key on
            # build_started_ts so analytics snapshots cannot mask a stall).
            build_started_ts=NOW - timedelta(minutes=10),
            build_finished_ts=NOW - timedelta(minutes=10),
        )
    )
    await db.commit()

    health = await get_recorder_health(db, now_utc=NOW)
    assert health["market_open"] is True
    assert health["stalled"] is True
    assert health["last_snapshot_age_seconds"] == 600

    out = await check_recorder_stall(db, now_utc=NOW)
    assert out["alert_emitted"] is True
    events = (await db.scalars(select(NotificationEvent))).all()
    assert any(e.event_type == "MARKET_DATA_STALE" for e in events)


def test_tick_writer_stats_count_drops_and_sequence_gaps():
    from app.brokers.angel_one.websocket import NormalizedTick

    writer = AsyncTickBatchWriter(max_batch_size=1000, max_buffer_size=100)
    before = get_tick_writer_stats()

    def _tick(token: str, seq: int) -> NormalizedTick:
        return NormalizedTick(
            exchange="NFO",
            token=token,
            ltp=Decimal("100"),
            volume=0,
            open_interest=0,
            bid_price=Decimal("99"),
            ask_price=Decimal("101"),
            exchange_ts_utc=NOW,
            sequence_no=seq,
        )

    for seq in (1, 2, 5):  # gap: 3,4 missing
        writer.enqueue(_tick("T1", seq))
    for i in range(150):
        writer.enqueue(_tick("T2", i + 1))
    after = get_tick_writer_stats()
    assert after["sequence_gaps"] > before["sequence_gaps"]
    assert after["sequence_missing"] >= before["sequence_missing"] + 2
    assert after["dropped_buffer_overflow"] > before["dropped_buffer_overflow"]


# ---------------------------------------------------------------- E7 / R13


@pytest.mark.asyncio
async def test_storage_archive_roundtrip(seeded, tmp_path):
    db, spot = seeded
    old_ts = NOW - timedelta(days=200)
    db.add(
        OptionChainSnapshot(
            snapshot_ts=old_ts,
            underlying_instrument_id=spot.id,
            underlying_name="NIFTY",
            expiry_date=EXP1,
            spot_price=Decimal("24000"),
            atm_strike=Decimal("24000"),
            chain_payload={"strikes": _chain(EXP1)["strikes"], "marker": "roundtrip"},
            provenance="LIVE",
        )
    )
    await db.commit()
    apply_runtime_overrides(recorder_archive_dir=str(tmp_path))
    out = await archive_old_chain_payloads(db, now_utc=NOW)
    assert out["archived_rows"] == 1
    assert int(await db.scalar(select(func.count(OptionChainSnapshot.id))) or 0) == 0

    fname = out["files"][0]
    restored = await restore_archived_chain_payloads(db, file_name=fname)
    assert restored["restored_rows"] == 1
    snap = await db.scalar(select(OptionChainSnapshot))
    assert snap is not None
    assert snap.chain_payload.get("marker") == "roundtrip"


# ---------------------------------------------------------------- E10


@pytest.mark.asyncio
async def test_tick_contract_bars_insert_and_upgrade(seeded):
    db, spot = seeded
    await _record(db, NOW)
    inst = await db.scalar(
        select(Instrument).where(Instrument.trading_symbol == _sym(EXP1, 24500, "CE"))
    )
    assert inst is not None
    bars = [
        {
            "instrument_id": inst.id,
            "underlying_name": "NIFTY",
            "expiry_date": EXP1,
            "strike_price": Decimal("24500"),
            "option_type": "CE",
            "bar_ts": NOW,
            "open_price": Decimal("118"),
            "high_price": Decimal("126"),
            "low_price": Decimal("117"),
            "close_price": Decimal("124"),
            "bid_price": Decimal("123.50"),
            "ask_price": Decimal("124.50"),
            "bid_qty": 100,
            "ask_qty": 200,
            "quote_ts_utc": NOW,
            "cumulative_volume": 5000,
            "volume_delta": 900,
            "open_interest": 51000,
            "provenance": "LIVE",
        },
        {
            "instrument_id": inst.id,
            "underlying_name": "NIFTY",
            "expiry_date": EXP1,
            "strike_price": Decimal("24500"),
            "option_type": "CE",
            "bar_ts": NOW + timedelta(minutes=1),
            "open_price": Decimal("124"),
            "high_price": Decimal("127"),
            "low_price": Decimal("123"),
            "close_price": Decimal("126"),
            "bid_price": Decimal("125.50"),
            "ask_price": Decimal("126.50"),
            "volume_delta": 300,
            "open_interest": 51200,
            "provenance": "LIVE",
        },
    ]
    saved = await record_tick_contract_bars(db, bars=bars)
    assert saved == 2
    upgraded = await db.scalar(
        select(OptionContractHistory).where(
            OptionContractHistory.bar_ts == NOW,
            OptionContractHistory.strike_price == Decimal("24500"),
            OptionContractHistory.option_type == "CE",
            OptionContractHistory.expiry_date == EXP1,
        )
    )
    assert upgraded is not None
    assert upgraded.data_source == "TICK_AGGREGATED"
    assert upgraded.high_price == Decimal("126.0000")
    assert upgraded.volume_delta == 900
    fresh = await db.scalar(
        select(OptionContractHistory).where(
            OptionContractHistory.bar_ts == NOW + timedelta(minutes=1),
            OptionContractHistory.strike_price == Decimal("24500"),
            OptionContractHistory.option_type == "CE",
            OptionContractHistory.expiry_date == EXP1,
        )
    )
    assert fresh is not None
    assert fresh.data_source == "TICK_AGGREGATED"


@pytest.mark.asyncio
async def test_recorder_spot_candle_is_provisional(seeded):
    db, spot = seeded
    await _record(db)
    candle = await db.scalar(
        select(MarketCandle).where(MarketCandle.instrument_id == spot.id, MarketCandle.timeframe == "5m")
    )
    assert candle is not None
    assert candle.provenance == "RECORDER_PROVISIONAL"


@pytest.mark.asyncio
async def test_tick_writer_flush_rolls_back_on_error_leaving_session_usable(seeded, monkeypatch):
    from app.brokers.angel_one.websocket import NormalizedTick
    from app.market_data import tick_store

    db, spot = seeded
    inst = await db.scalar(
        select(Instrument).where(Instrument.trading_symbol == _sym(EXP1, 24500, "CE"))
    )
    assert inst is not None
    inst_id = inst.id
    inst_token = inst.token

    writer = tick_store.AsyncTickBatchWriter(max_batch_size=10, flush_interval_seconds=1.0)
    writer.enqueue(
        NormalizedTick(
            exchange="NFO",
            token=inst_token,
            ltp=Decimal("120.50"),
            bid_price=Decimal("120.00"),
            ask_price=Decimal("121.00"),
            bid_qty=50,
            ask_qty=50,
            volume=1000,
            open_interest=5000,
            exchange_ts_utc=NOW,
            sequence_no=1,
        )
    )

    async def _fail_flush(*args, **kwargs):
        raise RuntimeError("(sqlite3.OperationalError) database is locked")

    monkeypatch.setattr(tick_store, "persist_normalized_ticks", _fail_flush)
    inserted = await writer.flush(db, inst_id_by_token={inst_token: inst_id}, provenance="LIVE")
    assert inserted == 0
    assert writer.pending_count() == 1

    # Session must remain clean (rolled back) so subsequent writes succeed without PendingRollbackError
    saved = await record_tick_contract_bars(
        db,
        bars=[
            {
                "instrument_id": inst_id,
                "underlying_name": "NIFTY",
                "expiry_date": EXP1,
                "strike_price": Decimal("24500"),
                "option_type": "CE",
                "bar_ts": NOW,
                "open_price": Decimal("120"),
                "high_price": Decimal("122"),
                "low_price": Decimal("119"),
                "close_price": Decimal("121"),
                "cumulative_volume": 1000,
                "volume_delta": 100,
                "open_interest": 5000,
                "provenance": "LIVE",
            }
        ],
    )
    assert saved == 1


@pytest.mark.asyncio
async def test_recorder_uses_240s_lease_and_renews_cleanly(db_session, monkeypatch):
    """Recorder lease TTL must stay >=240s so slow index fetches never drop the lease after NIFTY."""
    from app.market_data import recorder as rec_mod

    seen_ttls: list[int] = []

    async def _fake_try_acquire(key: str, owner: str, ttl_seconds: int = 30, **_kw):
        seen_ttls.append(ttl_seconds)
        return True

    async def _fake_renew(key: str, owner: str, ttl_seconds: int = 30):
        seen_ttls.append(ttl_seconds)
        return True

    async def _fake_release(key: str, owner: str):
        return None

    async def _empty_underlyings(_db, *, explicit_underlyings=None):
        return ()

    monkeypatch.setattr(rec_mod, "try_acquire_lease", _fake_try_acquire)
    monkeypatch.setattr(rec_mod, "renew_lease", _fake_renew)
    monkeypatch.setattr(rec_mod, "release_lease", _fake_release)
    monkeypatch.setattr(rec_mod, "resolve_tracked_underlyings", _empty_underlyings)

    out = await rec_mod.record_market_history_snapshot(
        db_session,
        _FakeBroker([]),  # type: ignore[arg-type]
        now_override_utc=NOW,
        acquire_lease=True,
    )
    assert out["status"] == "recorded"
    assert seen_ttls and seen_ttls[0] >= 240
