# System Architecture — AI Options Intelligence

## 1. Architectural Pattern

AI Options Intelligence uses a **modular monolith** backend with strict internal domain boundaries, backed by asynchronous Celery/Redis workers and a Next.js App Router trading terminal.

```
NSE / Angel One SmartAPI
  -> Brokers Adapter Layer (AngelOneAdapter / MockBrokerAdapter)
  -> Market Data Ingestion Engine + Quality Gate
  -> Redis Streams & Cache + PostgreSQL/TimescaleDB
  -> Quantitative Engine (Decimal / NumPy / SciPy)
  -> Deterministic Event Detector
  -> NVIDIA NIM AI Orchestration (9 Specialized Agents)
  -> Strategy Decision Engine -> Independent Deterministic Risk Engine
  -> Proposal & Explicit User Approval Gate (or Isolated Paper Engine)
  -> SmartAPI Execution Adapter & Order Reconciliation Worker
```

## 2. Non-Negotiable Safety Invariants

1. **Deterministic Math Only**: LLMs never compute technical indicators, Greeks, IV, margin, or position sizing.
2. **Risk Authority**: AI agents cannot override the 15-point deterministic risk engine.
3. **Mode & Table Isolation**: `paper_accounts`, `paper_orders`, `paper_executions`, and `paper_positions` are physically separated from live `broker_orders`, `executions`, and `positions`.
4. **Live Execution Disabled by Default**: `TRADING_MODE=PAPER` and `LIVE_EXECUTION_ENABLED=false` until all safety tests pass and SEBI/NSE compliance checks (`NSE/INSP/77559`) are attested.
5. **Data Provenance**: Every metric carries an explicit provenance label (`LIVE`, `PAPER`, `BACKTEST`, `DELAYED`, `ESTIMATED`, `STALE`).

## 3. Security Architecture

- Argon2id password hashing + rotating JWT refresh families in Redis + RFC 6238 TOTP MFA + RBAC (`ADMIN`, `TRADER`, `VIEWER`).
- AES-256-GCM credential vault (`CryptoVault`) for broker secrets bound with user AAD.
- Automatic secret redaction in `structlog` JSON logs and correlation ID tracing (`X-Correlation-ID`).
