# Multi-Agent AI Architecture — Hosted NVIDIA NIM

## 1. Inference Provider & Dynamic Model Routing

- **Endpoint**: `https://integrate.api.nvidia.com/v1/chat/completions` (`Authorization: Bearer $NVIDIA_API_KEY`).
- **Model Discovery**: `GET /v1/models` syncs active catalog entries into `ai_model_registry` so retired model IDs are never hardcoded blindly.
- **Model Profiles** (`ai_model_configs`):
  - `PRIMARY_REASONING`: Strategy evaluation & complex market context.
  - `FAST_ANALYTICAL`: Market regime, technicals, option chain, Greeks, scalping extraction.
  - `INDEPENDENT_REVIEWER`: Adversarial challenge to primary conclusions.
  - `FALLBACK`: Invoked when primary inference fails/times out.

## 2. The Nine Specialized Agents

1. **Market Regime Agent** (`market_regime`)
2. **Technical Analysis Agent** (`technical`)
3. **Options Chain Agent** (`options_chain`) — strictly separates observed OI/spread facts from interpretation.
4. **Greeks and Volatility Agent** (`greeks_volatility`)
5. **Strategy Generation Agent** (`strategy`) — defined-risk only; never recommends naked short options.
6. **Scalping Agent** (`scalping`) — enforces explicit TTL & invalidation rules.
7. **Risk Management Agent** (`risk`) — qualitative commentary only; cannot override deterministic risk limits.
8. **Independent Trade Validation Agent** (`independent_validation`) — returns `APPROVE_FOR_RISK_CHECK`, `REJECT`, or `INSUFFICIENT_DATA`.
9. **Performance Agent** (`performance`) — offline post-trade review; cannot auto-modify live strategy rules.

## 3. Guardrails & Failure Handling

- Deterministic event triggers (`should_trigger_ai_analysis`) keep AI off the per-tick hot path.
- Every response is validated via Pydantic `extra="forbid"` schemas (`AIAnalysisResponse`, `AgentOutputEnvelope`) and scanned for prompt-injection directives.
- Consecutive failures trip `NIMCircuitBreaker`, degrading safely to `WAIT` without halting risk monitoring or order exits.
