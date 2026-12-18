# AI-OPTIONS-INTELLIGENCE Upgrade — Phase 2 Report

**Phase:** Phase 2 — Data Layer + ML Integrity  
**Status:** Complete (Paper Mode Preserved, Live Execution Disabled)  
**Target Branch:** `master`

---

## 1. Objectives & Deliverables

Phase 2 replaces sample/proxy data and unverified ML state with durable high-frequency market persistence, deterministic data-quality safeguards, corporate-action & macro-event calendar protections, pinned ML runtime reproducibility, strict SHA-256 verification, and fail-closed shadow/promotion governance.

### 2.1 SmartWebSocketV2 Tick Persistence, 1-Minute Option Chains & WS Token Budget
- Added hard SmartWebSocketV2 session budget enforcement (`MAX_WS_TOKENS_PER_SESSION = 1000`, `ws_max_tokens_per_session = 1000`) via [`enforce_ws_token_budget`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/market_data/tick_store.py) in [`AngelOneLiveStreamer`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/market_data/ingestion/streamer.py) and [`workers/market_stream.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/workers/market_stream.py), plus `BFO` exchange mapping in [`websocket.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/brokers/angel_one/websocket.py).
- Built thread-safe [`AsyncTickBatchWriter`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/market_data/tick_store.py) and [`persist_normalized_ticks`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/market_data/tick_store.py) to persist live normalized SmartWebSocketV2 ticks directly into `market_ticks` (`MarketTick`) on timed/batch flushes and shutdown.
- Upgraded [`recorder.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/market_data/recorder.py), [`main.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/main.py), [`market_data_worker.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/workers/market_data_worker.py), and [`celery_app.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/workers/celery_app.py) to capture **1-minute (`1m`) `OptionChainSnapshot`**, `1m` `OptionContractHistory`, per-contract `GreeksSnapshot`, and aligned spot `1m`/`5m` `MarketCandle` bars across `NIFTY`, `BANKNIFTY`, `FINNIFTY`, and `stock_fno_watchlist_symbols` via `workers.market.record_1m_option_chain`.

