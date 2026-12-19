# Security Policy & Architecture — AI Options Intelligence

## 1. Security Controls

- **Password Storage**: Argon2id (`argon2-cffi`) with automatic rehashing on stronger parameters.
- **Session & JWT Architecture**:
  - Short-lived signed JWT access tokens (`15m` default).
  - Rotating refresh tokens tracked by `jti` and `family_id` in Redis (`user_sessions` DB backing). Refresh token reuse triggers automatic revocation of the entire session family.
- **Multi-Factor Authentication (MFA)**: RFC 6238 TOTP (`pyotp`) enrollment and verification.
- **Role-Based Access Control (RBAC)**: `ADMIN`, `TRADER`, `VIEWER`.
- **Credential & Secret Protection**:
  - Broker secrets (`ANGEL_API_KEY`, client password/PIN, TOTP secret) are encrypted at rest using AES-256-GCM / Fernet envelope encryption keyed by `ENCRYPTION_MASTER_KEY`.
  - Secrets are never logged (`structlog` redaction filter masks tokens, passwords, pins, API keys, and `Authorization` headers) and never sent to the browser or AI models.
- **HTTP Hardening**:
  - Strict CORS allowlist (`CORS_ORIGINS`).
  - Security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Permissions-Policy`, `Cache-Control: no-store` on auth routes). `Content-Security-Policy` is enforced at both layers: Caddy serves the frontend with a `default-src 'self'` policy (frame-ancestors 'none', object-src 'none'), and API responses carry `default-src 'none'` (docs pages excluded in dev).
  - Redis-backed sliding-window rate limiting. `X-Forwarded-For` is trusted only from loopback and the Caddy subnet (`FORWARDED_ALLOW_IPS`), so LAN clients cannot forge identities to bypass limits.
  - Observability surface is internal-only: `/metrics` requires `METRICS_ACCESS_TOKEN` when set, otherwise only direct private-network scrapes (Prometheus) are served; Caddy returns 404 for it. `/docs`, `/redoc`, `/openapi.json` are disabled in staging/production and never proxied publicly. `/system/health` and `/system/readiness` return minimal liveness/readiness to unauthenticated callers; mode, broker and recorder detail require a valid session. `/system/market-status` requires authentication.
  - Live execution is never re-armed by a restart: a persisted `runtime_execution_mode` row cannot restore `live_execution_enabled` at startup; re-enabling live requires the MFA-gated mode switch. Runtime setting overrides are validated through the full `Settings` schema.
  - Safety gates default ON (`LADDER_ENFORCE_LIVE_GATE`, `STRATEGY_ENFORCE_PROMOTION_GATE`, ML promotion gate). Missing/placeholder `JWT_SECRET_KEY`/`ENCRYPTION_MASTER_KEY` fail startup closed in every environment except tests or an explicit `ALLOW_EPHEMERAL_DEV_SECRETS=true` local opt-in.
  - Compose fails closed: `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `GRAFANA_ADMIN_PASSWORD` and `DOMAIN` (Caddy overlay) are required with no known defaults; Redis runs with `--requirepass`; the frontend container never receives the backend `.env`.
  - Backups are authenticated: AES-256-CBC + HMAC-SHA256 (PBKDF2, 600k iterations) over a `pg_dump` custom-format archive, verified and scratch-restored before touching the target database. See `docs/DEPLOYMENT.md` for the schedule and restore-drill procedure.
  - Sanitized API error envelopes (zero internal stack traces leaked).
- **AI Safety Boundaries**:
  - Hosted NVIDIA NIM models receive only sanitized analytical snapshots—never raw credentials, account IDs, or executable tools.
  - All LLM outputs are untrusted data parsed strictly by Pydantic schemas.
  - LLMs cannot place orders or override deterministic risk limits.

## 2. Secret Rotation Procedure

1. Generate new `JWT_SECRET_KEY` / `ENCRYPTION_MASTER_KEY` using `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
2. Rotate `ENCRYPTION_MASTER_KEY` by running the key-rotation management script (`scripts/rotate_secrets.py`) so stored `encrypted_broker_credentials` rows are re-encrypted atomically. Pass keys via `OLD_ENCRYPTION_MASTER_KEY`/`NEW_ENCRYPTION_MASTER_KEY` env vars or the interactive prompt - never as CLI arguments (visible in `ps` and shell history).
3. Rotating `JWT_SECRET_KEY` invalidates active refresh sessions; users re-authenticate cleanly.
4. Rotate Angel One SmartAPI key/TOTP and `NVIDIA_API_KEY` via your provider portal and update `.env` / container secrets manager; restart backend & workers.
5. Never commit `.env` files. Secret scanning is enforced by gitleaks in CI (full history); `scripts/security_audit.py` is only a fast local pre-check.

## 3. Reporting Vulnerabilities

If a security issue or trading safety bypass is discovered, immediately activate the Global Kill Switch (`POST /api/v1/risk/kill-switch/activate`) and keep `LIVE_EXECUTION_ENABLED=false` until patched and verified by tests.
