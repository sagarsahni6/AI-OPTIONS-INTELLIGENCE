# AI-OPTIONS-INTELLIGENCE Upgrade — Phase 3 Report

**Phase:** Phase 3 — Research Honesty & Real Backtest Engine  
**Status:** Complete (Paper Mode Preserved, Live Execution Disabled)  
**Target Branch:** `master`

---

## 1. Objectives & Deliverables

Phase 3 eliminates look-ahead bias, synthetic-by-default backtest illusions, naive option POP/EV approximations, and unvalidated strategy promotion so every backtest, signal, and live-eligible strategy reflects real NSE execution friction and recorded market structure.

### 1.1 Next-Bar Fills, Statutory Costs & Expiry-Day Margin Realism
- Rewrote `EventDrivenBacktester._simulate_bars` in [`simulator.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/backtesting/simulator.py) so signals evaluated on bar $t$ close queue a pending entry and execute at bar $t+1$ open/quote (`entry_fill_ts_utc` strictly after signal bar close), eliminating same-bar look-ahead bias.
- Enforced bid/ask-based fills with slippage, full Indian F&O statutory charges (brokerage Rs 20/order, STT 0.15% on sell premium, exchange/SEBI/GST), and `EXPIRY_SETTLEMENT` 0.15% exercise STT via [`calculate_option_exercise_stt`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/backtesting/charges.py) in [`charges.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/backtesting/charges.py).
- Integrated expiry-day `+2%` Extreme Loss Margin (ELM) calculation (`compute_expiry_day_elm_inr`) into backtest position sizing and margin checks.
- Emitted bar-level mark-to-market (`MTM`) equity curve points (`mtm_points_out`) so unrealized intra-trade equity excursions drive drawdown and bar-level return metrics rather than realized-only plateaus.

### 1.2 Recorded-Data Default & Explicit Synthetic Disclosure
- Upgraded [`data_loader.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/backtesting/data_loader.py) (`HistoricalDataset.is_synthetic`, `load_dataset_from_recorded_history`) to read **recorded `OptionChainSnapshot` rows primarily** (with fallback to `OptionContractHistory`, returning `data_source="RECORDED_OPTION_CHAIN_SNAPSHOTS"`), while marking `generate_synthetic_historical_dataset` explicitly with `is_synthetic=True`.
- Added shared [`_resolve_backtest_dataset`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/backtests.py) across [`backtests.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/backtests.py) (`/backtests`, `/backtests/compare`, `/backtests/calibrate-gamma-blast`) and [`strategies.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/strategies.py) (`/strategies/{strategy_id}/backtest`), defaulting to `data_source_mode="RECORDED_HISTORY"` with `allow_synthetic=False` and surfacing `is_synthetic` + `synthetic_warning` prominently in results.
- Added [`BacktestRun.is_synthetic`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/models/backtest.py) and [`BacktestMetric.deflated_sharpe_ratio`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/models/backtest.py) backed by idempotent Alembic migration [`20261218_0011_phase3_research_honesty.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/migrations/versions/20261218_0011_phase3_research_honesty.py).
- Updated [`types/v2.ts`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/frontend/src/types/v2.ts) and [`backtesting/page.tsx`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/frontend/src/app/backtesting/page.tsx) to default to `RECORDED_HISTORY`, require explicit synthetic opt-in, and render a prominent `SYNTHETIC REPLAY ONLY` banner when synthetic data is requested.

### 1.3 Purged Walk-Forward, Deflated Sharpe & Block-Bootstrap Monte Carlo
- Upgraded [`validation.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/backtesting/validation.py) with Bailey & López de Prado Deflated Sharpe Ratio ([`compute_deflated_sharpe_ratio`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/backtesting/validation.py)), MTM drawdown and bar-level MTM Sharpe/Sortino/DSR calculation (`compute_backtest_metrics`), and Circular Block-Bootstrap resampling (`run_monte_carlo_resampling` with `method="BLOCK_BOOTSTRAP"`).
- Implemented Purged Walk-Forward validation (`fit -> embargo -> test`) with explicit purge/embargo separation in [`calibration.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/backtesting/calibration.py) (`calibrate_gamma_blast_parameters`).

