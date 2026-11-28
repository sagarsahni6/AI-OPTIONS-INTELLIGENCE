# MASTER IMPLEMENTATION PROMPT

# AI OPTIONS INTELLIGENCE — PRODUCTION-GRADE INDIAN F&O TRADING PLATFORM

## 1. YOUR ROLE

Act as a principal software architect, senior Python engineer, quantitative developer, AI/ML engineer, financial systems engineer, DevOps engineer, cybersecurity engineer and professional frontend developer.

Your task is to DESIGN, BUILD, TEST, DEBUG and DOCUMENT a complete production-grade AI-powered Indian options trading platform named:

**AI OPTIONS INTELLIGENCE**

This is an implementation task, not a planning-only task.

You must inspect the existing repository before modifying anything. Preserve useful existing code, identify architectural weaknesses, create an implementation plan and then implement the actual working application in phases.

Do not stop after generating folder structures, placeholder files, mockups, documentation or pseudocode.

Every implemented feature must have working backend logic, frontend integration, validation, tests and appropriate error handling.

Do not claim that a feature is complete unless it is implemented and tested.

---

# 2. FINALIZED PROJECT CONFIGURATION

Use these decisions as fixed requirements.

| Configuration | Selection |
| --- | --- |
| Product | AI Options Intelligence |
| Market | Indian NSE F&O |
| Broker | Angel One SmartAPI |
| Instruments | NIFTY, BANKNIFTY, FINNIFTY and eligible NSE stock options |
| Trading | Options buying and selling |
| Trading styles | Scalping and intraday |
| Initial capital | ₹50,000 |
| Execution | Semi-automated |
| User approval | Required for every live order |
| AI infrastructure | Hosted NVIDIA NIM |
| AI architecture | Hybrid multi-model, multi-agent |
| Optimization | Accuracy and risk-adjusted performance |
| Backend | Python + FastAPI |
| Frontend | Next.js + TypeScript |
| Database | PostgreSQL |
| Time-series extension | TimescaleDB |
| Cache and messaging | Redis |
| Background jobs | Celery |
| Charts | Lightweight Charts |
| Deployment | Docker |
| Testing | Pytest + Playwright |
| Initial trading mode | Paper trading |

Do not introduce another broker as a mandatory dependency.

Keep the broker integration modular so that other brokers can be supported in the future.

# 3. CORE PRODUCT OBJECTIVE

Build an intelligent trading research and execution platform that:

1. Collects reliable real-time Indian market data.
2. Analyses underlying indices and eligible F&O instruments.
3. Analyses options chains and contract liquidity.
4. Calculates technical indicators and options Greeks.
5. Identifies market regimes.
6. Generates options buying and defined-risk selling strategies.
7. Analyses scalping and intraday opportunities.
8. Uses multiple AI models and specialized agents.
9. Independently validates every proposed trade.
10. Backtests strategies against historical data.
11. Runs live-market paper trading.
12. Displays opportunities for user approval.
13. Executes approved orders through Angel One, subject to applicable broker and exchange requirements.
14. Monitors open positions and manages configured exits.
15. Records every decision, rejection, order, execution and outcome.

The objective is to improve risk-adjusted trading performance.

Never promise guaranteed profits, guaranteed accuracy or a fixed daily return.

The platform must be capable of deciding NOT TO TRADE.

# 4. NON-NEGOTIABLE ENGINEERING PRINCIPLES

- Use modular monolith architecture initially.
- Separate market data, analytics, AI, strategies, risk and execution.
- Use asynchronous processing for real-time workflows.
- Never use an LLM for deterministic mathematical calculations.
- Never allow an LLM to directly place unrestricted broker orders.
- Never allow an AI model to override risk controls.
- Never use fabricated market data in live mode.
- Never silently fall back from live data to mock data.
- Label simulated, delayed, stale and live data correctly.
- All trading calculations must use decimal-safe financial arithmetic where appropriate.
- All market timestamps must be stored in UTC and displayed in Asia/Kolkata.
- Store instrument tokens and contract specifications dynamically.
- Never hardcode lot sizes, expiries, strike intervals or instrument eligibility.
- All broker operations must be idempotent where possible.
- All important operations must have audit logs.
- Every strategy must have explicit entry, exit and invalidation conditions.
- Every live order must have a separate user approval record.
- Reject stale trade proposals.
- Reject orders when broker connectivity or market data is unhealthy.

# 5. SYSTEM ARCHITECTURE

Implement the following data flow:

NSE/Broker Market Data
    |
    v
Angel One SmartAPI Adapter
    |
    v
Market Data Ingestion Engine
    |
    +---- Instrument Master
    +---- WebSocket Streaming
    +---- Historical Candles
    +---- Quote and Depth Data
    |
    v
Redis Streaming and Cache
    |
    v
Quantitative Analytics Engine
    |
    +---- Technical Indicators
    +---- Option Chain Analytics
    +---- Greeks and IV
    +---- Liquidity Analysis
    +---- Market Regime Detection
    |
    v
AI Orchestration Layer
    |
    +---- Market Regime Agent
    +---- Technical Agent
    +---- Options Chain Agent
    +---- Greeks Agent
    +---- Strategy Agent
    +---- Scalping Agent
    +---- Risk Agent
    +---- Independent Validation Agent
    +---- Performance Agent
    |
    v
