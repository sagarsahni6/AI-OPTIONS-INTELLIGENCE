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
  - Security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Content-Security-Policy`, `Cache-Control: no-store` on auth routes).
  - Redis-backed sliding-window rate limiting.
  - Sanitized API error envelopes (zero internal stack traces leaked).
- **AI Safety Boundaries**:
  - Hosted NVIDIA NIM models receive only sanitized analytical snapshots—never raw credentials, account IDs, or executable tools.
  - All LLM outputs are untrusted data parsed strictly by Pydantic schemas.
  - LLMs cannot place orders or override deterministic risk limits.

## 2. Secret Rotation Procedure

1. Generate new `JWT_SECRET_KEY` / `ENCRYPTION_MASTER_KEY` using `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
2. Rotate `ENCRYPTION_MASTER_KEY` by running the key-rotation management script (`scripts/rotate_secrets.py`) with old and new keys so stored `encrypted_broker_credentials` rows are re-encrypted atomically.
3. Rotating `JWT_SECRET_KEY` invalidates active refresh sessions; users re-authenticate cleanly.
4. Rotate Angel One SmartAPI key/TOTP and `NVIDIA_API_KEY` via your provider portal and update `.env` / container secrets manager; restart backend & workers.
5. Never commit `.env` files. Run secret scanning prior to every release.

## 3. Reporting Vulnerabilities

If a security issue or trading safety bypass is discovered, immediately activate the Global Kill Switch (`POST /api/v1/risk/kill-switch/activate`) and keep `LIVE_EXECUTION_ENABLED=false` until patched and verified by tests.
