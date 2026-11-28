# Trading Rules & Strategy Specification

## 1. Eligible Instruments & Styles

- **Underlyings**: NIFTY, BANKNIFTY, FINNIFTY, and NSE-eligible F&O stock options synced dynamically via `OpenAPIScripMaster.json`.
- **Styles**: Scalping (`max_holding_minutes <= 25`, tight spread `<= 1.5%`) and Intraday (mandatory `15:15 IST` square-off).
- **Defined-Risk Mandate**: Naked short options (`allow_naked_short=False`) and averaging down losers (`allow_averaging_losers=False`) are disabled by default.

## 2. Registered Strategies (`v1.0.0`)

- **Buying**: `LONG_CALL_MOMENTUM`, `LONG_PUT_MOMENTUM`, `VWAP_BREAKOUT_SCALP`, `BULL_CALL_SPREAD`, `BEAR_PUT_SPREAD`.
- **Defined-Risk Selling**: `BULL_PUT_SPREAD`, `BEAR_CALL_SPREAD`, `IRON_CONDOR`, `IRON_BUTTERFLY`.

## 3. Documented Scoring Formula (`0..100`)

1. Regime Compatibility (`0..25`)
2. Liquidity & Bid-Ask Spread Quality (`0..20`)
3. Reward-to-Risk Ratio (`0..20`)
4. Volatility Regime Fit (`0..15`)
5. Out-of-Sample Historical Expectancy & Profit Factor (`0..20`, neutral `10` baseline if unbacktested)

Candidates scoring `< 55.00`, failing liquidity minimums, or lacking regime alignment return `WAIT`.