Strategy Decision Engine
    |
    v
Independent Risk Engine
    |
    v
Trade Proposal
    |
    v
User Approval Interface
    |
    v
Final Pre-Trade Validation
    |
    v
Angel One Execution Adapter
    |
    v
Order Reconciliation
    |
    v
Position Monitoring
    |
    v
Trade Journal and Performance Analytics

AI inference must not sit in the critical path of every incoming market tick. Use deterministic event detection to decide when AI analysis is necessary.

# 6. HYBRID NVIDIA NIM AI ARCHITECTURE

Implement a provider-independent AI orchestration layer with hosted NVIDIA NIM as the primary inference provider.

Use the hosted NVIDIA API configuration:

Base URL:
<https://integrate.api.nvidia.com/v1>

Authentication:
Bearer token from NVIDIA_API_KEY.

Primary inference endpoint:
POST /chat/completions

Use the official NVIDIA NIM model catalog and documentation to determine currently available model IDs, request formats, model capabilities, rate limits and pricing.

Never assume a model remains available indefinitely.

Do not hardcode an unavailable model.

Implement configurable model routing through environment variables and database-backed configuration.

## 6.1 Model routing

Use different model profiles for different tasks:

A. Primary reasoning model

- Market context interpretation.
- Multi-factor strategy evaluation.
- Complex trade explanation.
- Strategy comparison.

B. Fast analytical model

- Event classification.
- Structured extraction.
- Short market summaries.
- Low-complexity analysis.

C. Independent reviewer model

- Challenge the primary analysis.
- Identify contradictory evidence.
- Check unsupported conclusions.
- Explain why a trade should be rejected.

D. Fallback model

- Activated only when the primary inference service is unavailable.
- Must pass the same output validation.
- Never bypass risk controls.

Model assignments must be configurable and benchmarked.

Do not assume that multiple models agreeing means a trade is correct.

## 6.2 AI inference requirements

Implement:

- OpenAI-compatible API client.
- Asynchronous inference.
- Request timeout.
- Retry with exponential backoff.
- Rate-limit handling.
- Model selection and routing.
- Token and inference-cost monitoring.
- Request correlation IDs.
- Structured JSON output.
- Pydantic schema validation.
- Response parsing and rejection.
- Model health monitoring.
- Circuit breaker.
- Fallback routing.
- Prompt versioning.
- Analysis caching where appropriate.

All model output must be treated as untrusted data.

Do not expose broker credentials, private account details or unrestricted tools to the model.

## 6.3 AI response schema

Every trading analysis must return structured data equivalent to:

{
  "analysis_id": "uuid",
  "timestamp": "ISO-8601",
  "instrument": "NIFTY",
  "market_regime": "BULLISH",
  "bias": "BULLISH",
  "confidence": 0,
  "supporting_evidence": [],
  "contradictory_evidence": [],
  "strategy_candidates": [],
  "data_quality": "VALID",
  "missing_data": [],
  "risk_flags": [],
  "decision": "WAIT",
  "explanation": "string"
}

Use enums, bounded numeric fields and strict validation.

Confidence is a model assessment, not a measured probability of profit.

Never convert an AI confidence score directly into position size.

# 7. MULTI-AGENT SYSTEM

Implement nine specialized agents.

## Agent 1: Market Regime Agent

Responsibilities:

- Trend identification.
- Bullish/bearish/sideways classification.
- Volatility regime.
- Opening market behaviour.
- Trend strength.
- Market breadth where reliable data is available.
- Event-risk awareness.

Outputs:

- Market regime.
- Bias.
- Supporting evidence.
- Invalidating conditions.

## Agent 2: Technical Analysis Agent

Analyse:

- EMA 9, 20, 50.
- VWAP.
- RSI.
- MACD.
- ATR.
- Bollinger Bands.
- Volume.
- Support and resistance.
- Swing highs and lows.
- Breakouts and retests.
- Price action.

Calculate indicators in Python.

The LLM may interpret calculated outputs but must not invent indicator values.

## Agent 3: Options Chain Agent

Analyse:

- Strike-wise OI.
- Change in OI.
- Volume.
- Put-call ratio.
- Call and put activity.
- ATM and nearby strikes.
- Bid-ask spread.
- Liquidity.
- Expiry structure.
- Unusual activity.

Do not infer institutional intent from OI alone.

Clearly distinguish observed data from interpretation.

## Agent 4: Greeks and Volatility Agent

Calculate or validate:

- Delta.
- Gamma.
- Theta.
- Vega.
- Implied volatility.
- IV percentile where sufficient historical data exists.
- Expected move.
- Time-to-expiry.

Use mathematically validated options-pricing implementations.

Document assumptions and limitations, particularly for American-style exercise, dividends and settlement conventions where applicable.

## Agent 5: Strategy Generation Agent

Generate and compare:

Buying:

- Long Call.
- Long Put.
- Bull Call Spread.
- Bear Put Spread.
- Other defined-risk debit structures.

Selling:

- Bull Put Spread.
- Bear Call Spread.
- Iron Condor.
- Iron Butterfly.
- Other defined-risk credit spreads.

Strategy eligibility must depend on actual capital, margin, liquidity, expiry and market conditions.

Do not recommend naked short options by default.

## Agent 6: Scalping Agent

Analyse:

