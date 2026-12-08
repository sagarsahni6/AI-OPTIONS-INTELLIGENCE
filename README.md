# AI Options Intelligence

Production-grade, semi-automated Indian NSE F&O trading research, quantitative analytics, multi-agent AI evaluation, event-driven backtesting, autonomous paper trading, and risk-gated execution platform for **NIFTY**, **BANKNIFTY**, **FINNIFTY**, and eligible NSE F&O stocks/options.

> **Safety Default**: Live order execution is **disabled by default** (`TRADING_MODE=PAPER`, `LIVE_EXECUTION_ENABLED=false`). Every live order requires explicit user approval, hash-bound proposal verification, fresh pre-trade price/margin/risk validation, and verified SEBI/NSE compliance gates.

## Core Stack

- **Backend**: Python 3.11 + FastAPI + SQLAlchemy 2.0 + Alembic + Celery + Structlog + Prometheus
- **Database & Time-Series**: PostgreSQL 16 + TimescaleDB (with SQLite async fallback for local development)
- **Cache & Messaging**: Redis 7 (Streams, Pub/Sub, Rate Limiter, Refresh Token Families, Circuit Breakers)
- **Frontend**: Next.js 15 (App Router) + TypeScript + Tailwind CSS + TradingView Lightweight Charts v5
- **Broker Adapter**: Angel One SmartAPI (`SmartConnect` + `SmartWebSocketV2`) with offline/paper `MockBrokerAdapter` (plus Encrypted Credentials Vault)
- **AI Inference**: Hosted NVIDIA NIM (`https://integrate.api.nvidia.com/v1`) with dynamic model discovery, profile-based routing, and 9 specialized agents
- **Testing & Quality**: Pytest + Ruff + Mypy + ESLint + TypeScript + Playwright + Security Audit

## Key Capabilities

- **Live Market & Quantitative Microstructure Engine**:
  - Real-time SmartWebSocketV2 streaming and SmartAPI REST quoting with provenance checks (5s spot threshold, 20s option-chain leg tolerance for equity options), ScripMaster parsing, pure-Python BSM Greeks (`erf`/`exp`), and Brent IV solver.
  - Quantitative market context: Dealer Net GEX (pinning vs. acceleration), Gamma Flip strike, Max Pain, OI support/resistance walls, ΔOI buildup flow, Volatility Risk Premium (`VRP = ATM IV - HV/Parkinson`), persisted IV Percentile (`IVP`), 25D skew, MTF confluence (`5m`/`15m`/`60m`/`1D` SuperTrend/ADX/EMA), VWAP/CPR, ORB, Volume Profile, Market Pulse, and sector rotation.
- **24 Defined-Risk Strategies & Scoring Engine**:
  - 24 defined-risk strategies across `BUYING`, `SCALPING`, and `DEFINED_RISK_SELLING` (`OPTIONS`, `FUTURES`, `EQUITY`), including directional spreads, Iron Condors, Iron Butterflies, `0-DTE` Decay Flies, OI-Wall Credit Spreads, Low-IV Squeeze Straddles, Calendar Term Spreads, and Pair Relative Strength Spreads.
  - Budget-calibrated wing tightening, VRP/GEX/OI-wall quant scoring (restricting single-leg IV-crush vetoes away from hedged spreads/futures), strategy-specific POP and Expected Value (`EV`) computation, and closed-loop learning calibration from closed journal outcomes.
- **Multi-Agent AI Pipeline (9 Agents via NVIDIA NIM)**:
  - Runs 9 structured agents (`market_regime`, `technical`, `options_chain`, `greeks_volatility`, `strategy`, `scalping`, `risk`, `independent_validation`, `performance`) using strict Pydantic `AgentOutputEnvelope` validation.
  - Profile routing across `PRIMARY_REASONING`, `FAST_ANALYTICAL`, `INDEPENDENT_REVIEWER`, and `FALLBACK` supporting flagship NVIDIA NIM models (`nvidia/nemotron-3.5-super-vl-120b-a12b`, `nvidia/nemotron-3-ultra-550b-a55b`, `nvidia/nemotron-3.5-lightning-30b-a3b`, `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`), low-latency structured JSON mode (`enable_thinking=False`), circuit breaker protection, and fail-closed adversarial review.
  - AI agents cannot compute Greeks/sizing or bypass the deterministic 15-point risk engine.
