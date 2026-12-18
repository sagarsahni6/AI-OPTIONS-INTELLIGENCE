# Phase 6 Upgrade Report — Edge, Execution, Intelligence, Control & Research

**Commit Baseline:** Follows Phase 5 (`4f166e7`).  
**Safety Invariant Preserved:** Live execution remains **OFF by default** (`TRADING_MODE=PAPER`, `LIVE_EXECUTION_ENABLED=false`, `EQUITY_DELIVERY_LIVE_ENABLED=false`, `BROKER_ADAPTER=mock`). All Phase 0–5 deterministic risk, SEBI algo compliance, hash-bound approval, and shadow-gate controls remain intact.

---

## Summary of Deliverables by Workstream

### 6A — Edge
1. **IV Percentile / VRP Dashboard & Auto-Gating**
   - *Files*: `backend/app/volatility/vrp.py`, `backend/app/api/v1/analytics.py` (`GET /analytics/vrp-dashboard`), `frontend/src/app/option-chain/page.tsx`.
   - *Profit Term*: `EDGE_AND_BLOW_UPS`
   - *Behavior*: Computes multi-expiry and strike-bucket (`DEEP_OTM_PUT`, `OTM_PUT`, `ATM`, `OTM_CALL`, `DEEP_OTM_CALL`) Variance Risk Premium (`IV - HV_20`), real DB-backed `IVP`/`IVR` from `VolatilitySnapshot`, and exposes Phase 4 short-vol gating state (`full_min_ivp`, `half_min_ivp`, size multiplier).
   - *Kill Criterion*: Short-vol net expectancy `< 0` over `>= 30` closed trades when `IVP > 60`.

2. **SVI Vol Surface Fit & Wing Mispricing Signals**
   - *Files*: `backend/app/volatility/svi.py`, `backend/app/option_chain/analyzer.py`, `backend/app/strategies/engine.py`, `frontend/src/app/option-chain/page.tsx`.
   - *Profit Term*: `EDGE_AND_SIZE`
   - *Behavior*: Fits bounded Gatheral SVI total variance (`scipy.optimize.least_squares` with Durrleman non-negativity penalty) per expiry across log-moneyness `k = ln(K/F)`, flags wing deviations `>= svi_wing_mispricing_threshold_pts` (`RICH_WING_SELL` / `CHEAP_WING_BUY`), and populates fitted `surface_iv_by_strike` prior to surface-implied POP/EV pricing.
   - *Kill Criterion*: Skew/calendar trades fail `R16 >= 0.15x` net expectancy over `>= 25` closed shadow trades.

3. **GEX v2 Dealer Positioning, Interpolated Gamma-Flip & Outcome Validation Gate**
   - *Files*: `backend/app/option_chain/gex_v2.py`, `backend/app/api/v1/analytics.py` (`GET /analytics/gex-v2`), `frontend/src/app/option-chain/page.tsx`.
   - *Profit Term*: `EDGE_AND_BLOW_UPS`
   - *Behavior*: Computes strike-level dealer GEX (Cr), linearly interpolated `gamma_flip_level`, `dealer_regime` (`POSITIVE_GAMMA_PINNING` / `NEGATIVE_GAMMA_ACCELERATION` / `TRANSITION_ZONE`), `intraday_bias_signal`, and 0DTE wing walls. Remains telemetry-only (`may_gate_trades=False`) until `evaluate_gex_v2_outcome_validation` confirms `>= 20` recorded positive-expectancy `TradeJournal` outcomes (automatically revoking with `status="KILLED"` if expectancy turns `<= 0`).
   - *Kill Criterion*: Post-validation GEX-aligned net expectancy `<= 0` over `>= 20` recorded outcomes.