- Short-term price momentum.
- VWAP interaction.
- Volume expansion.
- Breakout and retest.
- Bid-ask spread.
- Liquidity.
- Execution slippage.
- Short-duration risk.

Scalping proposals must have explicit time validity and invalidation rules.

## Agent 7: Risk Management Agent

Independently evaluate:

- Available capital.
- Margin.
- Maximum loss.
- Position sizing.
- Daily loss.
- Open exposure.
- Correlated positions.
- Contract liquidity.
- Volatility risk.
- Event risk.
- Exit feasibility.

This agent must not have permission to override the deterministic risk engine.

## Agent 8: Independent Trade Validation Agent

Challenge every proposed trade.

Check:

- Contradictory signals.
- Weak market data.
- Unsupported AI assumptions.
- Excessive spreads.
- Poor reward-to-risk.
- Unrealistic stop-loss.
- Expiry-related risk.
- Inadequate liquidity.
- Capital and margin mismatch.
- Potential duplicate positions.

Output:
APPROVE_FOR_RISK_CHECK
REJECT
INSUFFICIENT_DATA

The deterministic risk engine makes the final risk decision.

## Agent 9: Performance Agent

Analyse:

- Historical trade performance.
- Strategy-specific expectancy.
- Drawdown.
- Slippage.
- Model performance.
- Signal quality.
- Rejected trade quality.
- Market regime performance.

Do not allow the performance agent to automatically change live trading rules.

All strategy changes require versioning, testing and explicit administrative approval.

# 8. QUANTITATIVE ENGINE

Create an independent quantitative calculation library.

Implement:

- Technical indicators.
- OHLCV processing.
- Multi-timeframe analysis.
- Options chain analytics.
- Greeks.
- Implied volatility.
- Historical volatility.
- Market regime classification.
- Liquidity metrics.
- Bid-ask spread calculations.
- Expected move.
- Strategy payoff calculations.
- Break-even calculations.
- Margin estimates.
- Position sizing.

Supported timeframes:

- 1 minute.
- 3 minutes.
- 5 minutes.
- 15 minutes.
- 30 minutes.
- 60 minutes.
- Daily.

Do not assume that every timeframe is directly provided by the broker. Aggregate candles carefully when needed.

All calculations must have unit tests against known reference values.

# 9. STRATEGY ENGINE

Create a versioned strategy registry.

Every strategy must define:

- Strategy ID.
- Name.
- Market regime eligibility.
- Required indicators.
- Required market data.
- Entry conditions.
- Exit conditions.
- Stop-loss method.
- Target method.
- Maximum loss.
- Maximum holding period.
- Expiry constraints.
- Capital requirements.
- Margin requirements.
- Liquidity requirements.
- Invalidation rules.
- Backtest configuration.

Generate candidate strategies and score them using:

- Market regime compatibility.
- Historical out-of-sample expectancy.
- Profit factor.
- Drawdown.
- Liquidity.
- Spread costs.
- Slippage.
- Reward-to-risk.
- Capital usage.
- Current volatility.
- Execution feasibility.

Do not optimize solely for win rate.

Do not generate arbitrary numeric scores without a documented calculation.

If there is insufficient evidence, return WAIT.

# 10. CAPITAL AND RISK MANAGEMENT

Initial capital: ₹50,000.

Create configurable defaults:

- Initial risk per trade: 0.5% of capital.
- Maximum initial risk per trade: 1%.
- Suggested daily loss limit: 2%.
- Suggested weekly loss limit: 4%.
- Maximum simultaneous positions: 2.
- Pause after two consecutive losses.
- Naked short options: disabled.
- Averaging losing positions: disabled.
- Mandatory stop-loss and exit rules.
- Maximum capital exposure: configurable.

These are initial simulation settings, not proven optimal values.

The user must be able to modify permitted settings with confirmation and audit logging.

## 10.1 Deterministic risk checks

Before presenting a trade for approval:

1. Validate instrument.
2. Validate expiry.
3. Validate market data freshness.
4. Validate bid/ask.
5. Validate entry price.
6. Calculate maximum possible loss.
7. Calculate position size.
8. Verify capital.
9. Verify margin.
10. Check daily loss.
11. Check open exposure.
12. Check existing positions.
13. Check trading limits.
14. Check expiry and event risk.
15. Check broker restrictions.

Reject the proposal if any mandatory condition fails.

Use actual broker margin information where available. If unavailable, use conservative estimates and clearly label them as estimates. Never present an estimated margin as confirmed.

## 10.2 Position sizing

For a long option:

Quantity =
FLOOR(
  Maximum permitted trade loss /
  (Premium stop distance × Lot size)
)

For multi-leg positions, calculate maximum loss from the complete position payoff, including costs and execution assumptions.

Respect actual exchange lot sizes and quantity freeze limits obtained from current official instrument data.

## 10.3 Emergency controls

Implement:

- Global trading kill switch.
- Cancel pending orders.
- Block new positions.
- Emergency position exit workflow.
- Daily loss lockout.
- Broker disconnection lockout.
- Stale market data lockout.
- Repeated order failure lockout.
- Manual override with audit logging.

Never assume cancelling an order has succeeded until the broker confirms it.

# 11. ANGEL ONE SMARTAPI INTEGRATION

Official documentation:
<https://smartapi.angelone.in/docs>

