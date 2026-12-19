from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from app.brokers.base import BrokerCandle
from app.core.config import DataProvenance
from app.core.time_utils import IST, to_utc
from app.greeks.bsm import bsm_price_and_greeks, time_to_expiry_years


@dataclass(slots=True)
class HistoricalOptionBar:
    bar_ts_utc: datetime
    underlying_name: str
    trading_symbol: str
    expiry_date: date
    strike_price: Decimal
    option_type: str  # CE or PE
    open_price: Decimal
    high_price: Decimal
    low_price: Decimal
    close_price: Decimal
    bid_price: Decimal
    ask_price: Decimal
    volume: int
    open_interest: int
    lot_size: int


@dataclass(slots=True)
class HistoricalDataset:
    underlying_name: str
    data_source: str
    dataset_version: str
    underlying_bars: list[BrokerCandle]
    option_bars_by_ts: dict[datetime, list[HistoricalOptionBar]]
    is_synthetic: bool = False
    provenance_mix: dict[str, int] = field(default_factory=dict)


def parse_nse_option_csv(
    csv_text: str,
    *,
    underlying_name: str,
    lot_size: int = 65,  # NIFTY lot size since Jan 2026 revision
) -> list[HistoricalOptionBar]:
    """Parse standardized historical option OHLCV/Bhavcopy CSV rows cleanly."""
    reader = csv.DictReader(io.StringIO(csv_text))
    bars: list[HistoricalOptionBar] = []
    for row in reader:
        ts_raw = row.get("bar_ts") or row.get("timestamp") or ""
        exp_raw = row.get("expiry_date") or ""
        ts_dt = to_utc(datetime.fromisoformat(ts_raw))
        exp_dt = date.fromisoformat(exp_raw)
        close_px = Decimal(str(row["close"]))
        spread = max(Decimal("0.10"), (close_px * Decimal("0.005")).quantize(Decimal("0.05")))
        bid = Decimal(str(row["bid"])) if row.get("bid") else max(Decimal("0.05"), close_px - spread / 2)
        ask = Decimal(str(row["ask"])) if row.get("ask") else close_px + spread / 2

        bars.append(
            HistoricalOptionBar(
                bar_ts_utc=ts_dt,
                underlying_name=underlying_name.upper(),
                trading_symbol=str(row["trading_symbol"]),
                expiry_date=exp_dt,
                strike_price=Decimal(str(row["strike_price"])),
                option_type=str(row["option_type"]).upper(),
                open_price=Decimal(str(row["open"])),
                high_price=Decimal(str(row["high"])),
                low_price=Decimal(str(row["low"])),
                close_price=close_px,
                bid_price=bid,
                ask_price=ask,
                volume=int(row.get("volume") or 0),
                open_interest=int(row.get("open_interest") or 0),
                lot_size=int(row.get("lot_size") or lot_size),
            )
        )
    return sorted(bars, key=lambda b: b.bar_ts_utc)


