# Deployment & Operations Guide — AI Options Intelligence

## 1. Architecture & Resource Sizing

Hosted NVIDIA NIM (`https://integrate.api.nvidia.com/v1`) handles LLM inference remotely; **no self-hosted GPU is required**.

Because the initial Alembic migration enables the `timescaledb` PostgreSQL extension and creates hypertables, and Angel One SmartAPI relies on persistent WebSockets (`SmartWebSocketV2`) plus a whitelisted static IP in India, deploy onto a **Linux VPS in India** (`ap-mumbai-1`, `ap-south-1`, `asia-south1`, or `blr1`) with Docker Compose rather than serverless/ephemeral PaaS tiers.

| Environment | Recommended VPS Specs | Notes |
| --- | --- | --- |
| Local Dev | 4 vCPU, 8 GB RAM, 30 GB SSD | `compose.dev.yml` with hot reload |
| Staging | 4 vCPU, 8 GB RAM, 50 GB SSD | `compose.staging.yml`, `PAPER` mode |
| Production | 4–8 vCPU, 16 GB RAM, 100 GB NVMe SSD, Static IPv4 | `compose.prod.yml` + `compose.caddy.yml`, encrypted backups |

> **Free / Low-Cost Cloud Notes**:
> - **Oracle Cloud Always Free (Mumbai/Hyderabad)**: Ampere A1 ARM VM (2 OCPUs, 12 GB RAM, static IPv4) supports multi-arch `timescale/timescaledb:latest-pg16`, Redis, Python 3.11, and Node 24 containers.
> - **AWS Free Plan (`ap-south-1` Mumbai)** / **Google Cloud (`asia-south1` Mumbai)**: Ideal for instant x86_64 setup using free trial credits.
> - On 8 GB or smaller VMs, you can omit `--profile` or stop `prometheus`/`grafana` if you want extra memory headroom.

---

## 2. Cloud Firewall & DNS Setup

1. Attach a **Static IPv4** to your Ubuntu 24.04 LTS VM.
2. Open **only** ports `22/tcp` (SSH), `80/tcp` (HTTP), and `443/tcp` (HTTPS/WSS) in your cloud firewall / security group.
   - `docker-compose.yml` binds `3000`, `8000`, `9090`, and `3001` to `${BIND_HOST:-127.0.0.1}` so backend, frontend, Prometheus, and Grafana are **not** directly exposed on `0.0.0.0`.
3. Point your domain's DNS `A` record (`trade.yourdomain.com`) to the VM's Static IPv4.

---

## 3. Production Configuration (`.env`)

On your cloud server:

```bash
git clone https://github.com/sagarsahni6/AI-OPTIONS-INTELLIGENCE.git trading-tool
cd trading-tool
cp .env.example .env
```

Generate strong secrets (`>= 32` chars, strictly enforced when `ENVIRONMENT=production`):

```bash
python3 -c "import secrets; print('JWT_SECRET_KEY=' + secrets.token_urlsafe(48))"
python3 -c "import secrets; print('ENCRYPTION_MASTER_KEY=' + secrets.token_urlsafe(48))"
```

Update `.env` for production:

```env
ENVIRONMENT="production"
DEBUG="false"
TRADING_MODE="PAPER"
LIVE_EXECUTION_ENABLED="false"
BROKER_ADAPTER="mock"   # Switch to "angel_one" after configuring Angel One & static IP

JWT_SECRET_KEY="<generated-jwt-secret>"
ENCRYPTION_MASTER_KEY="<generated-encryption-key>"
CORS_ORIGINS="https://trade.yourdomain.com"

POSTGRES_PASSWORD="<strong-db-password>"
DATABASE_URL="postgresql+asyncpg://trading_app:<strong-db-password>@postgres:5432/ai_options_intel"
SYNC_DATABASE_URL="postgresql+psycopg://trading_app:<strong-db-password>@postgres:5432/ai_options_intel"

# Required by compose (no defaults - startup fails without them):
REDIS_PASSWORD="<strong-redis-password>"   # Redis runs with --requirepass; URLs are built from this
DOMAIN="trade.yourdomain.com"              # required by compose.caddy.yml (no plaintext-HTTP default)
NEXT_PUBLIC_API_URL="https://trade.yourdomain.com/api/v1"
NEXT_PUBLIC_WS_URL="wss://trade.yourdomain.com/ws/v1/stream"
BIND_HOST="127.0.0.1"

NVIDIA_API_KEY="<your-nvidia-nim-key>"
ANGEL_STATIC_IP="<your-vps-static-ipv4>"
GRAFANA_ADMIN_PASSWORD="<strong-grafana-password>"  # required by compose

# Safety gates default ON - do not turn off outside throwaway local experiments:
LADDER_ENFORCE_LIVE_GATE="true"
STRATEGY_ENFORCE_PROMOTION_GATE="true"
# Long random value; ML artifacts cannot be promoted without it (unsigned = shadow-only):
ML_ARTIFACT_HMAC_KEY="<generated-hmac-key>"
# Keep false so mock/PAPER chains never contaminate ML/backtest evidence:
RECORD_PAPER_CHAINS="false"
# Telegram inline exit buttons additionally need a public webhook URL + secret:
TELEGRAM_WEBHOOK_URL="https://trade.yourdomain.com/api/v1/notifications/telegram/webhook"
TELEGRAM_ALLOWED_USER_IDS=""
```