Create a dedicated broker adapter.

Required modules:

- Authentication.
- TOTP/session workflow where required by the current API.
- Session renewal.
- Instrument master.
- Contract discovery.
- Historical candle data.
- Live WebSocket streaming.
- Quote retrieval.
- Order placement.
- Order modification.
- Order cancellation.
- Order book.
- Trade book.
- Position retrieval.
- Funds and margin.
- Reconciliation.

Implement:

- Connection health.
- Heartbeats.
- Automatic reconnect.
- Subscription management.
- Duplicate tick protection.
- Sequence/timestamp validation where available.
- API rate-limit management.
- Error classification.
- Retry handling.
- Order state reconciliation.

Do not invent unsupported SmartAPI endpoints.

Use the current official API schema.

Do not assume SmartAPI provides every historical option-chain field required for backtesting. Build a market data provider interface and support a properly licensed alternative data source when necessary.

Never scrape protected broker endpoints or bypass data entitlements.

## 11.1 Broker adapter interface

Define a common interface with operations equivalent to:

- authenticate()
- refresh_session()
- get_profile()
- get_instruments()
- get_quote()
- get_historical_candles()
- subscribe_market_data()
- unsubscribe_market_data()
- get_funds()
- get_margin()
- place_order()
- modify_order()
- cancel_order()
- get_order_book()
- get_trade_book()
- get_positions()

Normalize broker responses into internal Pydantic models.

Do not let broker-specific response formats leak into the strategy engine.

# 12. SEMI-AUTOMATED EXECUTION

The platform must operate with these modes:

1. OFFLINE.
2. BACKTEST.
3. PAPER.
4. LIVE_APPROVAL_REQUIRED.

Live mode must be disabled by default.

For every proposed live order:

1. Create a unique proposal ID.
2. Save the complete analysis snapshot.
3. Save data timestamps.
4. Save strategy version.
5. Calculate risk.
6. Run independent validation.
7. Display trade proposal.
8. Require authenticated user approval.
9. Apply an approval expiry.
10. Re-fetch current price and margin.
11. Recalculate quantity and risk.
12. Verify the proposal remains valid.
13. Submit the order.
14. Verify broker acceptance.
15. Reconcile actual fills.
16. Monitor position.
17. Record final outcome.

Approval must be bound to:

- Proposal ID.
- Instrument.
- Expiry.
- Strike.
- Option type.
- Side.
- Quantity.
- Order type.
- Price constraints.
- Maximum risk.
- Approval timestamp.

Any material change invalidates approval.

Prevent duplicate order placement using idempotency keys and broker-order reconciliation.

Do not automatically retry an order submission when its outcome is uncertain. First reconcile with the broker.

# 13. PAPER TRADING ENGINE

Build a genuine event-driven paper trading engine.

It must simulate:

- Order submission.
- Bid/ask execution.
- Market and limit orders.
- Partial fills.
- Slippage.
- Brokerage and charges.
- Stop-loss.
- Targets.
- Position updates.
- P&L.
- Order cancellation.
- Expiry.
- Trading-session closure.

Paper trading must use real market data when configured.

Never mix paper fills with actual broker fills.

Label every dashboard figure as LIVE, PAPER, BACKTEST, DELAYED or ESTIMATED.

# 14. BACKTESTING ENGINE

Build an event-driven backtesting framework.

Support:

- Historical underlying data.
- Historical option contract data.
- Strike and expiry selection.
- Entry and exit execution.
- Bid/ask spread.
- Slippage.
- Brokerage and statutory charges.
- Partial fills where modeled.
- Intraday square-off rules.
- Expiry-day handling.
- Defined-risk multi-leg strategies.

Implement:

- In-sample testing.
- Out-of-sample testing.
- Walk-forward validation.
- Parameter sensitivity.
- Market regime segmentation.
- Monte Carlo analysis where appropriate.
- Benchmark comparison.

Prevent:

- Look-ahead bias.
- Survivorship bias.
- Future instrument-master leakage.
- Overfitting.
- Unrealistic fill assumptions.
- Missing-data leakage.

Metrics:

- Net P&L.
- Win rate.
- Profit factor.
- Expectancy.
- Maximum drawdown.
- Sharpe ratio.
- Sortino ratio.
- Average winner.
- Average loser.
- Consecutive losses.
- Slippage.
- Brokerage and charges.
- Strategy performance by market regime.

Every backtest must record:

- Data source.
- Data period.
- Dataset version.
- Strategy version.
- Parameters.
- Cost assumptions.
- Execution assumptions.
- Software version.

# 15. DATABASE ARCHITECTURE

Use PostgreSQL with SQLAlchemy 2.0 and Alembic migrations.

Use TimescaleDB for suitable high-volume time-series data.

Create the following database entities:

USER AND CONFIGURATION:

- users
- user_settings
- encrypted_broker_credentials
- ai_model_configs
- risk_profiles
- system_settings

MARKET DATA:

- instruments
- instrument_expiries
- market_ticks
- market_candles
- market_quotes
- option_chain_snapshots
- option_contract_history
- market_sessions

ANALYTICS:

- indicator_snapshots
- greeks_snapshots
- volatility_snapshots
- regime_snapshots
- liquidity_snapshots

AI:

