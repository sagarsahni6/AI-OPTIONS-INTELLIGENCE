# Backtesting Framework — AI Options Intelligence

## 1. Anti-Bias Safeguards

- **No Look-Ahead Bias**: `PointInTimeWindow` restricts bar visibility strictly to `bar_ts <= sim_ts_utc` and computes indicators/regimes sequentially on the rolling past slice.
- **No Future Instrument-Master Leakage**: Only option contracts with `expiry_date >= sim_date_ist` are visible at `sim_ts_utc`.
- **No Survivorship Bias**: Expired contracts remain in history and settle at intrinsic value on expiry at `15:30 IST`.
- **Realistic Fill & Cost Model**: Enforces bid/ask spread, configurable slippage bps, bar-volume participation cap, `15:15 IST` intraday square-off, and full Indian F&O statutory charges (Brokerage, STT, NSE Txn Fee, SEBI Fee, Stamp Duty, 18% GST).

## 2. Historical Option Data Sources

SmartAPI `getCandleData` does not serve expired historical option-chain snapshots. The framework supports:
- Standardized NSE F&O Bhavcopy / CSV imports (`parse_nse_option_csv`).
- Locally persisted `option_contract_history` snapshots.
- Deterministic `SYNTHETIC_BSM_REPLAY` fixtures strictly for offline/CI verification (never labeled as live historical exchange ticks).

## 3. Validation Suite

Every run records `data_source`, `dataset_version`, `software_version`, strategy parameters, cost/execution assumptions, In-Sample vs Out-of-Sample walk-forward split, parameter sensitivity, Monte Carlo resampling (`p5`/`p50`/`p95`), and underlying buy-and-hold benchmark comparison.
