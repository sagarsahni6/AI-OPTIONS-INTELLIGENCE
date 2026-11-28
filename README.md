# AI Options Intelligence

Production-grade, semi-automated Indian NSE F&O trading research, quantitative analytics, multi-agent AI evaluation, backtesting, paper trading, and risk-gated execution platform for **NIFTY**, **BANKNIFTY**, **FINNIFTY**, and eligible NSE F&O stock options.

> **Safety Default**: Live order execution is **disabled by default** (`TRADING_MODE=PAPER`, `LIVE_EXECUTION_ENABLED=false`). Every live order requires explicit user approval, fresh pre-trade price/margin/risk validation, and verified SEBI/NSE compliance gates.

## Core Stack

- **Backend**: Python 3.11 + FastAPI + SQLAlchemy 2.0 + Alembic + Celery + Structlog + Prometheus
- **Database & Time-Series**: PostgreSQL 16 + TimescaleDB
- **Cache & Messaging**: Redis 7 (Streams, Pub/Sub, Rate Limiter, Refresh Token Families, Circuit Breakers)
- **Frontend**: Next.js (App Router) + TypeScript + Tailwind CSS + TradingView Lightweight Charts v5
- **Broker Adapter**: Angel One SmartAPI (`SmartConnect` + `SmartWebSocketV2`) with isolated `MockBrokerAdapter`
- **AI Inference**: Hosted NVIDIA NIM (`https://integrate.api.nvidia.com/v1`) with dynamic model discovery and 9 specialized agents
- **Testing**: Pytest + Playwright

## Quick Start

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

## Documentation

See `docs/` for architecture, database, API, AI agents, risk management, security, SEBI/NSE compliance, backtesting, and deployment guides.