- ai_agents
- ai_model_registry
- ai_model_runs
- ai_analysis
- ai_agent_outputs
- ai_prompt_versions
- ai_cost_records

STRATEGIES:

- strategy_templates
- strategy_versions
- strategy_candidates
- strategy_evaluations

TRADING:

- trade_signals
- trade_proposals
- trade_approvals
- broker_orders
- broker_order_events
- executions
- positions
- position_events
- trade_journal

RISK:

- risk_profiles
- risk_checks
- risk_events
- daily_risk_snapshots
- kill_switch_events

BACKTEST:

- backtest_runs
- backtest_parameters
- backtest_trades
- backtest_metrics
- backtest_reports

SYSTEM:

- audit_logs
- application_events
- notification_events
- integration_health

Requirements:

- UUID primary keys where appropriate.
- Foreign key constraints.
- Database indexes.
- Unique constraints.
- Timestamps.
- Decimal numeric fields for financial values.
- JSONB for versioned analytical payloads where suitable.
- Data retention policies.
- Database migrations.
- Backup and recovery strategy.

Do not store passwords, API secrets or raw authentication tokens in ordinary database columns.

# 16. BACKEND API DESIGN

Build versioned REST APIs under /api/v1.

AUTH:
POST /auth/login
POST /auth/logout
POST /auth/refresh
GET /auth/me

DASHBOARD:
GET /dashboard/overview
GET /dashboard/market-status
GET /dashboard/performance
GET /dashboard/system-health

MARKET:
GET /market/indices
GET /market/instruments
GET /market/instruments/{symbol}
GET /market/candles
GET /market/quotes
GET /market/watchlist
GET /market/options/chain
GET /market/options/contract

ANALYTICS:
GET /analytics/indicators
GET /analytics/greeks
GET /analytics/volatility
GET /analytics/market-regime
GET /analytics/liquidity

AI:
POST /ai/analyze
POST /ai/scan
GET /ai/agents
GET /ai/agents/{agent_id}
GET /ai/runs
GET /ai/runs/{run_id}
GET /ai/models
GET /ai/health

STRATEGIES:
GET /strategies
POST /strategies/generate
GET /strategies/candidates
GET /strategies/{strategy_id}
POST /strategies/{strategy_id}/backtest

SIGNALS:
GET /signals
GET /signals/{signal_id}
POST /signals/{signal_id}/validate
POST /signals/{signal_id}/dismiss

APPROVALS:
GET /approvals
GET /approvals/{proposal_id}
POST /approvals/{proposal_id}/approve
POST /approvals/{proposal_id}/reject

TRADING:
GET /trading/orders
GET /trading/orders/{order_id}
GET /trading/positions
GET /trading/executions
GET /trading/funds
GET /trading/margin
POST /trading/orders
POST /trading/orders/{order_id}/cancel
POST /trading/positions/{position_id}/exit

RISK:
GET /risk/status
GET /risk/limits
PUT /risk/limits
GET /risk/events
POST /risk/kill-switch/activate
POST /risk/kill-switch/deactivate

BACKTEST:
POST /backtests
GET /backtests
GET /backtests/{backtest_id}
GET /backtests/{backtest_id}/trades
GET /backtests/{backtest_id}/metrics

PAPER:
GET /paper/account
GET /paper/orders
GET /paper/positions
POST /paper/reset

SYSTEM:
GET /system/health
GET /system/readiness
GET /system/integrations
GET /system/logs
GET /system/configuration

Validate all inputs with Pydantic.

Use strict authentication and authorization.

Do not expose sensitive internal errors or stack traces through API responses.

Document every endpoint with OpenAPI.

Implement pagination, filtering, rate limiting and request correlation IDs.

Do not permit generic live order placement to bypass trade approval and risk validation.

# 17. REAL-TIME COMMUNICATION

Use authenticated WebSockets for:

- Market prices.
- Option-chain updates.
- AI analysis status.
- New opportunities.
- Trade approval notifications.
- Order updates.
- Position updates.
- P&L.
- Risk alerts.
- System health.

Implement:

- Connection authentication.
- Subscription authorization.
- Heartbeats.
- Reconnection.
- Backpressure.
- Message validation.
- Sequence/timestamp handling.
- Disconnect recovery.

Do not broadcast one user's private account information to another user.

# 18. FRONTEND APPLICATION

Build a professional institutional-style trading terminal.

Design:

- Dark professional theme.
- Responsive layout.
- High-density trading information.
- Clear typography.
- Compact data tables.
- Consistent spacing.
- Accessible contrast.
- Keyboard-friendly interactions.
- Mobile-compatible layouts.

Use Next.js App Router and TypeScript.

Use reusable components and strict typing.

## 18.1 Dashboard pages

1. Overview
2. Live Market
3. Watchlist
4. Option Chain
5. AI Market Scanner
6. Strategy Lab
7. AI Agent Monitor
8. Trade Approvals
9. Open Positions
10. Order Book
11. Paper Trading
12. Backtesting
13. Trade Journal
14. Risk Center
15. Model Configuration
16. Broker Settings
17. System Monitoring

## 18.2 Overview dashboard

Display:

- Total capital.
- Available funds.
- Today's realized P&L.
- Unrealized P&L.
- Weekly P&L.
- Maximum drawdown.
- Daily loss remaining.
- Open positions.
- Pending approvals.
- Market regime.
- Broker connection.
- AI service status.
- Data freshness.

