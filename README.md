<div align="center">

# AI Options Intelligence

**Institutional-Grade NSE F&O Research, Quantitative Analytics, Multi-Agent AI Evaluation, Backtesting & Risk-Gated Execution Platform**

For **NIFTY**, **BANKNIFTY**, **FINNIFTY**, and eligible **NSE F&O Stocks / Options**

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](backend/pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?style=for-the-badge&logo=fastapi&logoColor=white)](backend/app/main.py)
[![Next.js 15](https://img.shields.io/badge/Next.js_15-Terminal_UI-000000?style=for-the-badge&logo=nextdotjs&logoColor=white)](frontend/package.json)
[![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL_16-TimescaleDB-4169E1?style=for-the-badge&logo=postgresql&logoColor=white)](infrastructure/)
[![NVIDIA NIM](https://img.shields.io/badge/NVIDIA_NIM-9_AI_Agents-76B900?style=for-the-badge&logo=nvidia&logoColor=white)](backend/app/ai/agents/definitions.py)
[![Safety Default](https://img.shields.io/badge/Default_Mode-PAPER_ONLY-2E8B57?style=for-the-badge)](#architecture)

[Overview](#overview) · [Architecture](#architecture) · [Tech Stack](#tech-stack) · [Quant & AI Engine](#quant--ai-engine) · [Quick Start](#quick-start) · [Verification](#local-development--verification) · [Documentation](#documentation)

</div>

---

> [!IMPORTANT]
> **Safety Default (`PAPER` Mode)**: Live order execution is **disabled by default** (`TRADING_MODE="PAPER"`, `LIVE_EXECUTION_ENABLED="false"`). Every live trade requires explicit human approval, SHA-256 hash-bound proposal verification, fresh pre-trade price/margin checks, and passage through the deterministic **15-point risk engine** and **SEBI/NSE compliance gates**. AI agents cannot compute Greeks, size positions, or override risk limits.

---

## Overview

**AI Options Intelligence** combines deterministic quantitative microstructure analytics, a **24-strategy defined-risk catalog**, and a **9-agent NVIDIA NIM reasoning pipeline** behind an isolated FastAPI + Next.js 15 trading terminal. It integrates directly with **Angel One SmartAPI** (`SmartConnect` + `SmartWebSocketV2`) alongside an offline `MockBrokerAdapter` for zero-risk paper simulation and event-driven historical backtesting.

## Architecture

```mermaid
flowchart LR
    Broker["Angel One SmartAPI & WebSocket / MockBrokerAdapter"] --> Market["Market Ingestion & Provenance Validator"]
    Market --> Quant["Quantitative Engine (BSM Greeks, GEX, VRP, IVP, MTF)"]
    Quant --> Strat["24 Defined-Risk Strategies & Scoring"]
    Strat --> AI["9 NVIDIA NIM Agents + Adversarial Reviewer"]
    Strat --> Risk["Deterministic 15-Point Risk & Portfolio Guard"]
    AI --> Risk
    Risk --> Paper["Autonomous Paper Trading Engine"]
    Risk --> Approval["Hash-Bound Live Approval & Smart Chaser"]
    Paper --> UI["Next.js 15 Terminal & WebSocket Streams"]
    Approval --> UI
    Paper --> Alerts["Audit Log, Journal & Telegram Alerts"]
```

## Tech Stack

| Layer | Technologies | Responsibility |
| :--- | :--- | :--- |
| **Backend API** | Python 3.11, FastAPI, SQLAlchemy 2.0, Alembic, Celery, Structlog, Prometheus | REST/WS endpoints, risk/strategy/execution engines, background scanners |
| **Data & Cache** | PostgreSQL 16 + TimescaleDB (SQLite async dev fallback), Redis 7 | Time-series ticks/candles, Pub/Sub WS relay, circuit breakers, rate limits |
| **Brokerage** | Angel One SmartAPI (`SmartConnect`, `SmartWebSocketV2`), `MockBrokerAdapter` | Live NIFTY/BANKNIFTY/stock F&O feeds, order/margin APIs, encrypted vault |
| **AI Inference** | Hosted NVIDIA NIM (`https://integrate.api.nvidia.com/v1`), Pydantic v2 | Dynamic model discovery, profile routing, structured `AgentOutputEnvelope` |
| **Frontend UI** | Next.js 15 (App Router), TypeScript, Tailwind CSS, Lightweight Charts v5 | Multi-page terminal UI, option chains, scanner, approvals, backtests |
| **Quality & Ops** | Pytest, Ruff, Mypy, ESLint, `tsc`, Playwright, Docker Compose, Grafana | Automated safety tests, static typing, monitoring, secret audits |

## Quant & AI Engine

### 1. Live Market & Microstructure Analytics
- **Low-Latency Market Data**: Real-time `SmartWebSocketV2` streaming and SmartAPI REST batch quoting with instrument-aware freshness guards (`5s` spot/equity/index threshold, `20s` option-chain leg tolerance for equity options), ScripMaster parsing, and symbol-aware mock fallback.
- **Deterministic Derivatives Math**: Pure-Python Black-Scholes-Merton (`erf`/`exp`) Greeks (`Delta`, `Gamma`, `Theta`, `Vega`), Brent implied-volatility solver, and prob-ITM modeling.
- **Institutional Context**: Dealer Net **GEX** (pinning vs. acceleration regime), **Gamma Flip** strike, **Max Pain**, OI support/resistance walls, ΔOI institutional flow, **Volatility Risk Premium** (`VRP = ATM IV - HV / Parkinson HV`), persisted **IV Percentile (`IVP`)**, 25D skew, multi-timeframe alignment (`5m`/`15m`/`60m`/`1D` SuperTrend/ADX/EMA), VWAP/CPR, ORB, Volume Profile, Market Pulse, and sector rotation.

### 2. 24 Defined-Risk Strategies & Scoring
Every strategy enforces `is_defined_risk=True` and outputs `CANDIDATE` or `WAIT` with full score breakdowns, budget-calibrated wing tightening, strategy-specific **POP / Expected Value (`EV`)**, and closed-loop calibration from historical journal outcomes.

<details>
<summary><strong>View All 24 Registered Strategies by Category</strong></summary>

| Category | Strategies |
| :--- | :--- |
| **Defined-Risk Selling (`DEFINED_RISK_SELLING`)** | `BULL_PUT_SPREAD`, `BEAR_CALL_SPREAD`, `OI_WALL_CREDIT_SPREAD`, `IRON_CONDOR`, `IRON_BUTTERFLY`, `SWING_THETA_CONDOR`, `DEFINED_RISK_STRANGLE`, `MAX_PAIN_IRON_FLY`, `EXPIRY_ZERO_DTE_DECAY` |
| **Directional & Volatility Buying (`BUYING`)** | `LONG_CALL_MOMENTUM`, `LONG_PUT_MOMENTUM`, `BULL_CALL_SPREAD`, `BEAR_PUT_SPREAD`, `SWING_BULL_CALL_SPREAD`, `SWING_BEAR_PUT_SPREAD`, `VWAP_CPR_PULLBACK`, `LOW_IV_BB_SQUEEZE_STRADDLE`, `CALENDAR_IV_TERM_SPREAD`, `PAIR_RELATIVE_STRENGTH_SPREAD`, `FUTURES_MOMENTUM`, `EQUITY_MOMENTUM` |
| **Intraday Scalping (`SCALPING`)** | `VWAP_BREAKOUT_SCALP`, `ORB_GAMMA_SCALP`, `GAMMA_SQUEEZE_MOMENTUM` |

</details>

### 3. Multi-Agent NVIDIA NIM Pipeline (9 Agents)
Each instrument evaluation executes 9 structured agents validated against strict Pydantic bounds (`AgentOutputEnvelope`) with `enable_thinking=False` low-latency JSON enforcement, automated payload normalization, and circuit-breaker fallback.

| Agent Key | Profile Routing | Core Focus |
| :--- | :--- | :--- |
| `market_regime` | `FAST_ANALYTICAL` | Trend, VWAP, GEX pinning/acceleration & Gamma Flip state |
| `technical` | `FAST_ANALYTICAL` | EMA 9/20/50, RSI, MACD, ATR, Bollinger Bands & S/R confluence |
| `options_chain` | `FAST_ANALYTICAL` | OI walls, ΔOI flow, Max Pain, PCR & bid-ask liquidity |
| `greeks_volatility` | `FAST_ANALYTICAL` | BSM Greeks, VRP, persisted IVP, 25D skew & IV hazards |
| `scalping` | `FAST_ANALYTICAL` | VWAP/CPR pullbacks, POC/VAH/VAL & slippage constraints |
| `strategy` | `PRIMARY_REASONING` | Selects non-vetoed, capital-feasible, `+EV` defined-risk setups |
| `risk` | `PRIMARY_REASONING` | Qualitative liquidity, correlation & expiry risk commentary |
| `performance` | `PRIMARY_REASONING` | Reviews closed journal expectancy, profit factor & regime fit |
| `independent_validation` | `INDEPENDENT_REVIEWER` | Adversarial fail-closed gate (`APPROVE_FOR_RISK_CHECK` / `REJECT` / `INSUFFICIENT_DATA`) |

> **Flagship Model Routing**: Dynamic `GET /v1/models` resolution across `nvidia/nemotron-3.5-super-vl-120b-a12b` (`PRIMARY_REASONING`), `nvidia/nemotron-3-ultra-550b-a55b` (`INDEPENDENT_REVIEWER`), `nvidia/nemotron-3.5-lightning-30b-a3b` (`FAST_ANALYTICAL`), and `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` (`FALLBACK`).

### 4. Execution, Paper Auto-Trader & Backtesting
- **Autonomous Paper Engine**: Honors explicit debit stop-losses inside `R07_POSITION_SIZE`, computes `FLOOR` & Kelly/VIX lot scaling, enforces portfolio correlation/delta caps and global kill switch, blocks unhedged single-leg momentum buys during midday chop (`11:45–13:15 IST`) while permitting AI-approved hedged spreads, and automates time-stops, 1R scale-outs, wing rolling, and AI-reversal hysteresis exits.
- **Event-Driven Backtester**: Realistic BSM option repricing, Indian F&O charges (brokerage, STT, exchange txn, SEBI fee, stamp duty, GST), `0-DTE` rollover, and parity with live Strategy Engine rules.
- **Terminal UI Routes**: 18 Next.js App Router views — `dashboard`, `market`, `option-chain`, `watchlist`, `ai-scanner`, `agents`, `strategy-lab`, `portfolio`, `paper-trading`, `approvals`, `orders`, `positions`, `risk`, `backtesting`, `journal`, `settings`, `system`, and `login`.

---

## Quick Start

### Docker Compose (Full Stack)

1. Copy the environment template and set strong secrets (`JWT_SECRET_KEY`, `ENCRYPTION_MASTER_KEY`, `POSTGRES_PASSWORD`, and optional `NVIDIA_API_KEY` / Angel One SmartAPI credentials):
   ```bash
   cp .env.example .env
   ```
2. Launch all services:
   ```bash
   docker compose -f docker-compose.yml -f infrastructure/docker/compose.dev.yml up -d --build
   ```
3. Apply database migrations:
   ```bash
   docker compose exec backend alembic upgrade head
   ```
4. Open the interfaces:
   - **Trading Terminal**: `http://localhost:3000`
   - **FastAPI Swagger Docs**: `http://localhost:8000/docs`
   - **Prometheus Metrics**: `http://localhost:9090`
   - **Grafana Dashboards**: `http://localhost:3001`

---

## Local Development & Verification

Using the root [`Makefile`](Makefile):

```bash
# Install backend (uv) and frontend (npm) dependencies
make setup

# Run Alembic migrations (automatically supports local async SQLite fallback)
make migrate

# Run backend lint & strict type checks (ruff + mypy) and frontend tsc/eslint
make lint

# Run backend Pytest suite (unit + integration + safety tests)
make test-backend

# Run Playwright frontend E2E tests
make test-frontend

# Verify zero committed secrets or unignored .env files
python scripts/security_audit.py
```

<details>
<summary><strong>Direct Backend / Frontend Commands (Windows & Linux/macOS)</strong></summary>

```bash
# Backend static checks & full Pytest suite
cd backend
ruff check app tests
mypy --no-incremental app
pytest -v --tb=short

# Frontend typecheck & ESLint
cd frontend
npm run typecheck
npm run lint
```

</details>

---

## Repository Layout

```text
.
├── backend/          # FastAPI API, quant/strategy/risk/execution/AI engines, Alembic & Pytest
├── frontend/         # Next.js 15 App Router terminal UI & Playwright E2E specs
├── workers/          # Celery tasks, SmartWebSocketV2 streamer, scanner & live monitor
├── infrastructure/   # Dockerfiles, Compose overlays, backup scripts, Prometheus & Grafana
├── scripts/          # Security audit, secret rotation, dev seeding & E2E automation
└── docs/             # Architecture, API, DB, AI, Risk, Compliance & Deployment guides
```

## Documentation

| Document | Topic | Document | Topic |
| :--- | :--- | :--- | :--- |
| [Architecture](docs/ARCHITECTURE.md) | System & service design | [Trading Rules](docs/TRADING_RULES.md) | Strategy & execution rules |
| [API Reference](docs/API.md) | REST & WebSocket contracts | [Compliance](docs/COMPLIANCE.md) | SEBI / NSE guardrails & audit |
| [Database](docs/DATABASE.md) | Schema, Timescale & migrations | [Backtesting](docs/BACKTESTING.md) | Event-driven simulator & costs |
| [AI Agents](docs/AI_AGENTS.md) | 9-agent NIM orchestration | [Deployment](docs/DEPLOYMENT.md) | Docker, TLS & production ops |
| [Risk Management](docs/RISK_MANAGEMENT.md) | 15-point gate & kill switch | [Security](SECURITY.md) | Vault crypto, RBAC & key rotation |
| [Implementation Plan](docs/IMPLEMENTATION_PLAN.md) | Phase roadmap & upgrades | — | — |
