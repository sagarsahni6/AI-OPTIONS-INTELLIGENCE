# REST & WebSocket API Reference — AI Options Intelligence

Base REST Prefix: `/api/v1` (Interactive OpenAPI: `/docs`, `/openapi.json`)
Prometheus Metrics: `GET /metrics`
WebSocket Stream: `WS /ws/v1/stream?token=<jwt_access_token>`

## 1. Authentication (`/api/v1/auth`)
- `POST /auth/bootstrap` — Initialize first `ADMIN` user (disabled once any user exists).
- `POST /auth/users` — Admin creates `TRADER` / `VIEWER` users.
- `POST /auth/login` — Authenticate with password + TOTP MFA code (when enabled).
- `POST /auth/refresh` — Rotate refresh token family; revokes entire session chain on token reuse.
- `POST /auth/logout` — Revoke current/all sessions.
- `GET /auth/me` — Current authenticated user profile.
- `POST /auth/mfa/setup` & `POST /auth/mfa/verify` — TOTP MFA enrollment & verification.

## 2. Dashboard (`/api/v1/dashboard`)
- `GET /dashboard/overview` — Capital, available funds, realized/unrealized P&L, daily headroom, kill-switch status, provenance badge.
- `GET /dashboard/market-status` — NSE market open status (IST), indices quotes.
- `GET /dashboard/performance` — Closed journal performance metrics.
- `GET /dashboard/system-health` — Integration & lockout status.

## 3. Market Data (`/api/v1/market`)
- `POST /market/instruments/sync` — Sync Angel One `OpenAPIScripMaster.json` (or mock catalog).
- `GET /market/indices` — NIFTY, BANKNIFTY, FINNIFTY quotes.
- `GET /market/instruments` & `GET /market/instruments/{symbol}` — Dynamic contract specs.
- `GET /market/candles` — OHLCV candles (`1m`, `3m`, `5m`, `15m`, `30m`, `60m`, `1D`).
- `GET /market/quotes` — Validated quote with bid/ask spread & freshness warnings.
- `GET /market/watchlist` — Eligible NSE F&O watchlist with lot sizes and freeze limits.
- `GET /market/options/chain` & `GET /market/options/contract` — Enriched option chain with BSM Greeks, IV, PCR, expected move, liquidity score.

## 4. Quantitative Analytics (`/api/v1/analytics`)
- `GET /analytics/indicators` — EMA 9/20/50, session VWAP, RSI(14), MACD, ATR(14), ADX(14), BB, S/R, breakout signal.
- `GET /analytics/greeks` — Strike-level BSM European Delta, Gamma, Theta, Vega, IV.
- `GET /analytics/volatility` — HV(20), Parkinson HV, ATM IV, IV percentile/rank, 1-SD expected move.
- `GET /analytics/market-regime` — Deterministic regime & bias classification.
- `GET /analytics/liquidity` — Bid-ask spread and 0–100 liquidity scoring.

## 5. AI Orchestration (`/api/v1/ai`)
- `POST /ai/analyze` & `POST /ai/scan` — Trigger-gated 9-agent analysis pipeline.
- `GET /ai/agents` & `GET /ai/agents/{agent_id}` — Agent metadata, model routing, latest validated summaries.
- `GET /ai/runs` & `GET /ai/runs/{run_id}` — AI run traces and token/cost telemetry.
- `GET /ai/models`, `PUT /ai/models/config`, `POST /ai/models/sync`, `GET /ai/health`.

## 6. Strategies & Signals (`/api/v1/strategies`, `/api/v1/signals`)
- `GET /strategies`, `GET /strategies/{strategy_id}`, `POST /strategies/generate`, `GET /strategies/candidates`, `POST /strategies/{strategy_id}/backtest`.
- `GET /signals`, `GET /signals/{signal_id}`, `POST /signals/{signal_id}/validate`, `POST /signals/{signal_id}/dismiss`.

## 7. Approvals & Execution (`/api/v1/approvals`, `/api/v1/trading`)
- `GET /approvals`, `POST /approvals/proposals`, `GET /approvals/{proposal_id}`, `POST /approvals/{proposal_id}/approve`, `POST /approvals/{proposal_id}/reject`.
- `GET /trading/orders`, `GET /trading/orders/{order_id}`, `POST /trading/orders` (requires approved non-expired proposal + compliance gate), `POST /trading/orders/{order_id}/cancel`, `GET /trading/positions`, `POST /trading/positions/{position_id}/exit`, `GET /trading/executions`, `GET /trading/funds`, `GET /trading/margin`, `POST /trading/reconcile`.

## 8. Risk, Backtesting, Paper, Journal, Compliance, System
- `/api/v1/risk/*`: `status`, `limits` (`GET`/`PUT`), `events`, `evaluate`, `kill-switch/activate`, `kill-switch/deactivate`.
- `/api/v1/backtests/*`: `POST`, `GET`, `/{id}`, `/{id}/trades`, `/{id}/metrics`.
- `/api/v1/paper/*`: `account`, `orders`, `positions`, `positions/{id}/exit`, `monitor`, `reset`.
- `/api/v1/journal`, `/api/v1/notifications`, `/api/v1/compliance/*`, `/api/v1/system/*`.