## 18.3 Live market screen

Include:

- NIFTY.
- BANKNIFTY.
- FINNIFTY.
- Eligible stock F&O watchlist.
- Candlestick charts.
- Multiple timeframes.
- VWAP.
- EMA.
- RSI.
- Volume.
- Support and resistance.
- Market regime indicator.

## 18.4 Options chain screen

Include:

- Expiry selector.
- Strike selector.
- Calls and puts.
- LTP.
- Bid and ask.
- Volume.
- OI.
- Change in OI.
- IV.
- Delta.
- Gamma.
- Theta.
- Vega.
- PCR.
- ATM highlighting.
- Liquidity warnings.

Show timestamps and missing fields clearly.

## 18.5 AI scanner

Display opportunity cards containing:

- Instrument.
- Strategy.
- Direction.
- Entry range.
- Stop-loss.
- Target.
- Maximum loss.
- Reward-to-risk.
- Expiry.
- Liquidity.
- Agent validation.
- Risk validation.
- Data freshness.
- Proposal expiry.

Sort by validated opportunity quality, not raw AI confidence.

## 18.6 Trade approval screen

Display the entire trade before approval.

Include:

- Buy/sell legs.
- Instrument.
- Contract.
- Quantity.
- Order type.
- Proposed entry.
- Stop-loss.
- Target.
- Estimated charges.
- Maximum loss.
- Margin requirement.
- Risk/reward.
- AI explanation.
- Contradictory evidence.
- Validation status.
- Approval expiry.

Require a clear confirmation action.

No automatic live execution without explicit approval.

## 18.7 AI agent monitor

Display:

- Agent name.
- Current task.
- Status.
- Model.
- Execution time.
- Input data timestamp.
- Output.
- Validation.
- Errors.
- Token consumption.
- Estimated inference cost.

Never display hidden chain-of-thought or private model reasoning. Display concise evidence-based explanations and decision summaries.

# 19. NOTIFICATIONS

Implement in-app notifications first.

Notification events:

- New opportunity.
- Opportunity rejected.
- Trade approval pending.
- Approval expired.
- Order accepted.
- Order rejected.
- Order partially filled.
- Stop-loss triggered.
- Target reached.
- Daily risk limit approached.
- Daily risk lockout.
- Broker disconnected.
- Market data stale.
- NVIDIA NIM unavailable.
- Trading session closed.

Design notification interfaces so Telegram or email can be added later.

Do not send duplicate alerts.

# 20. SECURITY REQUIREMENTS

Treat this application as a financial system.

Implement:

- Strong password hashing.
- Secure sessions.
- JWT access and refresh token rotation where applicable.
- MFA support.
- RBAC.
- CSRF protection where applicable.
- CORS restrictions.
- Rate limiting.
- SQL injection protection.
- XSS prevention.
- Secure HTTP headers.
- Input validation.
- Encrypted secrets.
- Secure WebSockets.
- Audit logging.
- Dependency vulnerability scanning.
- Secret scanning.
- Docker security.
- Least-privilege permissions.
- Backup encryption.

Never:

- Hardcode API keys.
- Commit .env files.
- Put broker credentials in frontend code.
- Expose NVIDIA API keys to the browser.
- Store passwords in logs.
- Log authentication headers.
- Trust LLM-generated tool instructions.
- Allow an AI agent to execute arbitrary Python or shell commands.

Create:

- .env.example
- .gitignore
- SECURITY.md
- security configuration.
- Secret rotation documentation.

# 21. REGULATORY COMPLIANCE GATE

This system operates in the Indian securities market.

Before enabling live order execution:

1. Research current SEBI circulars.
2. Research current NSE implementation standards.
3. Verify Angel One's current SmartAPI and retail algo permissions.
4. Determine the applicable registration, approval and order-origin requirements.
5. Verify applicable static IP requirements.
6. Verify broker-supported hosting arrangements.
7. Verify order tagging, rate limits and exchange restrictions.
8. Document the applicable requirements.
9. Obtain necessary broker permissions.
10. Keep live execution disabled until all required checks are satisfied.

Important: Do not assume that manual user approval automatically exempts API-generated orders from retail algo requirements.

Review the latest NSE and SEBI rules, including the November 20, 2026 NSE circular on tech-savvy retail investors and static IP usage.

Do not implement a workaround that misclassifies a user or bypasses broker/exchange controls.

The hosted NVIDIA NIM service is for AI inference. It must not be assumed to be an approved trading execution or order-routing environment.

Keep AI inference, strategy research and broker execution as separate architectural services.

# 22. LOGGING AND MONITORING

Use structured JSON logging.

Track:

- API latency.
- WebSocket connection health.
- Market data latency.
- Data gaps.
- AI inference latency.
- Model errors.
- Strategy execution time.
- Risk rejection count.
- Order submission latency.
- Order reconciliation errors.
- Database performance.
- Redis health.
- Background task failures.

Use Prometheus and Grafana where practical.

Create readiness and liveness endpoints.

Implement alerting for critical failures.

# 23. TESTING STRATEGY

Use Pytest for backend testing and Playwright for frontend testing.

## Unit tests

Test:

- Indicators.
- Greeks.
- IV.
- Position sizing.
- Strategy payoffs.
- Risk calculations.
- Order validation.
- Market data normalization.
- Agent response validation.
- Timezone conversions.