- **Autonomous Paper Trading, Backtesting & Risk-Gated Execution**:
  - Multi-leg paper basket execution honoring explicit debit basket stop-losses inside `R07_POSITION_SIZE`, `FLOOR` position sizing, Kelly/VIX lot scaling, portfolio correlation/delta guard, global kill switch, session & midday chop guards (blocking unhedged single-leg buys while permitting AI-approved hedged spreads), and lifecycle management (time-stops, 1R partial scale-out, wing rolling, AI reversal hysteresis exits).
  - Event-driven backtester with realistic BSM repricing, Indian NSE F&O charges (brokerage, STT, exchange txn, SEBI fee, stamp duty, GST), `0-DTE` rollover, and strategy-engine parity.
  - Hash-bound live trade approvals, smart limit-chase execution, and broker order/position reconciliation.
- **Terminal UI & Alerts**:
  - Next.js 15 terminal routes: `dashboard`, `market`, `option-chain`, `watchlist`, `ai-scanner`, `agents`, `strategy-lab`, `portfolio`, `paper-trading`, `approvals`, `orders`, `positions`, `risk`, `backtesting`, `journal`, `settings`, and `system`.
  - Live WebSocket streams (`market:quotes`, `market:options`, `ai:status`, `positions:updates`) and optional Telegram trade notifications.

## Quick Start (Docker Compose)

1. Copy `.env.example` to `.env` and populate strong secrets (`JWT_SECRET_KEY`, `ENCRYPTION_MASTER_KEY`, `POSTGRES_PASSWORD`, and optional `NVIDIA_API_KEY` / Angel One credentials).
2. Start services via Docker Compose:
   ```bash
   docker compose -f docker-compose.yml -f infrastructure/docker/compose.dev.yml up -d --build
   ```
3. Run database migrations:
   ```bash
   docker compose exec backend alembic upgrade head
   ```
4. Access:
   - Terminal UI: `http://localhost:3000`
   - FastAPI OpenAPI Docs: `http://localhost:8000/docs`
   - Prometheus: `http://localhost:9090`
   - Grafana: `http://localhost:3001`

## Local Development & Verification

```bash
# Install dependencies (backend via uv, frontend via npm)
make setup

# Run backend migrations (uses SQLite async fallback when Docker postgres is not active)
make migrate

# Run static checks (ruff, mypy, tsc, eslint)
make lint

# Run backend tests & security audit
make test-backend
python scripts/security_audit.py

# Run frontend checks
cd frontend && npm run typecheck && npm run lint
```

## Repository Layout

- `backend/` — FastAPI application, quantitative/strategy/risk/execution/AI engines, Alembic migrations, and Pytest suite
- `frontend/` — Next.js 15 App Router trading terminal and Playwright E2E suite
- `workers/` — Celery tasks, market streamer, live position monitor, scanner, and reconciliation workers
- `infrastructure/` — Dockerfiles, Compose overrides, backup/restore scripts, Prometheus & Grafana configs
- `scripts/` — Security audit (`security_audit.py`), secret rotation (`rotate_secrets.py`), dev seeding, and E2E runner
- `docs/` — Architecture, API, Database, AI Agents, Risk Management, Compliance, Backtesting, Implementation Plan, Security, and Deployment guides

## Documentation

See [`docs/`](docs/) for detailed documentation:
- [Architecture](docs/ARCHITECTURE.md) | [API Reference](docs/API.md) | [Database](docs/DATABASE.md) | [Implementation Plan](docs/IMPLEMENTATION_PLAN.md)
- [AI Agents](docs/AI_AGENTS.md) | [Risk Management](docs/RISK_MANAGEMENT.md) | [Trading Rules](docs/TRADING_RULES.md)
- [Compliance](docs/COMPLIANCE.md) | [Backtesting](docs/BACKTESTING.md) | [Deployment](docs/DEPLOYMENT.md) | [Security](SECURITY.md)
