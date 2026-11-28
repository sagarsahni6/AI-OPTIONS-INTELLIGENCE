# Risk Management Specification

## 1. Initial Capital & Defaults

- **Base Capital**: ₹50,000.00
- **Risk Per Trade**: `0.50%` default (₹250.00), `1.00%` maximum (₹500.00)
- **Daily Loss Limit**: `2.00%` (₹1,000.00) -> triggers `daily_lockout_triggered`
- **Weekly Loss Limit**: `4.00%` (₹2,000.00)
- **Max Simultaneous Positions**: `2`
- **Consecutive Loss Pause**: `2` consecutive losses
- **Max Open Exposure**: `40.00%` of capital

## 2. Position Sizing Formula

For long options:
```
Quantity = FLOOR(Max Permitted Trade Loss / (Premium Stop Distance * Lot Size + Charges)) * Lot Size
```
- Never rounds up to 1 lot if 1-lot risk exceeds trade budget (returns `0` and rejects trade).
- Enforces exchange `freeze_quantity` limits dynamically.

## 3. 15-Point Deterministic Check Pipeline

1. `R01_INSTRUMENT_VALID`
2. `R02_EXPIRY_VALID`
3. `R03_DATA_FRESHNESS`
4. `R04_BID_ASK_VALID`
5. `R05_ENTRY_PRICE_AND_RISK_STRUCTURE`
6. `R06_MAX_LOSS_CALCULATED`
7. `R07_POSITION_SIZE`
8. `R08_CAPITAL_AVAILABLE`
9. `R09_MARGIN_CHECK` (rejects estimated margin in live mode)
10. `R10_DAILY_LOSS_LIMIT`
11. `R11_OPEN_EXPOSURE_AND_WEEKLY`
12. `R12_EXISTING_POSITIONS`
13. `R13_CONSECUTIVE_LOSS_LIMIT`
14. `R14_EXPIRY_AND_EVENT_RISK` (`14:45 IST` expiry cutoff)
15. `R15_BROKER_KILL_SWITCH_COMPLIANCE`