4. **Tuesday 0DTE Playbook**
   - *Files*: `backend/app/strategies/zero_dte.py`, `backend/app/api/v1/strategies.py` (`GET /strategies/tuesday-0dte`), `frontend/src/app/strategy-lab/page.tsx`.
   - *Profit Term*: `FREQUENCY_AND_BLOW_UPS`
   - *Behavior*: Enforces defined-risk 4-leg structures only (`IRON_FLY`, `IRON_CONDOR`, `MAX_PAIN_IRON_FLY`, `EXPIRY_ZERO_DTE_DECAY`), expiry-day ELM margin estimation (`compute_expiry_day_elm_inr`), `13:30` IST entry cutoff blocker, `15:15` IST flatten deadline metadata, `<= 0.50%` zero-DTE capital budget check, and per-trade net Gamma / Theta ratio.
   - *Kill Criterion*: 0DTE net expectancy `< 0` over `>= 20` Tuesday expiry sessions or `> 0.5%` risk budget breach.

5. **Macro & Earnings Event Engine**
   - *Files*: `backend/app/intel/event_engine.py`, `backend/app/execution/approval_service.py`, `backend/app/api/v1/risk.py` (`GET /risk/event-decisions`).
   - *Profit Term*: `BLOW_UPS_AND_EDGE`
   - *Behavior*: Evaluates active `MarketEventEntry` rows (RBI/FOMC/CPI/Budget/earnings) for day-of hard blocks (`R14_EXPIRY_AND_EVENT_RISK`), 2-day short-vol blackouts, `0.5x` automatic position-size halving on allowed directional/hedged structures, and post-catalyst IV-crush eligibility. Every decision is persisted to `AuditLog` (`EVENT_ENGINE_DECISION`) and `RiskEvent` citing the exact causing `calendar_entry_id`s.
   - *Kill Criterion*: Unlogged event override or event-window drawdown `>= 3%` in a single catalyst.

6. **Stock F&O Momentum Scanner (Risk-Engine Gated)**
   - *Files*: `backend/app/strategies/stock_fno_scanner.py`, `backend/app/api/v1/strategies.py` (`GET /strategies/stock-fno-scan`), `frontend/src/app/strategy-lab/page.tsx`.
   - *Profit Term*: `FREQUENCY_AND_EDGE`
   - *Behavior*: Reuses `EquityDeliveryScanner` multi-factor equity research signals across scrip-master-verified `OPTSTK` underlyings to construct defined-risk vertical spreads/momentum contracts and routes every candidate strictly through `DeterministicRiskEngine.evaluate(...)` (enforcing `R01`–`R20` including kill switch, data quality, correlation cluster, and net expectancy).
   - *Kill Criterion*: Stock F&O cohort trailing 30-trade expectancy `< 0` or cost ratio `>= 25%`.

---

### 6B — Execution
7. **Rule-Based Adjustment Engine**
   - *Files*: `backend/app/execution/adjustment_engine.py`, `backend/app/api/v1/trading.py` (`GET /trading/adjustments/candidates`, `POST /trading/adjustments/backtest`, `POST /trading/adjustments/{basket_id}/stage-proposal`).
   - *Profit Term*: `BLOW_UPS_AND_EDGE`
   - *Behavior*: Scans open short-vol baskets using Phase 4 `evaluate_premium_exit_discipline` (`ROLL_TESTED_SIDE`, `DELTA_BREACH_HEDGE`, `TWO_X_CREDIT_LOSS`), blocks live adjustment staging unless `backtest_adjustment_rule` evidence is recorded in `SystemSetting("adjustment_rule_backtests")` (`ADJUSTMENT_NOT_BACKTESTED`), and stages hash-bound multi-leg marketable-`LIMIT` approval proposals.
   - *Kill Criterion*: Adjusted basket worst-case drawdown exceeds unadjusted backtest baseline.

