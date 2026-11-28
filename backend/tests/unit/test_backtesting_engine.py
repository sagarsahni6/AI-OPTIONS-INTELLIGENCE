from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from app.backtesting.charges import calculate_option_trade_charges
from app.backtesting.data_loader import (
    PointInTimeWindow,
    generate_synthetic_historical_dataset,
    parse_nse_option_csv,
)
from app.backtesting.simulator import BacktestConfig, EventDrivenBacktester


def test_indian_statutory_option_charges_calculation() -> None:
    buy_charges = calculate_option_trade_charges(side="BUY", price=Decimal("100.00"), quantity=75)
    sell_charges = calculate_option_trade_charges(side="SELL", price=Decimal("120.00"), quantity=75)

    assert buy_charges.brokerage_inr == Decimal("20.00")
    assert buy_charges.stt_inr == Decimal("0.00")
    assert buy_charges.stamp_duty_inr > Decimal("0.00")

    assert sell_charges.stt_inr > Decimal("0.00")
    assert sell_charges.stamp_duty_inr == Decimal("0.00")
    assert sell_charges.total_charges_inr > buy_charges.total_charges_inr


def test_point_in_time_window_prevents_lookahead_and_future_expiry_leakage() -> None:
    ds = generate_synthetic_historical_dataset(
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 6),
    )
    pit = PointInTimeWindow(ds)
    mid_ts = ds.underlying_bars[50].candle_ts_utc
    bars = pit.bars_until(mid_ts)
    assert all(b.candle_ts_utc <= mid_ts for b in bars)
    assert len(bars) == 51

    # Verify expired contracts are excluded at a later timestamp
    opts = pit.visible_option_contracts(mid_ts)
    assert len(opts) > 0
    later_ts = mid_ts + timedelta(days=14)
    assert pit.visible_option_contracts(later_ts) == []


def test_nse_csv_option_parser_and_reproducible_simulation() -> None:
    ts_str = datetime(2026, 11, 2, 4, 0, tzinfo=UTC).isoformat()
    csv_text = (
        "bar_ts,trading_symbol,expiry_date,strike_price,option_type,open,high,low,close,volume,open_interest\n"
        f"{ts_str},NIFTY05NOV2624500CE,2026-11-05,24500,CE,140,145,138,142,12000,300000\n"
    )
    parsed = parse_nse_option_csv(csv_text, underlying_name="NIFTY", lot_size=75)
    assert len(parsed) == 1
    assert parsed[0].strike_price == Decimal("24500")

    ds = generate_synthetic_historical_dataset(
        underlying_name="NIFTY",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 10),
    )
    bt = EventDrivenBacktester()
    cfg = BacktestConfig(start_date=date(2026, 11, 2), end_date=date(2026, 11, 10))
    trades1, metrics1, _ = bt.simulate(ds, cfg)
    trades2, metrics2, _ = bt.simulate(ds, cfg)

    assert len(trades1) == len(trades2)
    assert metrics1["net_pnl_inr"] == metrics2["net_pnl_inr"]