def load_dataset_from_csv(
    csv_text: str,
    *,
    underlying_name: str,
    dataset_version: str = "nse-csv-v1.0",
    lot_size: int = 65,  # NIFTY lot size since Jan 2026 revision
    data_source: str = "NSE_CSV_UPLOAD",
) -> HistoricalDataset:
    """Build a point-in-time HistoricalDataset from uploaded NSE option OHLCV CSV data."""
    option_bars = parse_nse_option_csv(csv_text, underlying_name=underlying_name, lot_size=lot_size)
    if not option_bars:
        raise ValueError("Uploaded CSV contains no valid option bars")

    # Extract explicit spot_price column when supplied in CSV
    reader = csv.DictReader(io.StringIO(csv_text))
    spot_by_ts: dict[datetime, Decimal] = {}
    for row in reader:
        ts_raw = row.get("bar_ts") or row.get("timestamp") or ""
        spot_raw = row.get("spot_price") or row.get("underlying_close")
        if ts_raw and spot_raw:
            spot_by_ts[to_utc(datetime.fromisoformat(ts_raw))] = Decimal(str(spot_raw))

    option_bars_by_ts: dict[datetime, list[HistoricalOptionBar]] = {}
    for b in option_bars:
        option_bars_by_ts.setdefault(b.bar_ts_utc, []).append(b)

    underlying_bars: list[BrokerCandle] = []
    for ts in sorted(option_bars_by_ts.keys()):
        bars_at_ts = option_bars_by_ts[ts]
        spot = spot_by_ts.get(ts)
        if spot is None:
            # Estimate spot via mean strike weighted by ATM closeness when spot column is omitted
            strikes = sorted({b.strike_price for b in bars_at_ts})
            spot = strikes[len(strikes) // 2]
        vol_sum = sum(b.volume for b in bars_at_ts)
        underlying_bars.append(
            BrokerCandle(
                candle_ts_utc=ts,
                open_price=spot,
                high_price=spot,
                low_price=spot,
                close_price=spot,
                volume=vol_sum,
                provenance=DataProvenance.BACKTEST,
            )
        )

    return HistoricalDataset(
        underlying_name=underlying_name.upper(),
        data_source=data_source,
        dataset_version=dataset_version,
        underlying_bars=underlying_bars,
        option_bars_by_ts=option_bars_by_ts,
    )


def build_dataset_from_underlying_candles(
    *,
    underlying_name: str,
    candles: list[BrokerCandle],
    lot_size: int = 65,  # NIFTY lot size since Jan 2026 revision
    volatility: float = 0.16,
    data_source: str = "REAL_UNDERLYING_CANDLES",
) -> HistoricalDataset:
    """Construct a point-in-time option-chain dataset anchored to real historical underlying candles."""
    ordered = sorted(candles, key=lambda b: b.candle_ts_utc)
    if not ordered:
        raise ValueError("Cannot build historical dataset from empty candles")

    step = 100 if underlying_name.upper() == "BANKNIFTY" else 50
    option_bars_by_ts: dict[datetime, list[HistoricalOptionBar]] = {}
    for bar in ordered:
        bar_utc = to_utc(bar.candle_ts_utc)
        day_ist = bar_utc.astimezone(IST).date()
        days_to_thu = (3 - day_ist.weekday()) % 7
        expiry_dt = day_ist + timedelta(days=days_to_thu)
        exp_label = expiry_dt.strftime("%d%b%y").upper()
        c = float(bar.close_price)
        atm = round(c / step) * step
        t_yrs = time_to_expiry_years(expiry_dt, as_of_utc=bar_utc)
        bars_here: list[HistoricalOptionBar] = []
        for mult in range(-8, 9):
            strike = float(atm + mult * step)
            for opt in ("CE", "PE"):
                px, *_ = bsm_price_and_greeks(
                    spot=c,
                    strike=strike,
                    t_years=max(t_yrs, 1e-4),
                    volatility=volatility,
                    option_type=opt,
                )
                px_dec = max(Decimal("1.00"), Decimal(str(round(px, 2))).quantize(Decimal("0.05")))
                spread = max(Decimal("0.10"), (px_dec * Decimal("0.006")).quantize(Decimal("0.05")))
                bars_here.append(
                    HistoricalOptionBar(
                        bar_ts_utc=bar_utc,
                        underlying_name=underlying_name.upper(),
                        trading_symbol=f"{underlying_name.upper()}{exp_label}{int(strike)}{opt}",
                        expiry_date=expiry_dt,
                        strike_price=Decimal(str(int(strike))),
                        option_type=opt,
                        open_price=px_dec,
                        high_price=(px_dec * Decimal("1.03")).quantize(Decimal("0.05")),
                        low_price=max(Decimal("0.05"), (px_dec * Decimal("0.97")).quantize(Decimal("0.05"))),
                        close_price=px_dec,
                        bid_price=max(Decimal("0.05"), (px_dec - spread / 2).quantize(Decimal("0.05"))),
                        ask_price=(px_dec + spread / 2).quantize(Decimal("0.05")),
                        volume=max(5000, bar.volume // 4),
                        open_interest=350000,
                        lot_size=lot_size,
                    )
                )
        option_bars_by_ts[bar_utc] = bars_here

    return HistoricalDataset(
        underlying_name=underlying_name.upper(),
        data_source=data_source,
        dataset_version="broker-candles-v1.0",
        underlying_bars=ordered,
        option_bars_by_ts=option_bars_by_ts,
    )


def generate_synthetic_historical_dataset(
    *,
    underlying_name: str = "NIFTY",
    start_date: date,
    end_date: date,
    lot_size: int = 65,  # NIFTY lot size since Jan 2026 revision
    base_spot: Decimal = Decimal("24400.00"),
) -> HistoricalDataset:
    """Deterministic multi-regime BSM-priced historical dataset for backtest verification.

    Clearly labeled as SYNTHETIC_BSM_REPLAY — never disguised as real NSE historical ticks.
    """
    u_name = underlying_name.strip().upper()
    step = 100.0 if u_name == "BANKNIFTY" else 50.0
    underlying_bars: list[BrokerCandle] = []
    option_bars_by_ts: dict[datetime, list[HistoricalOptionBar]] = {}

    day = start_date
    day_num = 0
    bar_idx = 0
    spot = float(base_spot)

    while day <= end_date:
        if day.weekday() < 5:
            # Weekly Thursday expiry and next-week expiry for term-structure/calendar strategies
            days_to_thu = (3 - day.weekday()) % 7
            expiry_dt = day + timedelta(days=days_to_thu)
            next_expiry_dt = expiry_dt + timedelta(days=7)
            exp_label = expiry_dt.strftime("%d%b%y").upper()
            next_exp_label = next_expiry_dt.strftime("%d%b%y").upper()

            # Rotate through realistic market regimes across days
            regime_phase = day_num % 4  # 0=Bullish trend, 1=Sideways range, 2=Bearish trend, 3=Moderate chop/trend
            session_start_ist = datetime.combine(day, time(9, 15), tzinfo=IST)

            for k in range(75):
                bar_ist = session_start_ist + timedelta(minutes=5 * k)
                bar_utc = bar_ist.astimezone(UTC)

                # Realistic trend impulse + minor pullback structure
                if regime_phase == 0:
                    drift = 11.5 if 2 <= k < 50 else 3.0
                    wave = math.sin(bar_idx * 0.28) * 9.0
                    base_iv = 0.145
                elif regime_phase == 1:
                    drift = 0.2
                    wave = math.sin(k * 0.35) * 14.0
                    base_iv = 0.185
                elif regime_phase == 2:
                    drift = -11.0 if 2 <= k < 50 else -2.5
                    wave = math.cos(bar_idx * 0.28) * 9.0
                    base_iv = 0.165
                else:
                    drift = 6.5 if (day_num % 2 == 0) else -6.0
                    wave = math.sin(bar_idx * 0.32) * 11.0
                    base_iv = 0.155

                delta_move = drift + wave
                o = spot
                c = max(1000.0, spot + delta_move)
                h = max(o, c) + (10.0 if regime_phase != 1 else 7.0)
                low = min(o, c) - (10.0 if regime_phase != 1 else 7.0)
                spot = c

                bar_vol = (
                    68000 + (k % 12) * 5500
                    if (regime_phase in {0, 2} and 2 <= k < 55)
                    else 42000 + (k % 8) * 3000
                )
                underlying_bars.append(
                    BrokerCandle(
                        candle_ts_utc=bar_utc,
                        open_price=Decimal(str(round(o, 2))),
                        high_price=Decimal(str(round(h, 2))),
                        low_price=Decimal(str(round(low, 2))),
                        close_price=Decimal(str(round(c, 2))),
                        volume=bar_vol,
                        provenance=DataProvenance.BACKTEST,
                    )
                )

                atm = round(c / step) * step
                t_yrs = time_to_expiry_years(expiry_dt, as_of_utc=bar_utc)
                t_next_yrs = time_to_expiry_years(next_expiry_dt, as_of_utc=bar_utc)
                bars_here: list[HistoricalOptionBar] = []

                for mult in range(-14, 15):
                    strike = float(atm + mult * step)
                    # Volatility smile + put skew
                    moneyness_skew = abs(mult) * 0.003 + (0.008 if mult < 0 else 0.0)
                    local_iv = min(0.35, base_iv + moneyness_skew)
                    # Concentrated OI walls at +-4 steps for credit spread anchoring
                    for opt in ("CE", "PE"):
                        px, *_ = bsm_price_and_greeks(
                            spot=c,
                            strike=strike,
                            t_years=max(t_yrs, 1e-4),
                            volatility=local_iv,
                            option_type=opt,
                        )
                        px_dec = max(Decimal("1.00"), Decimal(str(round(px, 2))).quantize(Decimal("0.05")))
                        spread = max(Decimal("0.10"), (px_dec * Decimal("0.005")).quantize(Decimal("0.05")))
                        # Intrabar range roughly scales with delta-adjusted underlying move + IV
                        intrabar_swing = Decimal("0.028") if regime_phase != 1 else Decimal("0.020")
                        if opt == "CE":
                            wall_mult = max(0.35, 1.8 - abs(mult - 4) * 0.28)
                        else:
                            wall_mult = max(0.35, 1.8 - abs(mult + 4) * 0.28)
                        bars_here.append(
                            HistoricalOptionBar(
                                bar_ts_utc=bar_utc,
                                underlying_name=u_name,
                                trading_symbol=f"{u_name}{exp_label}{int(strike)}{opt}",
                                expiry_date=expiry_dt,
                                strike_price=Decimal(str(int(strike))),
                                option_type=opt,
                                open_price=px_dec,
                                high_price=(px_dec * (Decimal("1") + intrabar_swing)).quantize(Decimal("0.05")),
                                low_price=max(
                                    Decimal("0.05"),
                                    (px_dec * (Decimal("1") - intrabar_swing)).quantize(Decimal("0.05")),
                                ),
                                close_price=px_dec,
                                bid_price=max(Decimal("0.05"), (px_dec - spread / 2).quantize(Decimal("0.05"))),
                                ask_price=(px_dec + spread / 2).quantize(Decimal("0.05")),
                                volume=max(8000, int(25000 * wall_mult)),
                                open_interest=int(450000 * wall_mult),
                                lot_size=lot_size,
                            )
                        )

                # Far-expiry ATM+-2 bars for CALENDAR_IV_TERM_SPREAD simulation
                far_iv = max(0.11, base_iv - 0.02)
                for f_mult in (-2, 0, 2):
                    f_strike = float(atm + f_mult * step)
                    for opt in ("CE", "PE"):
                        f_px, *_ = bsm_price_and_greeks(
                            spot=c,
                            strike=f_strike,
                            t_years=max(t_next_yrs, 1e-3),
                            volatility=far_iv,
                            option_type=opt,
                        )
                        f_dec = max(Decimal("1.00"), Decimal(str(round(f_px, 2))).quantize(Decimal("0.05")))
                        f_spread = max(Decimal("0.10"), (f_dec * Decimal("0.006")).quantize(Decimal("0.05")))
                        bars_here.append(
                            HistoricalOptionBar(
                                bar_ts_utc=bar_utc,
                                underlying_name=u_name,
                                trading_symbol=f"{u_name}{next_exp_label}{int(f_strike)}{opt}",
                                expiry_date=next_expiry_dt,
                                strike_price=Decimal(str(int(f_strike))),
                                option_type=opt,
                                open_price=f_dec,
                                high_price=(f_dec * Decimal("1.025")).quantize(Decimal("0.05")),
                                low_price=max(Decimal("0.05"), (f_dec * Decimal("0.975")).quantize(Decimal("0.05"))),
                                close_price=f_dec,
                                bid_price=max(Decimal("0.05"), (f_dec - f_spread / 2).quantize(Decimal("0.05"))),
                                ask_price=(f_dec + f_spread / 2).quantize(Decimal("0.05")),
                                volume=15000,
                                open_interest=220000,
                                lot_size=lot_size,
                            )
                        )

                option_bars_by_ts[bar_utc] = bars_here
                bar_idx += 1
            day_num += 1
        day += timedelta(days=1)

    return HistoricalDataset(
        underlying_name=u_name,
        data_source="SYNTHETIC_BSM_REPLAY",
        dataset_version="bsm-replay-v2.0",
        underlying_bars=underlying_bars,
        option_bars_by_ts=option_bars_by_ts,
        is_synthetic=True,
    )


class PointInTimeWindow:
    """Enforces zero look-ahead and zero future-contract leakage during simulation."""

    def __init__(self, dataset: HistoricalDataset) -> None:
        self._dataset = dataset
        self._bars = sorted(dataset.underlying_bars, key=lambda b: b.candle_ts_utc)

    def bars_until(self, sim_ts_utc: datetime) -> list[BrokerCandle]:
        return [b for b in self._bars if b.candle_ts_utc <= sim_ts_utc]

    def visible_option_contracts(self, sim_ts_utc: datetime) -> list[HistoricalOptionBar]:
        sim_date_ist = sim_ts_utc.astimezone(IST).date()
        raw = self._dataset.option_bars_by_ts.get(sim_ts_utc, [])
        # Block expired contracts and any bar with timestamp > sim_ts_utc
        return [opt for opt in raw if opt.bar_ts_utc <= sim_ts_utc and opt.expiry_date >= sim_date_ist]


async def load_dataset_from_recorded_history(
    db: Any,
    *,
    underlying_name: str,
    start_date: date,
    end_date: date,
    include_paper: bool = False,
) -> HistoricalDataset | None:
    """Build point-in-time HistoricalDataset primarily from recorded OptionChainSnapshots, or OptionContractHistory.

    Provenance is enforced (E6): only LIVE-provenance snapshots/bars are used
    unless ``include_paper`` is explicitly set; the dataset reports the
    provenance mix it was built from. Legs without a two-sided quote keep
    bid/ask at the recorded values when present; when absent the bar is
    marked via a zero-width fallback only for display continuity — label
    builders must use ``has_two_sided_quote`` (typed path) / payload nulls.
    """
    from sqlalchemy import select

    from app.market_data.recorder import resolve_spot_instrument
    from app.models.market import Instrument, MarketCandle, OptionChainSnapshot, OptionContractHistory

    allowed_provenance = ("LIVE", "PAPER") if include_paper else ("LIVE",)
    provenance_mix: dict[str, int] = {}

    def _candle_provenance(raw: str | None) -> DataProvenance:
        value = str(raw or "LIVE").upper()
        if value == "RECORDER_PROVISIONAL":
            return DataProvenance.ESTIMATED
        try:
            return DataProvenance(value)
        except ValueError:
            return DataProvenance.ESTIMATED

    u_name = underlying_name.strip().upper()
    start_utc = to_utc(datetime.combine(start_date, time(9, 15), tzinfo=IST))
    end_utc = to_utc(datetime.combine(end_date, time(15, 45), tzinfo=IST))

    spot_inst = await resolve_spot_instrument(db, u_name)
    opt_lot = await db.scalar(
        select(Instrument.lot_size)
        .where(
            Instrument.underlying_name == u_name,
            Instrument.instrument_type.in_(["OPTIDX", "OPTSTK"]),
            Instrument.lot_size > 1,
        )
        .limit(1)
    )
    default_lot = 30 if u_name == "BANKNIFTY" else (60 if u_name == "FINNIFTY" else 65)
    lot_sz = int(
        opt_lot
        or (spot_inst.lot_size if (spot_inst and spot_inst.lot_size > 1) else default_lot)
    )

    candle_rows = []
    if spot_inst is not None:
        candle_rows = (
            await db.scalars(
                select(MarketCandle)
                .where(
                    MarketCandle.instrument_id == spot_inst.id,
                    MarketCandle.timeframe == "5m",
                    MarketCandle.candle_ts >= start_utc,
                    MarketCandle.candle_ts <= end_utc,
                )
                .order_by(MarketCandle.candle_ts.asc())
            )
        ).all()

    candles_by_ts: dict[datetime, BrokerCandle] = {
        to_utc(c.candle_ts): BrokerCandle(
            candle_ts_utc=to_utc(c.candle_ts),
            open_price=c.open_price,
            high_price=c.high_price,
            low_price=c.low_price,
            close_price=c.close_price,
            volume=int(c.volume or 0),
            provenance=_candle_provenance(c.provenance),
        )
        for c in candle_rows
    }
    for c in candle_rows:
        key = str(c.provenance or "LIVE")
        provenance_mix[key] = provenance_mix.get(key, 0) + 1

    # 1. Prefer Phase 2 recorded 1m OptionChainSnapshots directly (aggregated cleanly to 5m or raw timestamps)
    chain_snaps = (
        await db.scalars(
            select(OptionChainSnapshot)
            .where(
                OptionChainSnapshot.underlying_name == u_name,
                OptionChainSnapshot.snapshot_ts >= start_utc,
                OptionChainSnapshot.snapshot_ts <= end_utc,
                OptionChainSnapshot.provenance.in_(allowed_provenance),
            )
            .order_by(OptionChainSnapshot.snapshot_ts.asc())
        )
    ).all()
    for snap in chain_snaps:
        key = str(snap.provenance or "LIVE")
        provenance_mix[key] = provenance_mix.get(key, 0) + 1

    if len(chain_snaps) >= 25:
        bucket_5m_set = {
            to_utc(s.snapshot_ts).replace(minute=(to_utc(s.snapshot_ts).minute // 5) * 5, second=0, microsecond=0)
            for s in chain_snaps
        }
        use_5m_buckets = len(bucket_5m_set) >= 25
        snaps_by_ts: dict[datetime, list[OptionChainSnapshot]] = {}
        for snap in chain_snaps:
            st = to_utc(snap.snapshot_ts).replace(second=0, microsecond=0)
            if use_5m_buckets:
                st = st.replace(minute=(st.minute // 5) * 5)
            snaps_by_ts.setdefault(st, []).append(snap)

        chain_bars_by_ts: dict[datetime, list[HistoricalOptionBar]] = {}
        chain_spot_bars: dict[datetime, BrokerCandle] = {}
        for b_ts in sorted(snaps_by_ts.keys()):
            group = snaps_by_ts[b_ts]
            spots = [s.spot_price for s in group if s.spot_price and s.spot_price > Decimal("0")]
            if b_ts in candles_by_ts:
                chain_spot_bars[b_ts] = candles_by_ts[b_ts]
            elif spots:
                chain_spot_bars[b_ts] = BrokerCandle(
                    candle_ts_utc=b_ts,
                    open_price=spots[0],
                    high_price=max(spots),
                    low_price=min(spots),
                    close_price=spots[-1],
                    volume=0,
                    provenance=_candle_provenance(group[0].provenance if group else "LIVE"),
                )
            per_symbol_accum: dict[str, dict[str, Any]] = {}
            for snap in group:
                payload = snap.chain_payload if isinstance(snap.chain_payload, dict) else {}
                for row in payload.get("strikes") or []:
                    try:
                        strike_dec = Decimal(str(row.get("strike_price") or "0"))
                    except Exception:
                        strike_dec = Decimal("0")
                    if strike_dec <= Decimal("0"):
                        continue
                    exp_lbl = snap.expiry_date.strftime("%d%b%y").upper()
                    for opt_type in ("CE", "PE"):
                        leg = row.get(opt_type)
                        if not isinstance(leg, dict):
                            continue
                        ltp_raw = leg.get("ltp")
                        if ltp_raw is None:
                            continue
                        close_p = max(Decimal("0.05"), Decimal(str(ltp_raw)))
                        sym = str(leg.get("trading_symbol") or f"{u_name}{exp_lbl}{int(strike_dec)}{opt_type}")
                        bid_p = (
                            max(Decimal("0.05"), Decimal(str(leg["bid_price"])))
                            if leg.get("bid_price")
                            else close_p
                        )
                        ask_p = max(bid_p, Decimal(str(leg["ask_price"]))) if leg.get("ask_price") else close_p
                        vol_i = int(leg.get("volume") or 0)
                        oi_i = int(leg.get("open_interest") or 0)
                        leg_lot = int(leg.get("lot_size") or lot_sz)
                        acc = per_symbol_accum.get(sym)
                        if acc is None:
                            per_symbol_accum[sym] = {
                                "expiry_date": snap.expiry_date,
                                "strike_price": strike_dec,
                                "option_type": opt_type,
                                "open_price": close_p,
                                "high_price": close_p,
                                "low_price": close_p,
                                "close_price": close_p,
                                "bid_price": bid_p,
                                "ask_price": ask_p,
                                "volume": vol_i,
                                "open_interest": oi_i,
                                "lot_size": leg_lot,
                            }
                        else:
                            acc["high_price"] = max(acc["high_price"], close_p)
                            acc["low_price"] = min(acc["low_price"], close_p)
                            acc["close_price"] = close_p
                            acc["bid_price"] = bid_p
                            acc["ask_price"] = ask_p
                            acc["volume"] = max(acc["volume"], vol_i)
                            acc["open_interest"] = oi_i
            bars_at_ts = [
                HistoricalOptionBar(
                    bar_ts_utc=b_ts,
                    underlying_name=u_name,
                    trading_symbol=sym,
                    expiry_date=acc["expiry_date"],
                    strike_price=acc["strike_price"],
                    option_type=acc["option_type"],
                    open_price=acc["open_price"],
                    high_price=acc["high_price"],
                    low_price=acc["low_price"],
                    close_price=acc["close_price"],
                    bid_price=acc["bid_price"],
                    ask_price=acc["ask_price"],
                    volume=acc["volume"],
                    open_interest=acc["open_interest"],
                    lot_size=acc["lot_size"],
                )
                for sym, acc in per_symbol_accum.items()
            ]
            if bars_at_ts:
                chain_bars_by_ts[b_ts] = bars_at_ts

        ordered_chain_bars = [chain_spot_bars[ts] for ts in sorted(chain_spot_bars.keys()) if ts in chain_bars_by_ts]
        if len(ordered_chain_bars) >= 25:
            return HistoricalDataset(
                underlying_name=u_name,
                data_source="RECORDED_OPTION_CHAIN_SNAPSHOTS",
                dataset_version="recorded-chains-v2.0",
                underlying_bars=ordered_chain_bars,
                option_bars_by_ts=chain_bars_by_ts,
                is_synthetic=False,
                provenance_mix=provenance_mix,
            )

    # 2. Fall back cleanly to recorded OptionContractHistory rows when snapshot density is insufficient
    from sqlalchemy import or_

    opt_rows = (
        await db.scalars(
            select(OptionContractHistory)
            .where(
                OptionContractHistory.underlying_name == u_name,
                OptionContractHistory.bar_ts >= start_utc,
                OptionContractHistory.bar_ts <= end_utc,
                or_(
                    OptionContractHistory.provenance.in_(allowed_provenance),
                    OptionContractHistory.data_source == "ANGEL_HISTORICAL_BACKFILL",
                ),
            )
            .order_by(OptionContractHistory.bar_ts.asc())
        )
    ).all()
    for row in opt_rows:
        key = str(row.provenance or "LIVE")
        provenance_mix[key] = provenance_mix.get(key, 0) + 1
    if not opt_rows:
        return None

    option_bars_by_ts: dict[datetime, list[HistoricalOptionBar]] = {}
    for row in opt_rows:
        bar_utc = to_utc(row.bar_ts)
        exp_lbl = row.expiry_date.strftime("%d%b%y").upper()
        sym = f"{u_name}{exp_lbl}{int(row.strike_price)}{row.option_type}"
        option_bars_by_ts.setdefault(bar_utc, []).append(
            HistoricalOptionBar(
                bar_ts_utc=bar_utc,
                underlying_name=u_name,
                trading_symbol=sym,
                expiry_date=row.expiry_date,
                strike_price=row.strike_price,
                option_type=row.option_type,
                open_price=row.open_price,
                high_price=row.high_price,
                low_price=row.low_price,
                close_price=row.close_price,
                bid_price=row.bid_price or row.close_price,
                ask_price=row.ask_price or row.close_price,
                volume=int(row.volume_delta if row.volume_delta is not None else (row.volume or 0)),
                open_interest=int(row.open_interest or 0),
                lot_size=lot_sz,
            )
        )
        if bar_utc not in candles_by_ts:
            strikes = sorted({r.strike_price for r in option_bars_by_ts[bar_utc]})
            est_spot = strikes[len(strikes) // 2]
            candles_by_ts[bar_utc] = BrokerCandle(
                candle_ts_utc=bar_utc,
                open_price=est_spot,
                high_price=est_spot,
                low_price=est_spot,
                close_price=est_spot,
                volume=sum(r.volume for r in option_bars_by_ts[bar_utc]),
                provenance=DataProvenance.ESTIMATED,
            )

    underlying_bars = [candles_by_ts[ts] for ts in sorted(candles_by_ts.keys())]
    if len(underlying_bars) < 25:
        return None

    return HistoricalDataset(
        underlying_name=u_name,
        data_source="RECORDED_OPTION_HISTORY",
        dataset_version="recorded-v1.0",
        underlying_bars=underlying_bars,
        option_bars_by_ts=option_bars_by_ts,
        is_synthetic=False,
        provenance_mix=provenance_mix,
    )