8. **Second Broker (`ZerodhaKiteAdapter`) Failover & Fail-Closed Quote Cross-Check**
   - *Files*: `backend/app/brokers/zerodha_kite/{__init__.py,client.py}`, `backend/app/brokers/factory.py`, `backend/app/api/v1/market.py` (`GET /market/quote-crosscheck`), `backend/app/api/v1/system.py`, `backend/app/core/config.py`, `.env.example`.
   - *Profit Term*: `BLOW_UPS_AND_SLIPPAGE`
   - *Behavior*: Implements all `BrokerAdapter` abstract methods behind shared Redis/local SEBI OPS limiters with MARKET/IOC order types strictly prohibited (`ALGO_ORDER_TYPE_FORBIDDEN`) and injectable `httpx.AsyncBaseTransport` for hermetic testing. Maintains single-active-router semantics (`"mock" | "angel_one" | "zerodha_kite"`) and provides `cross_check_broker_quotes`, failing closed with `BROKER_QUOTE_DISAGREEMENT` or `BROKER_QUOTE_CROSSCHECK_ERROR` whenever primary/secondary LTPs diverge `> quote_crosscheck_max_divergence_pct` or fail.
   - *Kill Criterion*: Unreconciled cross-broker divergence `> 1.5%` during active order entry.

---

### 6C — Intelligence
9. **Case-Based Trade-Memory Retrieval with Mandatory Citations**
   - *Files*: `backend/app/ai/memory.py`, `backend/app/ai/schemas/analysis.py`, `backend/app/ai/orchestration/pipeline.py`.
   - *Profit Term*: `EDGE_AND_BLOW_UPS`
   - *Behavior*: Ranks historical `TradeJournal` baskets matched by regime, `IVP`, sleeve, and symbol; anchors each analog to the closest recorded `OptionChainSnapshot` (`OCS-...`), excludes external tips (`external_tips_excluded=True`), and enforces grounded `cited_trade_ids` (`TJ-...`) via `_apply_grounded_trade_citations` on `AgentOutputEnvelope`.
   - *Kill Criterion*: Agents citing ungrounded IDs or maintaining veto precision `< 45%` are demoted to `ADVISORY_ONLY`.

10. **Adaptive 3-Sleeve Regime Allocator (`TREND` / `RANGE` / `VOL_EXPANSION`)**
    - *Files*: `backend/app/regimes/allocator.py`, `backend/app/api/v1/analytics.py` (`GET /analytics/regime-allocator`, `POST /analytics/regime-allocator/promote`).
    - *Profit Term*: `EDGE_AND_SIZE`
    - *Behavior*: Maps granular regimes into `TREND`, `RANGE`, and `VOL_EXPANSION` and allocates risk budgets strictly inside Phase 4 `SLEEVE_BUDGET_LIMITS`. Classifier upgrades are gated fail-closed (`CLASSIFIER_SHADOW_PROOF_REQUIRED`) until `>= 28` days and `>= 30` closed shadow trades demonstrate positive expectancy improvement over baseline.
    - *Kill Criterion*: Shadow allocator expectancy `<=` fixed baseline expectancy.

---

### 6D — Control & Money
11. **Single-Screen Unified Risk Cockpit**
    - *Files*: `backend/app/api/v1/risk.py` (`GET /risk/cockpit`), `frontend/src/app/risk/page.tsx`.
    - *Profit Term*: `BLOW_UPS`
    - *Behavior*: Aggregates net Portfolio Greeks (`delta`, `gamma`, `vega`, `theta`), `-3%` spot / `+10` vol pts crash stress matrix, `DailyRiskSnapshot` margin utilization trajectory, drawdown ladder tier & multiplier, Phase 5 scaling ladder summary, and MFA-protected kill-switch / safety-review controls in one terminal panel.
    - *Kill Criterion*: Manual kill-switch deactivation or live safety-review clear permitted without fresh `<= 5m` MFA step-up.

12. **Mobile MFA Approvals & Action-Linked Telegram Alerts**
    - *Files*: `backend/app/api/v1/approvals.py`, `backend/app/notifications/telegram.py`, `backend/app/api/v1/notifications.py`, `frontend/src/app/approvals/page.tsx`.
    - *Profit Term*: `BLOW_UPS`
    - *Behavior*: Enforces `require_fresh_mfa` on BOTH `POST /approvals/{id}/approve` and `POST /approvals/{id}/reject`; attaches `mobile_review` (`max_loss_inr`, `max_profit_inr`, `net_expectancy_inr`, `expectancy_to_max_loss_ratio`, `breakevens`, `payoff_preview`) to proposal payloads; provides inline TOTP `POST /auth/mfa/step-up` and `?proposal_id=` deep-link focus on `/approvals`; replaces one-tap approval buttons in Telegram with MFA review links (`url` button for HTTPS or review code link for localhost) and explicitly blocks chat-tap approval webhooks (`MFA_STEP_UP_REQUIRED`).
    - *Kill Criterion*: Any live proposal approval or rejection completed without fresh `<= 5m` MFA verification.