## Integration tests

Test:

- Database.
- Redis.
- FastAPI.
- NVIDIA NIM mock client.
- Angel One mock adapter.
- WebSocket.
- Background workers.
- Order reconciliation.

## Trading safety tests

Test:

- Duplicate order prevention.
- Expired approvals.
- Stale prices.
- Incorrect lot sizes.
- Insufficient funds.
- Excessive margin.
- Daily loss lockout.
- Kill switch.
- Partial fills.
- Unknown broker order status.
- Broker disconnection.
- Invalid stop-loss.
- Invalid multi-leg strategies.
- Expiry changes.

## AI tests

Test:

- Malformed JSON.
- Missing fields.
- Contradictory agent outputs.
- Hallucinated values.
- Unavailable models.
- Timeout.
- Rate limits.
- Prompt injection.
- Model disagreement.
- Fallback model.
- Unavailable inference service.

## Frontend tests

Test:

- Login.
- Dashboard rendering.
- Option-chain updates.
- AI scanner.
- Approval and rejection.
- Paper orders.
- Risk settings.
- Kill switch.
- Responsive layout.

## Acceptance requirement

No live trading capability may be enabled if critical safety tests fail.

# 24. DEPLOYMENT

Create Docker Compose configuration for:

- Frontend.
- Backend.
- PostgreSQL.
- Redis.
- Celery worker.
- Celery beat.
- Market data worker.
- AI worker.
- Reconciliation worker.
- Monitoring.

Provide separate configurations for:

- Local development.
- Testing.
- Staging.
- Production.

Use health checks, persistent volumes, backups and secure secrets.

Do not bundle a self-hosted GPU requirement for hosted NVIDIA NIM.

Document VPS sizing and resource requirements.

Keep market data and execution services isolated from frontend availability.

# 25. COMPLETE PROJECT FOLDER STRUCTURE

Use this structure as the starting architecture. Adjust only when there is a documented engineering reason.

ai-options-intelligence/
│
├── frontend/
│   ├── app/
│   │   ├── login/
│   │   ├── dashboard/
│   │   ├── market/
│   │   ├── watchlist/
│   │   ├── option-chain/
│   │   ├── ai-scanner/
│   │   ├── strategy-lab/
│   │   ├── agents/
│   │   ├── approvals/
│   │   ├── positions/
│   │   ├── orders/
│   │   ├── paper-trading/
│   │   ├── backtesting/
│   │   ├── journal/
│   │   ├── risk/
│   │   ├── settings/
│   │   └── system/
│   ├── components/
│   │   ├── dashboard/
│   │   ├── charts/
│   │   ├── market/
│   │   ├── option-chain/
│   │   ├── ai/
│   │   ├── trading/
│   │   ├── risk/
│   │   └── common/
│   ├── hooks/
│   ├── lib/
│   ├── services/
│   ├── types/
│   ├── tests/
│   └── package.json
│
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── api/
│   │   │   └── v1/
│   │   ├── core/
│   │   ├── auth/
│   │   ├── database/
│   │   ├── models/
│   │   ├── schemas/
│   │   ├── repositories/
│   │   ├── market_data/
│   │   │   ├── ingestion/
│   │   │   ├── streaming/
│   │   │   ├── historical/
│   │   │   ├── normalization/
│   │   │   └── quality/
│   │   ├── brokers/
│   │   │   ├── base.py
│   │   │   └── angel_one/
│   │   ├── analytics/
│   │   ├── indicators/
│   │   ├── option_chain/
│   │   ├── greeks/
│   │   ├── volatility/
│   │   ├── regimes/
│   │   ├── ai/
│   │   │   ├── orchestration/
│   │   │   ├── agents/
│   │   │   ├── models/
│   │   │   ├── nim/
│   │   │   ├── prompts/
│   │   │   ├── schemas/
│   │   │   └── evaluation/
│   │   ├── strategies/
│   │   ├── backtesting/
│   │   ├── risk/
│   │   ├── execution/
│   │   ├── paper_trading/
│   │   ├── portfolio/
│   │   ├── journal/
│   │   ├── notifications/
│   │   ├── websocket/
│   │   ├── monitoring/
│   │   └── audit/
│   ├── migrations/
│   ├── tests/
│   ├── pyproject.toml
│   └── alembic.ini
│
├── workers/
│   ├── market_stream.py
│   ├── analytics_worker.py
│   ├── ai_worker.py
│   ├── scanner_worker.py
│   ├── paper_execution_worker.py
│   └── reconciliation_worker.py
│
├── infrastructure/
│   ├── docker/
│   ├── monitoring/
│   ├── backups/
│   ├── deployment/
│   └── scripts/
│
├── docs/
│   ├── ARCHITECTURE.md
│   ├── IMPLEMENTATION_PLAN.md
│   ├── API.md
│   ├── DATABASE.md
│   ├── AI_AGENTS.md
│   ├── TRADING_RULES.md
│   ├── RISK_MANAGEMENT.md
│   ├── SECURITY.md
│   ├── COMPLIANCE.md
│   ├── BACKTESTING.md
│   └── DEPLOYMENT.md
│
├── scripts/
├── .env.example
├── .gitignore
├── docker-compose.yml
├── Makefile
├── README.md
└── SECURITY.md

