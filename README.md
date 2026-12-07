# AI Options Intelligence

Production-grade, semi-automated Indian NSE F&O trading research, quantitative analytics, multi-agent AI evaluation, backtesting, paper trading, and risk-gated execution platform for **NIFTY**, **BANKNIFTY**, **FINNIFTY**, and eligible NSE F&O stock options.

> **Safety Default**: Live order execution is **disabled by default** (`TRADING_MODE=PAPER`, `LIVE_EXECUTION_ENABLED=false`). Every live order requires explicit user approval, fresh pre-trade price/margin/risk validation, and verified SEBI/NSE compliance gates.

## Core Stack

- **Backend**: Python 3.11 + FastAPI + SQLAlchemy 2.0 + Alembic + Celery + Structlog + Prometheus
- **Database & Time-Series**: PostgreSQL 16 + TimescaleDB (with SQLite async fallback for local development)
- **Cache & Messaging**: Redis 7 (Streams, Pub/Sub, Rate Limiter, Refresh Token Families, Circuit Breakers)
- **Frontend**: Next.js 15 (App Router) + TypeScript + Tailwind CSS + TradingView Lightweight Charts v5
- **Broker Adapter**: Angel One SmartAPI (`SmartConnect` + `SmartWebSocketV2`) with isolated `MockBrokerAdapter`
- **AI Inference**: Hosted NVIDIA NIM (`https://integrate.api.nvidia.com/v1`) with dynamic model discovery and 9 specialized agents
- **Testing & Quality**: Pytest + Ruff + Mypy + ESLint + TypeScript + Playwright + Security Audit

## Key Capabilities

- **Live Market & Option Chain Analytics**: Real-time tick streaming, scrip master parsing, BSM Greeks, Brent IV solver, regime classification, and market pulse / FII-DII / sector intelligence.
- **Deterministic Strategy & Risk Engine**: Defined-risk multi-leg option strategy catalog, `FLOOR` position sizing, 15-point deterministic risk validation, portfolio exposure guard, and global kill switch.
- **Multi-Agent AI Pipeline**: Hosted NVIDIA NIM orchestration with strict Pydantic schema validation and adaptive learning—AI agents cannot compute Greeks/sizing or override risk gates.
- **Paper Trading, Backtesting & Execution**: Isolated paper trading engine and auto-trader, event-driven backtester with Indian F&O transaction charges, hash-bound live proposal approvals, smart limit-chase execution, and order reconciliation.
- **Terminal UI & Alerts**: Multi-page Next.js trading terminal (Dashboard, Market, Option Chain, AI Scanner, Agents, Strategy Lab, Portfolio, Paper Trading, Approvals, Orders, Positions, Risk, Backtesting, Journal, Settings, System) with WebSocket streaming and optional Telegram notifications.

## Quick Start (Docker Compose)

1. Copy `.env.example` to `.env` and populate strong secrets (`JWT_SECRET_KEY`, `ENCRYPTION_MASTER_KEY`, `POSTGRES_PASSWORD`).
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
# Install dependencies
make setup

# Run backend migrations (uses SQLite fallback automatically if Docker postgres isn't resolving)
make migrate

# Run checks & tests
make lint
make test-backend
python scripts/security_audit.py
```

## Repository Layout

- `backend/` — FastAPI application, quantitative/risk/execution/AI engines, Alembic migrations, and Pytest suite
- `frontend/` — Next.js App Router trading terminal and Playwright E2E tests
- `workers/` — Celery tasks, market streamer, live position monitor, scanner, and reconciliation workers
- `infrastructure/` — Dockerfiles, Compose overrides, backup/restore scripts, Prometheus & Grafana configs
- `scripts/` — Security audit, secret rotation (`rotate_secrets.py`), dev seeding, and E2E runner
- `docs/` — Architecture, API, Database, AI Agents, Risk Management, Compliance, Backtesting, Security, and Deployment guides

## Documentation

See [`docs/`](docs/) for detailed documentation:
- [Architecture](docs/ARCHITECTURE.md) | [API Reference](docs/API.md) | [Database](docs/DATABASE.md)
- [AI Agents](docs/AI_AGENTS.md) | [Risk Management](docs/RISK_MANAGEMENT.md) | [Trading Rules](docs/TRADING_RULES.md)
- [Compliance](docs/COMPLIANCE.md) | [Backtesting](docs/BACKTESTING.md) | [Deployment](docs/DEPLOYMENT.md) | [Security](SECURITY.md)
