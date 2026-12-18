# AI-OPTIONS-INTELLIGENCE Upgrade — Phase 4 Report

**Phase:** Phase 4 — Profit Machinery  
**Status:** Complete (Paper Mode Preserved, Live Execution Disabled)  
**Target Branch:** `master`

---

## 1. Objectives & Deliverables

Phase 4 adds deterministic expectancy filtering, three-sleeve capital allocation, IV-regime and macro-event gating, drawdown-ladder sizing controls, portfolio-level Greeks/stress ceilings, disciplined premium/0DTE/monthly exit rules, AI agent calibration with CI prompt guardrails, and weekly/monthly/tax reporting.

### 1.1 Net-Expectancy Gate (`R16_NET_EXPECTANCY`)
- Added [`compute_strategy_expectancy_stats`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/profit_gates.py#L195) and [`evaluate_net_expectancy_hurdle`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/profit_gates.py#L305) in [`profit_gates.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/profit_gates.py).
- Every candidate trade is evaluated after full statutory/slippage costs and must meet expected value $\ge 0.15 \times \text{max\_loss}$ using strategy shadow/backtest win-rate and avg-win/avg-loss outcomes when sufficient history exists (or the managed-exit cost-adjusted EV fallback).
- Enforced inside [`DeterministicRiskEngine`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/engine.py) (`R16_NET_EXPECTANCY`), [`scoring.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/strategies/scoring.py), and [`strategies/engine.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/strategies/engine.py).

### 1.2 Three-Sleeve Portfolio, IV-Regime Gating & Macro Event Blackout (`R17_SLEEVE_IV_AND_HEAT`)
- Implemented three deterministic portfolio sleeves in [`classify_strategy_sleeve`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/profit_gates.py#L123) and `SLEEVE_BUDGET_LIMITS`:
  - **`CORE_PREMIUM`** (monthly condors/credit spreads): `50–60%` of risk budget.
  - **`WEEKLY_THETA`** (Tuesday NIFTY defined-risk): `20–30%` of risk budget.
  - **`DIRECTIONAL`** (debit spreads/calendars): `15–25%` of risk budget.
- Enforced IV-Percentile (`IVP`) regime sizing via [`evaluate_iv_regime_gate`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/profit_gates.py#L327): `IVP > 60` permits full short-vol size (`1.00x`), `30 <= IVP <= 60` scales short-vol size to `0.50x`, and `IVP < 30` restricts new trades to debit/long-vol structures only (`short-vol blocked`).
- Enforced 2-day RBI/FOMC/Budget short-vol blackout via [`evaluate_short_vol_event_blackout`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/profit_gates.py#L388) unless explicitly tagged as an event structure.

### 1.3 Sizing, Fractional Kelly, Portfolio Heat, Drawdown Ladder & Next-Session Loosening
- Updated [`sizing.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/sizing.py) (`calculate_kelly_and_vix_adjusted_lots`) with `0.5%` premium / `1.0%` debit / `0.5%` 0DTE risk defaults and fractional Kelly capped at $\le \frac{1}{4}$ Kelly (non-positive Kelly sizes to `0` lots / no trade).
- Implemented cumulative portfolio heat $\le 6\%$ via [`compute_portfolio_heat_summary`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/profit_gates.py#L500), counting correlated short-vol clusters without double-diversification relief.
- Added [`compute_drawdown_ladder_state`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/profit_gates.py#L444): `-2%` day $\rightarrow 0.5\times$ size, `-3%` day $\rightarrow$ stop day, `-6%` week $\rightarrow$ stop week, and `-10%` peak equity drawdown latched at `0.5x` size until recovery above `-5%` (`peak_equity_inr`, `peak_drawdown_halved` in [`models/risk.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/models/risk.py) and Alembic migration [`20261218_0012_phase4_profit_machinery.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/migrations/versions/20261218_0012_phase4_profit_machinery.py)).
- Implemented next-session deferral for any loosened risk limits ([`detect_loosened_risk_limits`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/profit_gates.py#L776), [`apply_due_risk_limit_updates`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/profit_gates.py#L848), [`api/v1/risk.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/risk.py)).

### 1.4 Portfolio Greeks, Multi-Scenario Stress Panel & Exit Discipline (`R18` / `R19`)
- Added net delta/gamma/vega/theta limits and [`evaluate_portfolio_stress_panel`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/profit_gates.py#L660) (`±2/3/5%` spot shocks, `+10` IV points, and `2.25x` gap-through-stop shock) under `R18_PORTFOLIO_GREEKS_AND_STRESS` and `/api/v1/portfolio/heatmap` ([`portfolio.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/portfolio.py)).
- Added [`exit_discipline.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/exit_discipline.py) (`evaluate_premium_exit_discipline`, `evaluate_monthly_roll_exit`, `evaluate_0dte_flatten_due`), enforcing:
  - Premium `50%` credit take-profit, `2x` credit (`-1x` credit net MTM) hard stop, short-strike touch, and short-leg delta `> 0.30` exit/adjustment.
  - Monthly DTE $\le 21$ roll exit (`entry_dte >= 25`).
  - `0DTE` `13:30 IST` entry cutoff (`NSE_0DTE_ENTRY_CUTOFF`), `15:15 IST` mandatory flatten (`NSE_0DTE_FLATTEN`), and dedicated `<= 0.5%` equity risk budget (`R19_DRAWDOWN_AND_0DTE_DISCIPLINE`) across [`PaperTradingEngine`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/paper_trading/engine.py), [`auto_trader.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/paper_trading/auto_trader.py), and [`live_monitor.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/execution/live_monitor.py), while keeping the 4-stage directional profit lock intact.

### 1.5 AI Agent Scorecards, Golden-Set CI Gate & Profit/Tax Reporting
- Added realized-outcome scoring per agent in [`learning.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/ai/learning.py), demoting sub-baseline agents (`hit_rate < 50%` over $\ge 15$ calls or veto precision `< 45%`) to `ADVISORY_ONLY` (vetoes stripped in [`pipeline.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/ai/orchestration/pipeline.py)) and exposing `GET /api/v1/ai/agents/scorecards` ([`api/v1/ai.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/ai.py)).
- Added semver prompt-manifest and fail-closed normalization evaluation in [`prompt_eval.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/ai/evals/prompt_eval.py), tested via [`test_ai_prompt_golden_eval.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/tests/safety/test_ai_prompt_golden_eval.py) and gated in [`.github/workflows/ci.yml`](file:///c:/Users/USER01/.github/workflows/ci.yml).
- Implemented [`reporting.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/analytics/reporting.py) and [`reports.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/reports.py):
  - `GET /api/v1/reports/weekly` (expectancy by strategy & regime, slippage, cost ratio `< 25%` target, rule adherence)
  - `GET /api/v1/reports/monthly-resize/preview` & `POST /api/v1/reports/monthly-resize`
  - `GET /api/v1/reports/tax-export?format=json|csv` (Indian F&O Sec 43(5) summary + ICAI turnover)

---

## 2. Verification Summary (Run After Final Edit)

| Check | Command / Scope | Result |
|---|---|---|
| Full backend test suite | `backend/.venv/Scripts/pytest.exe -q --tb=short` | **175 passed** (`0 failed`, 4 warnings, 249.42s) |
| Phase 4 profit machinery tests | `backend/tests/safety/test_phase4_profit_machinery.py` & `test_ai_prompt_golden_eval.py` | **Passed** (included in 175) |
| Chaos-day verification | `backend/.venv/Scripts/python.exe scripts/chaos_day_test.py` | **5/5 scenarios passed** |
| Backend & worker lint | `ruff check . ../workers` + `scripts/chaos_day_test.py` | **All checks passed** |
| Dependency lock check | `uv lock --check` | **Resolved 117 packages in 0.96ms** |
| Vulnerability audit | `pip-audit --desc` | **No known vulnerabilities found** |
| Alembic migration head | `alembic heads` | **`20261218_0012 (head)`** |
| Frontend typecheck | `cd frontend && npm run typecheck` | **0 errors** |

---

## 3. Operational Defaults Verified Unchanged
- `TRADING_MODE=PAPER`
- `LIVE_EXECUTION_ENABLED=false`
- `EQUITY_DELIVERY_LIVE_ENABLED=false`
- `BROKER_ADAPTER=mock`