---

## 4. Build, Start & Migrate

Launch the full stack with production hardening and automatic Caddy HTTPS/WSS reverse proxy:

```bash
docker compose -f docker-compose.yml -f infrastructure/docker/compose.prod.yml -f infrastructure/docker/compose.caddy.yml up -d --build
```

Apply database migrations (installs `timescaledb` extension and creates hypertables; head is `20261219_0019` - participant-OI, recorder-hardening and Telegram-outbox migrations 0017-0019 included):

```bash
docker compose exec backend alembic upgrade head
```

Verify health:

```bash
docker compose ps
curl -fsS http://127.0.0.1:8000/api/v1/system/health
```

Open `https://trade.yourdomain.com/login` to bootstrap the initial `ADMIN` account (disabled automatically once the first user exists), then immediately enroll TOTP MFA.

---

## 5. Monitoring & Encrypted Backups

- **Prometheus**: Scrapes internal `backend:8000/metrics` (`http_request_duration_seconds`, `nim_inference_latency_seconds`, `nim_inference_errors_total`, `risk_checks_rejected_total`, `order_submissions_total`). Not exposed via Caddy (404), and the backend itself only serves direct private-network scrapes unless `METRICS_ACCESS_TOKEN` is set - in which case add a matching `authorization` block to `infrastructure/monitoring/prometheus.yml`. API docs (`/docs`, `/openapi.json`) are disabled in production; unauthenticated `/system/health` returns liveness only.
- **Grafana**: Bound to `127.0.0.1:3001`. Access securely over an SSH tunnel from your local machine:
  ```bash
  ssh -L 3001:127.0.0.1:3001 user@<server-ip>
  ```
  Then open `http://localhost:3001`.
- **Encrypted Backups (authenticated)**: `infrastructure/backups/backup.sh` writes a `pg_dump` custom-format archive encrypted with AES-256-CBC + HMAC-SHA256 (PBKDF2 600k iterations, key from `BACKUP_ENCRYPTION_PASSPHRASE`), prunes local copies older than `BACKUP_RETENTION_DAYS` (default 14), and optionally copies offsite via `BACKUP_OFFSITE_CMD` (receives the file path as `$1`, e.g. `rclone copy "$1" oci:ai-options-backups/`). Backups on the same host as the database do not survive host loss - configure the offsite copy before live money.
  - **Schedule**: install the systemd timer (daily 02:30 IST) with `sudo cp infrastructure/backups/ai-options-backup.{service,timer} /etc/systemd/system/ && sudo systemctl enable --now ai-options-backup.timer` (adjust the checkout path in the service), or use `infrastructure/backups/ai-options-backup.cron`.
  - **Restore**: `infrastructure/backups/restore.sh <backup-file>` verifies the HMAC and checksum, restores into a scratch database first, and only then applies the verified archive to the target (`pg_restore --clean --single-transaction --exit-on-error`). Legacy v1 backups remain readable with `ON_ERROR_STOP`.
  - **Restore drill (do this before live money, then quarterly)**: run `RESTORE_SKIP_TARGET=1 infrastructure/backups/restore.sh <latest-backup>` and confirm it prints the scratch table count; time the full restore once against a throwaway stack.
- **Service Isolation**: `market-worker`, `ai-worker`, `celery-worker`, `celery-beat`, and `reconciliation-worker` run as isolated read-only containers separate from `frontend`, so UI restarts never interrupt order reconciliation or risk monitoring.