13. **Journal Hourly Analytics & Broker-Reconciled Sec 43(5) Tax Pack**
    - *Files*: `backend/app/analytics/reporting.py`, `backend/app/api/v1/reports.py` (`GET /reports/journal-analytics`, `GET /reports/tax-export`), `frontend/src/app/journal/page.tsx`.
    - *Profit Term*: `COSTS_AND_SLIPPAGE`
    - *Behavior*: Computes expectancy by strategy, regime, and IST hour-of-day (`09:00-10:00 IST`..`15:00-16:00 IST`) with `< 25%` cost-ratio target tracking; reconciles India Income-Tax Sec 43(5) non-speculative F&O business P&L & ICAI turnover against broker `Execution`/`BrokerOrder` charges (`broker_reconciliation`); supports authenticated CSV export from `/journal`.
    - *Kill Criterion*: Weekly total costs (charges + slippage) `>= 25%` of gross P&L.

---

### 6E — Research & Governance
14. **Strategy Lab Interactive Payoff Builder, What-If Greeks Simulator, Send-to-Shadow & Governance Registry**
    - *Files*: `backend/app/api/v1/strategies.py` (`POST /strategies/simulate-payoff`, `POST /strategies/send-to-shadow`), `backend/app/analytics/phase6_governance.py`, `backend/app/api/v1/risk.py` (`GET /risk/phase6-governance`), `frontend/src/app/strategy-lab/page.tsx`, `frontend/src/types/v2.ts`.
    - *Profit Term*: `EDGE_AND_SIZE`
    - *Behavior*: Computes BSM multi-leg shocked MTM, net Delta/Gamma/Theta/Vega across custom spot shock %, IV shock pts, and DTE decay; queues Lab builds strictly into `SHADOW_QUEUED` (`execution_mode="SHADOW"`, `is_live_eligible=False`) without altering Phase 3/5 promotion gates; exposes live feature hypotheses, measurements, and kill criteria via `/risk/phase6-governance`.
    - *Kill Criterion*: Custom Lab strategy bypasses SHADOW promotion gates into live trading.

---

## Observed Verification Results (Post-Final-Edit)
- **Backend Full Test Suite** (`cd backend && .\.venv\Scripts\pytest.exe -q --tb=short`): **193 passed**, 0 failed (`4 warnings`, `291.30s`), including all 12 dedicated Phase 6 tests in `backend/tests/safety/test_phase6_features.py`.
- **Lint (`ruff`)**: `cd backend && .\.venv\Scripts\ruff.exe check . ../workers` -> **All checks passed!** (`exit 0`); `.\.venv\Scripts\ruff.exe check --config pyproject.toml ../scripts/chaos_day_test.py` -> **All checks passed!** (`exit 0`).
- **Alembic Schema Heads** (`cd backend && .\.venv\Scripts\alembic.exe heads`): `20261218_0013 (head)` (single clean head).
- **Dependency Lock** (`uv lock --check`): `Resolved 117 packages` (`exit 0`).
- **Vulnerability Audit** (`backend\.venv\Scripts\pip-audit.exe --desc`): `No known vulnerabilities found` (`exit 0`).
- **Chaos-Day Failure Injection** (`backend\.venv\Scripts\python.exe scripts/chaos_day_test.py`): **5/5 scenarios PASSED** (`ALL CHAOS-DAY VERIFICATION SCENARIOS PASSED`, `exit 0`).
- **Frontend TypeScript Check** (`cd frontend && npm run typecheck`): **0 errors** (`tsc --noEmit`, `exit 0`).