### 1.4 Implied Vol Surface Breakeven POP & Managed-Exit Outcome EV
- Implemented [`compute_surface_implied_pop_and_ev`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/analytics/payoff.py) and `SurfacePopEvResult` in [`payoff.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/analytics/payoff.py):
  - **Payoff-Breakeven POP:** integrates exact multi-leg terminal expiry payoff over the strike-interpolated implied vol surface terminal density with Breeden-Litzenberger skew adjustment.
  - **Managed-Exit EV:** propagates a multi-step binomial MTM barrier lattice anchored to model entry value, incorporating stop-loss, take-profit, holding-horizon exit, statutory charges, exercise STT near expiry, realized volatility, and signal-aligned physical drift.
- Wired [`compute_surface_implied_pop_and_ev`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/strategies/engine.py) into `StrategyEngine.generate_candidates` with deterministic minute-quantized `as_of_utc` / 0-DTE trading-hour time remaining and single-counted bid-ask slippage between [`engine.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/strategies/engine.py) and [`scoring.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/strategies/scoring.py).

### 1.5 Closed-Bar Signal Discipline
- Added [`split_closed_and_forming_bars`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/indicators/engine.py) and `IndicatorBundle` display metadata (`signal_bars_mode`, `forming_bar_excluded`, `forming_bar`) to [`indicators/engine.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/indicators/engine.py), gated by [`enforce_closed_bars_for_signals=True`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/core/config.py).
- Wired `closed_bars_only` across [`AnalyticsService`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/analytics/service.py) (with +1 bar fetch when closed-bar trimming excludes a forming candle), [`analytics.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/analytics.py), [`strategies/engine.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/strategies/engine.py), and [`equity_delivery/scanner.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/equity_delivery/scanner.py).

### 1.6 Strategy Shadow Mode & Promotion Gate
- Added `lifecycle_mode` (`"SHADOW"`), `live_eligible` (`False`), `promoted_at`, and `shadow_metrics` to [`StrategyVersion`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/models/strategy.py), backed by settings [`strategy_shadow_min_days=28`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/core/config.py), `strategy_shadow_min_trades=30`, `strategy_shadow_max_divergence_pct=30.0`, and `strategy_enforce_promotion_gate=False`.
- Implemented [`promotion.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/strategies/promotion.py) (`evaluate_strategy_shadow_promotion`, `promote_strategy_to_live`, `list_strategy_shadow_statuses`, `assert_strategy_live_eligible`), exposed `GET /api/v1/strategies/shadow-status` and `POST /api/v1/strategies/{strategy_code}/promote` in [`strategies.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/strategies.py), and integrated `assert_strategy_live_eligible` into [`ProposalApprovalService.create_proposal`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/execution/approval_service.py).

---

## 2. Verification Summary (Run After Final Edit)

| Check | Command / Scope | Result |
|---|---|---|
| Full backend test suite | `backend/.venv/Scripts/pytest.exe -q --tb=short` | **168 passed** (`0 failed`) |
| Phase 3 safety tests | `backend/tests/safety/test_phase3_research_honesty.py` | **Passed** (included in 168) |
| Chaos-day verification | `backend/.venv/Scripts/python.exe scripts/chaos_day_test.py` | **5/5 scenarios passed** |
| Backend & worker lint | `ruff check . ../workers` + `scripts/chaos_day_test.py` | **All checks passed** |
| Dependency lock check | `uv lock --check` | **Resolved 117 packages in 1ms** |
| Vulnerability audit | `pip-audit --desc` | **No known vulnerabilities found** |
| Alembic migration head | `alembic heads` | **`20261218_0011 (head)`** |
| Frontend typecheck | `cd frontend && npm run typecheck` | **0 errors** |

---

## 3. Operational Defaults Verified Unchanged
- `TRADING_MODE=PAPER`
- `LIVE_EXECUTION_ENABLED=false`
- `EQUITY_DELIVERY_LIVE_ENABLED=false`
- `BROKER_ADAPTER=mock`