### 2.2 Greeks/IV History & Per-Symbol Data Quality Scoring (R03 / R04)
- Extended `VolatilitySnapshot` ([`analytics.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/models/analytics.py)) and [`AnalyticsService`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/analytics/service.py) with `iv_rank`, `near_expiry_iv`, `next_expiry_iv`, `term_structure_slope`, `iv_skew_25d`, `call_25d_iv`, and `put_25d_iv`, plus [`GET /api/v1/analytics/volatility/history`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/analytics.py) for historical IVR/IVP, term structure, skew, and Greeks sample counts.
- Implemented [`scoring.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/market_data/quality/scoring.py) (`score_quote_continuity_and_book`, `compute_symbol_data_quality`, `SymbolDataQualityScore`) scoring freshness (0–40), intra-session bar continuity/gaps (0–30), and L1/L2 order-book integrity (0–30), flagging crossed bid/ask (`CROSSED_BID_ASK`), zero/missing quotes (`ZERO_BID_OR_ASK`), inverted book depth (`DEPTH_INVERTED`), stale feeds (`STALE_QUOTE`), and gap degradation (`GAP_DEGRADED`).
- Exposed [`GET /api/v1/market/quality/{symbol}`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/market.py) and wired fail-closed quality checks into [`DeterministicRiskEngine`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/engine.py) (`R03_DATA_FRESHNESS` & `R04_BID_ASK_VALID`) across paper trading, approval/live execution, and equity delivery paths.

### 2.3 Nightly Candle Backfill, Corporate Actions & Economic Calendar (R14)
- Added `MarketCandle.adjustment_factor_applied` and `CorporateAction` ORM model ([`market.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/models/market.py)) backed by Alembic migration [`20261218_0010_phase2_data_ml_integrity.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/migrations/versions/20261218_0010_phase2_data_ml_integrity.py).
- Built idempotent split/bonus/dividend adjustments in [`corporate_actions.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/market_data/corporate_actions.py) (`apply_corporate_actions_to_bars`, `upsert_corporate_action`, `apply_pending_corporate_actions`) and rate-limit aware nightly backfill in [`backfill.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/market_data/backfill.py) scheduled via `workers.market.nightly_backfill` plus REST endpoints under [`market.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/market.py).
- Added [`economic_events.json`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/core/data/economic_events.json) (RBI MPC, FOMC, CPI, Union Budget, earnings) and synced it into `MarketEventEntry` (`affected_symbols`, `source`) via [`intel/service.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/intel/service.py) (`sync_economic_events_calendar`, symbol-scoped `is_event_risk_active`), [`POST /api/v1/intel/events/sync-calendar`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/intel.py), and [`angel_session_worker.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/workers/angel_session_worker.py), wired directly into `R14_EXPIRY_AND_EVENT_RISK`.
- Fixed a latent `R14_EXPIRY_AND_EVENT_RISK` edge case in [`engine.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/engine.py) so cash-equity CNC orders (`is_equity_cash=True`) are exempt from the `14:45 IST` F&O expiry cutoff while still enforcing scheduled event blackouts.

### 2.4 ML Integrity: Version Pinning, SHA-256 Verification, Option-Chain Labels & Promotion Gate
- Pinned exact ML stack versions (`scikit-learn==1.9.1`, `lightgbm==4.7.0`, `joblib==1.6.0`) and Python `<3.12,>=3.11` in [`pyproject.toml`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/pyproject.toml) and [`uv.lock`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/uv.lock) so committed artifacts unpickle with zero version warnings.
- Updated [`ml/models.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/ml/models.py) to verify `.joblib` SHA-256 digests (`compute_file_sha256` + `hmac.compare_digest`) fail-closed before unpickling, validate runtime library compatibility (`check_library_version_compatibility`), enforce [`evaluate_promotion_gate`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/ml/models.py), and quarantine unpromoted models strictly into shadow mode (`model_active=False`, `shadow_mode=True`, zero gating/POP/score alteration).
- Created `MLShadowPrediction` ([`models/ml.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/models/ml.py)) logging in strategy evaluation and built real option-chain outcome labeling & shadow performance evaluation in [`ml/trainer.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/ml/trainer.py) (`build_option_chain_outcome_dataset`, `evaluate_shadow_model_performance`, `train_options_model_from_recorded_chains`, `get_ml_shadow_report`), plus [`GET /api/v1/ai/ml/shadow-summary`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/ai.py) and [`POST /api/v1/ai/ml/train-from-chains`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/ai.py).
- Re-sealed [`options_meta_lgbm.meta.json`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/ml_artifacts/options_meta_lgbm.meta.json) and [`delivery_meta_lgbm.meta.json`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/ml_artifacts/delivery_meta_lgbm.meta.json) with valid SHA-256 checksums, full provenance, pinned library metadata, `label_source="underlying_candle_proxy"`, `shadow_only=true`, and `promoted=false`.
- Promotion to live gating requires **all** of:
  1. `label_source == "option_chain_snapshots"` with complete provenance,
  2. Purged walk-forward OOS ROC-AUC `>= 0.55` (and OOS profit factor `>= 1.10`),
  3. `>= 28` days (`4` weeks) of shadow-mode tracking with positive expectancy delta (`expectancy_delta_inr > 0`),
  4. `shadow_only == False` & `checksum_verified == True`.

---

## 2. Verification Summary (Run After Final Edit)

| Check | Command / Scope | Result |
|---|---|---|
| Full backend test suite | `backend/.venv/Scripts/pytest.exe -q --tb=short` | **161 passed** (`0 failed`) |
| Phase 2 safety suite | `pytest -q tests/safety/test_phase2_data_ml_integrity.py` | **7 passed** (included in 161) |
| Chaos-day verification | `python scripts/chaos_day_test.py` | **5/5 scenarios passed** |
| Backend & worker lint | `ruff check . ../workers` + `scripts/chaos_day_test.py` | **All checks passed** |
| Dependency lock check | `uv lock --check` | **Resolved 117 packages cleanly** |
| Vulnerability audit | `pip-audit` | **No known vulnerabilities found** |
| Alembic migration head | `alembic heads` + SQLite upgrade/downgrade test | **`20261218_0010 (head)`** |
| Frontend typecheck | `cd frontend && npm run typecheck` | **0 errors** |

---

## 3. Operational Defaults Verified Unchanged
- `TRADING_MODE=PAPER`
- `LIVE_EXECUTION_ENABLED=false`
- `EQUITY_DELIVERY_LIVE_ENABLED=false`
- `BROKER_ADAPTER=mock`

---

## 4. Next Phase Readiness
- **Phase 3 (Real Backtest Engine + Strategy-Specific Improvements)** is ready to begin cleanly on top of `20261218_0010 (head)` and Phase 2's 1-minute option-chain archive, corporate-action adjustment pipeline, per-symbol data quality gates, and audited ML promotion gate.
