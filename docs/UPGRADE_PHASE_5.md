# AI-OPTIONS-INTELLIGENCE Upgrade — Phase 5 Report

**Phase:** Phase 5 — Scaling Ladder Enforcement  
**Status:** Complete (Paper Mode Preserved, Live Execution Disabled)  
**Target Branch:** `master`

---

## 1. Objectives & Deliverables

Phase 5 encodes capital-allocation progression, stage-gated live lot caps, automatic performance demotion, safety-incident live lockouts, and UI gate controls directly into the platform so strategies can scale only after statistically verified performance without safety regressions.

### 1.1 Scaling Ladder State Machine & Schema (`0013`)
- Added ladder stage fields to [`StrategyVersion`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/models/strategy.py#L46) (`scaling_stage`, `allowed_max_lots`, `stage_baseline_equity_inr`, `stage_entered_at`, `demoted_at`, `demotion_reason`) and safety-incident lock fields to [`RiskProfile`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/models/risk.py#L40) (`live_safety_review_required`, `live_safety_incident_reason`, `live_safety_incident_at`, `live_safety_reviewed_at`), backed by idempotent Alembic migration [`20261218_0013_phase5_scaling_ladder.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/migrations/versions/20261218_0013_phase5_scaling_ladder.py) and settings in [`config.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/core/config.py#L140).
- Implemented [`scaling_ladder.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/strategies/scaling_ladder.py) enforcing the four-stage progression:
  - **`PAPER_SHADOW` (`0L`)**: requires `>= 42` days (`6` weeks), `>= 50` logical paper trades, net expectancy `> 0`, and peak-to-trough equity-curve max drawdown `< 8.0%`.
  - **`LIVE_MICRO_1_LOT` (`1L` max)**: requires `>= 30` closed live trades at stage with positive expectancy within `<= 30%` divergence of paper expectancy to advance to `2–3` lots.
  - **`LIVE_SMALL_2_3_LOTS` (`2–3L`) -> `LIVE_SCALE` (`+1L / ₹1,00,000` equity growth)**: each `+1` lot step is gated by `>= 50` positive-expectancy closed live trades at current size plus `>= ₹1,00,000` equity growth above `stage_baseline_equity_inr`, blocking multi-step jumps (`ONE_STEP_SCALE_ONLY_REQUIRES_50_TRADES_PER_SIZE`).

### 1.2 Automatic Demotion & Safety-Incident Live Lock
- Implemented [`evaluate_and_apply_auto_demotion`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/strategies/scaling_ladder.py#L261): checks the trailing `30` closed logical live trades per strategy; if net expectancy `< 0`, immediately demotes the strategy back to `PAPER_SHADOW` (`lifecycle_mode="SHADOW"`, `live_eligible=False`, `allowed_max_lots=0`), emits `RiskEvent`, `AuditLog`, and critical notification, and blocks further live execution (`reconciler.py`, `approval_service.py`, `live_executor.py`).
- Implemented [`trigger_safety_incident_live_lock`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/strategies/scaling_ladder.py#L129) and [`clear_safety_incident_review`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/strategies/scaling_ladder.py#L214): any broker position drift ([`reconciler.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/execution/reconciler.py)), basket partial-flatten failure ([`live_executor.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/execution/live_executor.py)), live SL rejection, non-manual live kill switch, or live loss lockout ([`kill_switch.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/kill_switch.py)) immediately switches live trading OFF (`PAPER` / `live_execution_enabled=False`) and blocks [`POST /api/v1/system/mode`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/system.py#L253) and live execution until cleared with fresh MFA step-up via `POST /api/v1/risk/safety-review/clear`.

### 1.3 Risk Engine `R20`, APIs & UI Controls
- Promoted `R20_SCALING_LADDER_AND_SAFETY` and `ladder_max_lots` lot ceiling into [`DeterministicRiskEngine`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/risk/engine.py), [`ProposalApprovalService`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/execution/approval_service.py), and [`LiveOrderExecutor`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/execution/live_executor.py).
- Added [`GET /api/v1/strategies/scaling-ladder`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/strategies.py#L75), `GET /api/v1/strategies/{strategy_code}/ladder`, `POST /api/v1/strategies/{strategy_code}/scale-up`, and [`POST /api/v1/risk/safety-review/clear`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/app/api/v1/risk.py#L430).
- Added scaling stage badges, gate progress bars, trailing-30 expectancy telemetry, and blocked scale-up controls to [`strategy-lab/page.tsx`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/frontend/src/app/strategy-lab/page.tsx), plus the Safety-Incident Manual Review card in [`risk/page.tsx`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/frontend/src/app/risk/page.tsx) and types in [`v2.ts`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/frontend/src/types/v2.ts).

---

## 2. Verification Summary (Run After Final Edit)

| Check | Command / Scope | Result |
|---|---|---|
| Full backend test suite | `backend/.venv/Scripts/pytest.exe -q --tb=short` | **181 passed** (`0 failed`, 4 warnings, 285.01s) |
| Phase 5 safety & API tests | [`test_phase5_scaling_ladder.py`](file:///c:/Users/USER01/Documents/TRADING%20TOOL/backend/tests/safety/test_phase5_scaling_ladder.py) | **6 passed** (included in 181) |
| Chaos-day verification | `backend/.venv/Scripts/python.exe scripts/chaos_day_test.py` | **5/5 scenarios passed** |
| Backend & worker lint | `ruff check . ../workers` + `scripts/chaos_day_test.py` | **All checks passed** |
| Dependency lock check | `uv lock --check` | **Resolved 117 packages in 0.98ms** |
| Vulnerability audit | `pip-audit --desc` | **No known vulnerabilities found** |
| Alembic migration head | `alembic heads` | **`20261218_0013 (head)`** |
| Frontend typecheck | `cd frontend && npm run typecheck` | **0 errors** |

---

## 3. Operational Defaults Verified Unchanged
- `TRADING_MODE=PAPER`
- `LIVE_EXECUTION_ENABLED=false`
- `EQUITY_DELIVERY_LIVE_ENABLED=false`
- `BROKER_ADAPTER=mock`
