# Database Architecture — AI Options Intelligence

- **Engine**: PostgreSQL 16 + TimescaleDB
- **ORM / Migrations**: SQLAlchemy 2.0 (`asyncpg` runtime, `psycopg` migrations) + Alembic (`backend/migrations/versions/20261128_0001_initial_schema.py`)
- **Precision Rules**: Financial amounts use `NUMERIC(18, 4)`, ratios/Greeks use `NUMERIC(18, 6)`, all timestamps use `TIMESTAMPTZ` (UTC).

## Entity Groups

1. **User & Configuration**: `users`, `user_sessions`, `user_settings`, `encrypted_broker_credentials` (AES-256-GCM ciphertext only), `ai_model_configs`, `system_settings`.
2. **Market Data**: `instruments`, `instrument_expiries`, `market_sessions`, plus TimescaleDB hypertables `market_ticks`, `market_candles`, `market_quotes`, `option_chain_snapshots`, `option_contract_history`.
3. **Analytics**: `indicator_snapshots` (hypertable), `greeks_snapshots` (hypertable), `volatility_snapshots`, `regime_snapshots`, `liquidity_snapshots`.
4. **AI**: `ai_agents`, `ai_model_registry`, `ai_model_runs`, `ai_analysis`, `ai_agent_outputs`, `ai_prompt_versions`, `ai_cost_records`.
5. **Strategies**: `strategy_templates`, `strategy_versions`, `strategy_candidates`, `strategy_evaluations`.
6. **Live Trading**: `trade_signals`, `trade_proposals`, `trade_approvals`, `broker_orders`, `broker_order_events`, `executions`, `positions`, `position_events`, `trade_journal`.
7. **Isolated Paper Trading**: `paper_accounts`, `paper_orders`, `paper_executions`, `paper_positions`, `paper_position_events` (physically isolated from live tables).
8. **Risk**: `risk_profiles`, `risk_checks`, `risk_events`, `daily_risk_snapshots`, `kill_switch_events`.
9. **Backtesting**: `backtest_runs`, `backtest_parameters`, `backtest_trades`, `backtest_metrics`, `backtest_reports`.
10. **System & Compliance**: `audit_logs`, `application_events`, `notification_events`, `integration_health`, `compliance_attestations`.

## Retention & Backup Strategy

- High-frequency `market_ticks` and `market_quotes` hypertables apply 90-day TimescaleDB retention policies.
- Automated encrypted backups run via `infrastructure/backups/backup.sh` (`pg_dump | gzip | openssl enc -aes-256-cbc -pbkdf2`).
