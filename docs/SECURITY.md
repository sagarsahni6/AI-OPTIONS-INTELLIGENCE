# Security Documentation — AI Options Intelligence

Refer to [SECURITY.md](../SECURITY.md) for the full security policy and secret rotation steps.

## Implemented Hardening Checklist

- Argon2id password hashing (`argon2-cffi`).
- JWT access tokens (`15m`) + rotating refresh token families (`7d`) with reuse revocation in Redis.
- TOTP MFA enrollment & login enforcement (`pyotp`).
- RBAC roles (`ADMIN`, `TRADER`, `VIEWER`).
- AES-256-GCM credential vault (`CryptoVault`) with AAD binding for `encrypted_broker_credentials`.
- Automated secret/header redaction in `structlog` JSON logging.
- Strict CORS allowlist, security HTTP headers, sliding-window rate limiting, and sanitized exception envelopes.
- Non-root Docker containers, `read_only` production rootfs, and isolated internal `backend_net`.
