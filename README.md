<div align="center">

# AI Options Intelligence

**Institutional-Grade NSE F&O Research, Volatility Surface Modeling, Multi-Agent AI Evaluation, Risk-Gated Execution & Tax Analytics Platform**

For **NIFTY**, **BANKNIFTY**, **FINNIFTY**, and eligible **NSE F&O Stocks / Cash Equities**

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](backend/pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?style=for-the-badge&logo=fastapi&logoColor=white)](backend/app/main.py)
[![Next.js 15](https://img.shields.io/badge/Next.js_15-Terminal_UI-000000?style=for-the-badge&logo=nextdotjs&logoColor=white)](frontend/package.json)
[![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL_16-TimescaleDB-4169E1?style=for-the-badge&logo=postgresql&logoColor=white)](infrastructure/)
[![NVIDIA NIM](https://img.shields.io/badge/NVIDIA_NIM-12_AI_Agents-76B900?style=for-the-badge&logo=nvidia&logoColor=white)](backend/app/ai/agents/definitions.py)
[![Safety Default](https://img.shields.io/badge/Default_Mode-PAPER_ONLY-2E8B57?style=for-the-badge)](#architecture)

[Overview](#overview) · [Architecture](#architecture) · [Tech Stack](#tech-stack) · [Core Capabilities](#core-capabilities) · [Quick Start](#quick-start) · [Verification](#local-development--verification) · [Documentation](#documentation)

</div>

---

> [!IMPORTANT]
> **Safety Default (`PAPER` Mode)**: Live order execution is **disabled by default** (`TRADING_MODE="PAPER"`, `LIVE_EXECUTION_ENABLED="false"`, `EQUITY_DELIVERY_LIVE_ENABLED="false"`, `BROKER_ADAPTER="mock"`). Every live trade requires explicit human approval, `SHA-256` hash-bound proposal verification, fresh (`<= 5 min`) TOTP MFA step-up verification (for both approvals and rejections, kill-switch deactivation, and safety-incident clearance), fresh pre-trade price/margin/quote cross-checks, and passage through the deterministic **20-point risk engine (`R01`–`R20`)**, **5-stage scaling ladder**, and **SEBI/NSE algo compliance gates**. AI agents cannot compute Greeks, size positions, or override deterministic risk limits.

---

## Overview

**AI Options Intelligence** pairs deterministic quantitative derivatives analytics, an SVI implied volatility surface and VRP engine, **28 defined-risk strategies**, and a **12-agent NVIDIA NIM reasoning pipeline** (with strictly grounded trade memory) behind an isolated FastAPI + Next.js 15 trading terminal. It integrates with **Angel One SmartAPI** (`SmartConnect` + `SmartWebSocketV2`) as well as a **Zerodha Kite Connect v3** (`ZerodhaKiteAdapter`) failover and quote cross-check adapter alongside a full-featured offline `MockBrokerAdapter` for paper trading, shadow validation, and event-driven historical backtesting.

## Architecture

```mermaid
flowchart LR
    Broker["Angel One SmartAPI / Zerodha Kite Failover / MockBrokerAdapter"] --> Market["Ingestion, Quote Cross-Check & Quality Gate"]
    Market --> Quant["Quant Engine (BSM Greeks, SVI Surface, VRP, GEX v2, MTF, Event Engine)"]
    Quant --> Strat["28 Defined-Risk Strategies, Tuesday 0DTE Playbook & Stock F&O Scanner"]
    Strat --> AI["12 NVIDIA NIM Agents + Grounded Trade Memory Citations"]
    Strat --> Risk["Deterministic 20-Point Risk Engine, 3-Sleeve Allocator & Scaling Ladders"]
    AI --> Risk
    Risk --> Paper["Paper Engine & Backtested Adjustment Proposals"]
    Risk --> Approval["MFA & Hash-Bound Live Approval (SEBI Marketable-Limit Execution)"]
    Paper --> UI["Next.js 15 Cockpit, Strategy Lab & WebSocket Streams"]
    Approval --> UI
    Paper --> Reporting["Audit Log, IST Hour Analytics, Sec 43(5) Tax Export & Telegram Alerts"]
```

## Tech Stack

| Layer | Technologies | Responsibility |
| :--- | :--- | :--- |
| **Backend API** | Python 3.11, FastAPI, SQLAlchemy 2.0, Alembic, Celery, Structlog, Prometheus | REST/WS endpoints, risk/strategy/adjustment/execution engines, event & tax reporting |
| **Data & Cache** | PostgreSQL 16 + TimescaleDB (SQLite async dev fallback), Redis 7 | Time-series ticks/candles, 1m option-chain archive, Pub/Sub WS relay, rate limits |
| **Brokerage** | Angel One SmartAPI, Zerodha Kite Connect v3 (`ZerodhaKiteAdapter`), `MockBrokerAdapter` | Single-active-router execution, fail-closed dual-broker quote cross-check, Vault crypto |
| **Quantitative ML/Vol** | NumPy, SciPy (`least_squares`, `brentq`), LightGBM, scikit-learn | Bounded Gatheral SVI vol surfaces, VRP, GEX v2, meta-labeling (`SHA-256` signed models) |
| **AI Inference** | Hosted NVIDIA NIM (plus optional multi-provider fallback), Pydantic v2 | Dynamic `/v1/models` discovery, consolidated fast domain panel, structured `AgentOutputEnvelope` |
| **Frontend UI** | Next.js 15 (App Router), TypeScript, Tailwind CSS, Lightweight Charts v5 | Risk Cockpit, Strategy Lab Payoff Builder, Option Chain VRP/GEX, Mobile MFA Approvals |
| **Quality & Ops** | Pytest (193+ tests), Ruff, `pip-audit`, `uv lock`, `tsc`, Chaos-Day Script, Docker | Safety/integration suites, dependency integrity, security audit, Prometheus & Grafana |

## Core Capabilities

### 1. Market Data, Volatility Surface & Microstructure Edge (Phases 2, 4, 6A)
- **Dual-Broker Architecture**: Primary execution via `AngelOneAdapter` (`SmartConnect` + `SmartWebSocketV2`) or failover `ZerodhaKiteAdapter`, sharing SEBI OPS rate-limit buckets (`10 OPS`), mandatory marketable-`LIMIT` order guards (MARKET/IOC forbidden), and fail-closed `cross_check_broker_quotes` divergence protection (`<= 1.5%` default).
- **SVI Volatility Surface & VRP Dashboard**: Fits bounded Gatheral SVI surfaces per expiry via `scipy.optimize.least_squares`, detects `>= 1.5` vol-pt wing mispricings (`RICH_WING_SELL` / `CHEAP_WING_BUY`), prices strategy POP/EV from surface IVs, and computes strike-bucket / multi-expiry Variance Risk Premium (`VRP = IV - HV_20`) alongside DB-backed `IVP`/`IVR` short-vol gating.
- **GEX v2 & Outcome Validation Gate**: Computes dealer gamma exposure profile, linearly interpolated `gamma_flip_level`, `dealer_regime`, intraday bias (`MEAN_REVERSION` / `TREND_MOMENTUM`), and 0DTE wing walls. Remains strictly telemetry-only (`may_gate_trades=False`) until `>= 20` recorded positive-expectancy outcomes are validated, auto-revoking (`status="KILLED"`) on negative expectancy.
- **Institutional Telemetry & Data Integrity**: 1m option-chain recorder, corporate-action split/bonus/dividend ledger, symbol data-quality scoring, `5m`/`15m`/`60m`/`1D` SuperTrend/ADX/VWAP/CPR/ORB/Volume Profile, Market Pulse, and live NSE FII/DII synchronization.

### 2. 28 Defined-Risk Strategies, 0DTE Playbook & Stock F&O Scanner (Phases 3–6)
Every registered strategy enforces `is_defined_risk=True` and computes payoff vertices, max loss/profit, surface-implied POP, net expectancy (`R16`), and rolling outcome calibration.

<details>
<summary><strong>View All 28 Registered Strategies by Category</strong></summary>

| Category | Strategies |
| :--- | :--- |
| **Defined-Risk Selling (`DEFINED_RISK_SELLING`, 11)** | `BULL_PUT_SPREAD`, `BEAR_CALL_SPREAD`, `IRON_CONDOR`, `IRON_BUTTERFLY`, `DEFINED_RISK_STRANGLE`, `SWING_THETA_CONDOR`, `OI_WALL_CREDIT_SPREAD`, `MAX_PAIN_IRON_FLY`, `EXPIRY_ZERO_DTE_DECAY`, `SKEWED_IV_CREDIT_SPREAD`, `MEAN_REVERSION_VWAP_CONDOR` |
| **Directional, Equity & Volatility Buying (`BUYING`, 13)** | `LONG_CALL_MOMENTUM`, `LONG_PUT_MOMENTUM`, `BULL_CALL_SPREAD`, `BEAR_PUT_SPREAD`, `SWING_BULL_CALL_SPREAD`, `SWING_BEAR_PUT_SPREAD`, `FUTURES_MOMENTUM`, `EQUITY_MOMENTUM`, `VWAP_CPR_PULLBACK`, `LOW_IV_BB_SQUEEZE_STRADDLE`, `CALENDAR_IV_TERM_SPREAD`, `PAIR_RELATIVE_STRENGTH_SPREAD`, `BROKEN_WING_BUTTERFLY` |
| **Intraday & Expiry Scalping (`SCALPING`, 4)** | `VWAP_BREAKOUT_SCALP`, `ORB_GAMMA_SCALP`, `GAMMA_SQUEEZE_MOMENTUM`, `EXPIRY_GAMMA_BLAST` |

</details>

- **Tuesday 0DTE Playbook**: Restricts expiry-day setups to defined-risk 4-leg iron flies/condors (`<= 0.50%` zero-DTE budget), enforces `13:30 IST` entry cutoff and `15:15 IST` auto-flatten, computes expiry-day ELM margin (`compute_expiry_day_elm_inr`), and reports per-trade net Gamma/Theta ratios.
- **Stock F&O Momentum Scanner**: Reuses `EquityDeliveryScanner` multi-factor signals across scrip-master-verified `OPTSTK` underlyings, builds defined-risk vertical spreads, and routes every candidate strictly through `DeterministicRiskEngine`.
- **Event Engine (RBI / FOMC / CPI / Budget / Earnings)**: Applies day-of hard blocks (`R14_EXPIRY_AND_EVENT_RISK`), 2-day short-vol blackouts, automatic `0.5x` sizing halving on allowed structures, and post-catalyst IV-crush tagging — recording every decision to `AuditLog` and `RiskEvent` citing the causing `calendar_entry_id`.

### 3. 12-Agent NVIDIA NIM Pipeline & Grounded Trade Memory (Phases 0–6C)
Each candidate evaluation executes 12 structured agents validated by `AgentOutputEnvelope` (`extra="forbid"`) with prompt-injection sanitization, fail-closed `DEGRADED_WAIT` fallbacks, circuit breakers, closed-loop attribution scoreboards, and strict `TradeJournal` + `OptionChainSnapshot` citation enforcement (no external tips).

| Agent Key | Profile Routing | Core Focus |
| :--- | :--- | :--- |
| `market_regime` | `FAST_ANALYTICAL` | Trend regime, VWAP, GEX pinning/acceleration & interpolated Gamma Flip |
| `technical` | `FAST_ANALYTICAL` | Multi-timeframe EMA/RSI/MACD/ATR/Bollinger & key structural levels |
| `options_chain` | `FAST_ANALYTICAL` | OI walls, ΔOI institutional flow, Max Pain, PCR & liquidity scoring |
| `greeks_volatility` | `FAST_ANALYTICAL` | BSM Greeks, VRP, SVI skew/term spread, IVP & expected move |
| `microstructure_trap` | `FAST_ANALYTICAL` | Breakouts, fakeout/chop traps, VWAP bands & POC/VAH/VAL |
| `portfolio_exposure` | `FAST_ANALYTICAL` | Correlation clusters, net portfolio Greeks & drawdown ladder capacity |
| `scalping` | `FAST_ANALYTICAL` | Intraday VWAP/CPR pullbacks, ORB momentum & slippage bounds |
| `strategy` | `PRIMARY_REASONING` | Selects non-vetoed, capital-feasible, `+EV` defined-risk setups with cited analogs |
| `risk` | `PRIMARY_REASONING` | Evaluates concentration, catalyst proximity & expiry tail hazards |
| `performance` | `PRIMARY_REASONING` | Reviews closed journal expectancy, cost ratio (`< 25%`) & quarantined pairs |
| `position_guardian` | `PRIMARY_REASONING` | Event-triggered management (`HOLD` / `TIGHTEN_TRAIL` / `PARTIAL_SCALE_OUT` / `EXIT_INVALIDATED`) |
| `independent_validation` | `INDEPENDENT_REVIEWER` | Adversarial fail-closed gate (`APPROVE_FOR_RISK_CHECK` / `REJECT` / `INSUFFICIENT_DATA`) |

> **Flagship Model Routing**: Dynamic `GET /v1/models` resolution across `nvidia/nemotron-3.5-super-vl-120b-a12b` (`PRIMARY_REASONING`), `nvidia/nemotron-3-ultra-550b-a55b` (`INDEPENDENT_REVIEWER`), `nvidia/nemotron-3.5-bolt-e4b` (`FAST_ANALYTICAL`), and `nvidia/nemotron-3.5-lightning-30b-a3b` (`FALLBACK`), configurable via `/settings` or `.env`.

### 4. 20-Point Risk Engine, Scaling Ladders & Unified Cockpit (Phases 4–6D)
- **Deterministic Risk Engine (`R01`–`R20`)**: Enforces instrument eligibility, `T+0` expiry/event blocks, data staleness & spread caps, `FLOOR` position sizing, broker margin verification, net expectancy (`>= 0.15x` of max loss), 3-sleeve heat caps (`CORE_PREMIUM` 60%, `WEEKLY_THETA` 25%, `DIRECTIONAL` 15% inside `<= 6%` total portfolio heat), portfolio Greeks & crash stress (`-3%` spot / `+10` vol pts `<= 12%` equity), drawdown ladder (`-2%` day `0.5x`, `-3%` day stop, `-6%` week stop), scaling-ladder lot caps, and live safety-review locks.
- **Adaptive 3-Sleeve Regime Allocator**: Maps granular market regimes to `TREND` / `RANGE` / `VOL_EXPANSION` tilts inside Phase 4 bounds, blocking classifier promotions until `>= 28` days and `>= 30` closed shadow trades beat baseline expectancy.
- **Scaling Ladders & Auto-Demotion**: Staged live ramp (`PAPER_SHADOW` `0L` -> `LIVE_MICRO_1_LOT` `1L` after 42d / 50 trades -> `LIVE_SMALL_2_3_LOTS` -> `LIVE_SCALE`), with automatic demotion on trailing 30-trade negative expectancy and mandatory MFA safety review on any live reconciliation drift.
- **Single-Screen Risk Cockpit (`/risk`)**: Consolidates live portfolio Greeks, crash stress scenario matrix, `DailyRiskSnapshot` margin trajectory, drawdown ladder tier, scaling ladders, and MFA kill-switch / safety-review controls.

### 5. Execution, Adjustments, Mobile MFA, Journal Analytics & Tax Pack (Phases 1–6E)
- **Rule-Based Adjustment Engine**: Detects `ROLL_TESTED_SIDE`, `DELTA_BREACH_HEDGE`, and `TWO_X_CREDIT_LOSS` triggers, enforces recorded backtest validation (`ADJUSTMENT_NOT_BACKTESTED`), and stages hash-bound multi-leg marketable-`LIMIT` proposals.
- **Mobile MFA Approvals & Action-Linked Alerts**: Enforces `<= 5m` TOTP MFA step-up on both `/approvals/{id}/approve` and `/approvals/{id}/reject`; attaches `mobile_review` payoff curves, max loss, and net expectancy previews; replaces chat one-tap approvals in Telegram with `/approvals?proposal_id=...&action=review` review links (`MFA_STEP_UP_REQUIRED` blocks chat-tap callbacks).
- **Journal Analytics & Sec 43(5) Tax Pack (`/journal`)**: Tracks expectancy by strategy, regime, and IST hour-of-day (`< 25%` cost target) plus broker-reconciled India Income-Tax Sec 43(5) non-speculative F&O business P&L & ICAI turnover JSON/CSV exports.
- **Interactive Strategy Lab (`/strategy-lab`)**: Multi-leg payoff builder & what-if BSM Greeks simulator (spot shock %, IV shock pts, DTE decay) with one-click **Send to Shadow Mode** (`execution_mode="SHADOW"`, preserving Phase 3/5 live gates unchanged).
- **Terminal UI Routes**: 19 Next.js App Router views — `dashboard`, `market`, `watchlist`, `option-chain`, `ai-scanner`, `strategy-lab`, `agents`, `equity-delivery`, `approvals`, `positions`, `orders`, `paper-trading`, `portfolio`, `backtesting`, `journal`, `risk`, `settings`, `system`, and `login`.

---

## Quick Start

### Option A: Local Development (FastAPI + Next.js + SQLite Fallback)

```powershell
# 1. Configure environment (.env is gitignored; live execution stays OFF)
cp .env.example .env

# 2. Apply Alembic schema migrations
cd backend
.\.venv\Scripts\alembic.exe upgrade head
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000

# 3. In a second terminal, launch Next.js terminal UI
cd frontend
npm install
npm run dev
```

Open:
- **Trading Terminal**: `http://localhost:3000` (redirects `/` -> `/dashboard`; create/sign in via `/login`)
- **FastAPI Swagger Docs**: `http://127.0.0.1:8000/docs`

### Option B: Docker Compose (Full Stack with PostgreSQL 16 + TimescaleDB & Redis)

```bash
cp .env.example .env
docker compose -f docker-compose.yml -f infrastructure/docker/compose.dev.yml up -d --build
docker compose exec backend alembic upgrade head
```

Interfaces:
- **Trading Terminal**: `http://localhost:3000`
- **FastAPI Swagger Docs**: `http://localhost:8000/docs`
- **Prometheus Metrics**: `http://localhost:9090`
- **Grafana Dashboards**: `http://localhost:3001`

---

## Local Development & Verification

```bash
# Backend lint across app, tests, workers, and chaos script
cd backend
ruff check . ../workers
ruff check --config pyproject.toml ../scripts/chaos_day_test.py

# Schema heads, lockfile, vulnerability audit & full Pytest suite
alembic heads
uv lock --check
pip-audit --desc
pytest -q --tb=short

# Failure-injection chaos verification & secret hygiene pre-check (from repo root)
# NOTE: the authoritative secret gate is gitleaks in CI (full history);
# security_audit.py is only a fast local pre-check.
python scripts/chaos_day_test.py
python scripts/security_audit.py

# Frontend static TypeScript & ESLint verification
cd frontend
npm run typecheck
npm run lint
```

---

## Repository Layout

```text
.
├── backend/          # FastAPI API, quant/SVI/VRP/GEX v2/strategy/risk/execution/AI engines, Alembic & Pytest
├── frontend/         # Next.js 15 App Router terminal UI & Playwright E2E specs
├── workers/          # Celery tasks, SmartWebSocketV2 streamer, paper monitor & reconciliation workers
├── infrastructure/   # Dockerfiles, Compose overlays, backup scripts, Prometheus & Grafana
├── scripts/          # Chaos-day verification, security audit, secret rotation, dev seeding & E2E scripts
└── docs/             # Architecture, API, DB, AI, Risk, Compliance & Phase 0–6 Upgrade Reports
```

## Documentation

| Core Architecture | Topic | Upgrade Reports | Scope |
| :--- | :--- | :--- | :--- |
| [Architecture](docs/ARCHITECTURE.md) | System & service design | [Phase 0](docs/UPGRADE_PHASE_0.md) | Safety core, MFA step-up & atomic claims |
| [API Reference](docs/API.md) | REST & WebSocket contracts | [Phase 1](docs/UPGRADE_PHASE_1.md) | Marketable-limit execution & SEBI compliance |
| [Database](docs/DATABASE.md) | Schema, Timescale & migrations | [Phase 2](docs/UPGRADE_PHASE_2.md) | 1m chain archive, SHA-256 ML integrity & quality gates |
| [AI Agents](docs/AI_AGENTS.md) | 12-agent NIM orchestration | [Phase 3](docs/UPGRADE_PHASE_3.md) | Research honesty, backtester & shadow promotion gates |
| [Risk Management](docs/RISK_MANAGEMENT.md) | 20-point gate, stress & kill switch | [Phase 4](docs/UPGRADE_PHASE_4.md) | Net-expectancy, 3-sleeve budgets & drawdown ladder |
| [Trading Rules](docs/TRADING_RULES.md) | Strategy & execution rules | [Phase 5](docs/UPGRADE_PHASE_5.md) | Scaling ladders, auto-demotion & incident locks |
| [Compliance](docs/COMPLIANCE.md) | SEBI / NSE guardrails & audit | [Phase 6](docs/UPGRADE_PHASE_6.md) | SVI/VRP, GEX v2, 0DTE, Zerodha failover & cockpit |
| [Backtesting](docs/BACKTESTING.md) | Event-driven simulator & costs | [Implementation Plan](docs/IMPLEMENTATION_PLAN.md) | Phase roadmap & environment boundaries |
| [Deployment](docs/DEPLOYMENT.md) | Docker, TLS & production ops | [Security](SECURITY.md) | Vault crypto, RBAC & key rotation |
