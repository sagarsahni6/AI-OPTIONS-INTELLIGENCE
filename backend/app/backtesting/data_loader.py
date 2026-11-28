from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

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


def parse_nse_option_csv(
    csv_text: str,
    *,
    underlying_name: str,
    lot_size: int = 75,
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


def generate_synthetic_historical_dataset(
    *,
    underlying_name: str = "NIFTY",
    start_date: date,
    end_date: date,
    lot_size: int = 75,
    base_spot: Decimal = Decimal("24400.00"),
) -> HistoricalDataset:
    """Deterministic multi-session BSM-priced historical dataset for backtest verification.

    Clearly labeled as SYNTHETIC_BSM_REPLAY — never disguised as real NSE historical ticks.
    """
    underlying_bars: list[BrokerCandle] = []
    option_bars_by_ts: dict[datetime, list[HistoricalOptionBar]] = {}

    day = start_date
    bar_idx = 0
    spot = float(base_spot)

    while day <= end_date:
        if day.weekday() < 5:
            # Weekly expiry Thursday on or after current day
            days_to_thu = (3 - day.weekday()) % 7
            expiry_dt = day + timedelta(days=days_to_thu)
            exp_label = expiry_dt.strftime("%d%b%y").upper()

            session_start_ist = datetime.combine(day, time(9, 15), tzinfo=IST)
            # 75 5-minute bars per NSE day (09:15 to 15:25 IST)
            for k in range(75):
                bar_ist = session_start_ist + timedelta(minutes=5 * k)
                bar_utc = bar_ist.astimezone(UTC)
                # Deterministic wave + directional trend
                delta_move = math.sin(bar_idx * 0.14) * 18.0 + (4.5 if (day.toordinal() % 2 == 0) else -2.5)
                o = spot
                c = max(1000.0, spot + delta_move)
                h = max(o, c) + 12.0
                low = min(o, c) - 12.0
                spot = c

                underlying_bars.append(
                    BrokerCandle(
                        candle_ts_utc=bar_utc,
                        open_price=Decimal(str(round(o, 2))),
                        high_price=Decimal(str(round(h, 2))),
                        low_price=Decimal(str(round(low, 2))),
                        close_price=Decimal(str(round(c, 2))),
                        volume=45000 + (k % 10) * 4000,
                        provenance=DataProvenance.BACKTEST,
                    )
                )

                atm = round(c / 50.0) * 50
                t_yrs = time_to_expiry_years(expiry_dt, as_of_utc=bar_utc)
                bars_here: list[HistoricalOptionBar] = []
                for step in (-100, -50, 0, 50, 100):
                    strike = float(atm + step)
                    for opt in ("CE", "PE"):
                        px, *_ = bsm_price_and_greeks(
                            spot=c,
                            strike=strike,
                            t_years=max(t_yrs, 1e-4),
                            volatility=0.16,
                            option_type=opt,
                        )
                        px_dec = max(Decimal("1.00"), Decimal(str(round(px, 2))).quantize(Decimal("0.05")))
                        spread = max(Decimal("0.10"), (px_dec * Decimal("0.006")).quantize(Decimal("0.05")))
                        bars_here.append(
                            HistoricalOptionBar(
                                bar_ts_utc=bar_utc,
                                underlying_name=underlying_name,
                                trading_symbol=f"{underlying_name}{exp_label}{int(strike)}{opt}",
                                expiry_date=expiry_dt,
                                strike_price=Decimal(str(int(strike))),
                                option_type=opt,
                                open_price=px_dec,
                                high_price=(px_dec * Decimal("1.03")).quantize(Decimal("0.05")),
                                low_price=max(Decimal("0.05"), (px_dec * Decimal("0.97")).quantize(Decimal("0.05"))),
                                close_price=px_dec,
                                bid_price=max(Decimal("0.05"), (px_dec - spread / 2).quantize(Decimal("0.05"))),
                                ask_price=(px_dec + spread / 2).quantize(Decimal("0.05")),
                                volume=25000,
                                open_interest=450000,
                                lot_size=lot_size,
                            )
                        )
                option_bars_by_ts[bar_utc] = bars_here
                bar_idx += 1
        day += timedelta(days=1)

    return HistoricalDataset(
        underlying_name=underlying_name,
        data_source="SYNTHETIC_BSM_REPLAY",
        dataset_version="bsm-replay-v1.0",
        underlying_bars=underlying_bars,
        option_bars_by_ts=option_bars_by_ts,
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