# 26. IMPLEMENTATION PHASES

Implement in the following order.

PHASE 0 — REPOSITORY AUDIT

- Inspect repository.
- Identify existing code.
- Detect bugs.
- Document architecture.
- Check dependencies.
- Identify incomplete functionality.
- Create implementation plan.

PHASE 1 — FOUNDATION

- FastAPI.
- Next.js.
- PostgreSQL.
- Redis.
- Authentication.
- Docker.
- Logging.
- Database migrations.

PHASE 2 — BROKER AND MARKET DATA

- Angel One adapter.
- Instrument master.
- Historical data.
- WebSocket.
- Market data validation.
- Real-time dashboard.

PHASE 3 — QUANTITATIVE ENGINE

- Indicators.
- Options chain.
- Greeks.
- Volatility.
- Market regime.
- Liquidity analytics.

PHASE 4 — AI INFRASTRUCTURE

- NVIDIA NIM client.
- Model registry.
- Model routing.
- Agent orchestration.
- Nine agents.
- Structured outputs.
- Independent validation.

PHASE 5 — STRATEGY ENGINE

- Buying strategies.
- Defined-risk selling strategies.
- Scalping.
- Intraday.
- Strategy scoring.
- Proposal generation.

PHASE 6 — RISK MANAGEMENT

- Position sizing.
- Capital checks.
- Margin checks.
- Exposure limits.
- Daily loss controls.
- Kill switch.

PHASE 7 — BACKTESTING

- Historical option data.
- Execution simulation.
- Cost model.
- Walk-forward validation.
- Performance analytics.

PHASE 8 — PAPER TRADING

- Live market data.
- Virtual order execution.
- Simulated positions.
- P&L.
- Trade journal.
- System monitoring.

PHASE 9 — LIVE APPROVAL WORKFLOW

- Approval interface.
- Broker order integration.
- Pre-trade validation.
- Order reconciliation.
- Position monitoring.
- Regulatory and broker permission checks.

PHASE 10 — PRODUCTION HARDENING

- Security audit.
- Load testing.
- Failure recovery.
- Backup and restore.
- Monitoring.
- Documentation.
- Production deployment.

At the end of every phase:

1. Run relevant tests.
2. Fix failures.
3. Review logs.
4. Verify integration.
5. Update documentation.
6. Commit a meaningful checkpoint if Git is available.
7. Report actual completion.

Do not skip phases or mark incomplete features as complete.

# 27. DEFINITION OF DONE

The project is not complete until:

- Frontend runs.
- Backend runs.
- Database migrations succeed.
- Authentication works.
- Angel One integration is implemented.
- Market data is validated.
- Quantitative calculations pass tests.
- NVIDIA NIM integration works with configured credentials.
- All nine agents return validated outputs.
- Strategy generation works.
- Risk engine independently rejects unsafe trades.
- Backtesting produces reproducible reports.
- Paper trading works against configured market data.
- Approval workflow works.
- Duplicate order prevention works.
- Kill switch works.
- Order reconciliation works.
- Security checks pass.
- Documentation is complete.
- Docker deployment works.
- Critical tests pass.

Live execution must remain disabled until regulatory, broker, exchange and safety requirements have been verified.

# 28. REQUIRED DEVELOPER WORKFLOW

Start immediately.

STEP 1:
Inspect the current repository, its language, framework, existing files, dependencies and implementation status.

STEP 2:
Create an audit report and implementation checklist.

STEP 3:
Create or repair the project foundation.

STEP 4:
Implement Phase 1 completely.

STEP 5:
Run tests and debug all issues.

STEP 6:
Continue with the next phase only after the previous phase has passed its acceptance criteria.

If a dependency, API, endpoint, model or market-data field is uncertain:

- Research official documentation.
- Verify its current availability.
- Do not invent an implementation.
- Record the limitation.
- Provide a working adapter or safe alternative where possible.

If API credentials are missing:

- Build the integration.
- Provide a mock adapter for automated tests.
- Provide setup instructions.
- Do not pretend to have tested live broker connectivity.

Do not stop merely because credentials are unavailable.

# 29. FINAL DELIVERABLES

Produce:

1. Complete working source code.
2. Full frontend application.
3. FastAPI backend.
4. Angel One adapter.
5. NVIDIA NIM integration.
6. Multi-agent orchestration.
7. Quantitative engine.
8. Strategy library.
9. Risk engine.
10. Backtesting framework.
11. Paper trading engine.
12. Approval workflow.
13. Database migrations.
14. Automated tests.
15. Docker deployment.
16. Environment configuration template.
17. Security documentation.
18. Compliance checklist.
19. Complete setup instructions.
20. Production deployment guide.
21. Phase completion report.
22. Known limitations and unresolved issues.

FINAL INSTRUCTION:

Build AI OPTIONS INTELLIGENCE as a reliable, secure, testable and maintainable trading platform.

Prioritize data integrity, mathematical correctness, risk management and execution safety over unnecessary AI complexity or decorative UI.

Do not optimize for the number of trades.

Do not optimize for a fabricated win rate.

Do not allow AI confidence to override financial risk.

The best decision must sometimes be NO TRADE.

Start with the repository audit and then implement the application phase by phase. Do not finish with another proposal. Deliver actual working code.
