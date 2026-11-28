# Deployment & Operations Guide — AI Options Intelligence

## 1. Architecture & Resource Sizing

Hosted NVIDIA NIM (`https://integrate.api.nvidia.com/v1`) handles LLM inference remotely; **no self-hosted GPU is required**.

| Environment | Recommended VPS Specs | Notes |
| --- | --- | --- |
| Local Dev | 4 vCPU, 8 GB RAM, 30 GB SSD | `compose.dev.yml` with hot reload |
| Staging | 4 vCPU, 8 GB RAM, 50 GB SSD | `compose.staging.yml`, `PAPER` mode |
| Production | 4–8 vCPU, 16 GB RAM, 100 GB NVMe SSD, Static IPv4 | `compose.prod.yml`, encrypted backups |

## 2. Deployment Commands

```bash
cp .env.example .env
# Populate strong secrets & database passwords in .env
docker compose -f docker-compose.yml -f infrastructure/docker/compose.prod.yml up -d --build
docker compose exec backend alembic upgrade head
```

## 3. Monitoring & Backups

- **Prometheus**: Scrapes FastAPI `/metrics` (`http_request_duration_seconds`, `nim_inference_latency_seconds`, `nim_inference_errors_total`, `risk_checks_rejected_total`, `order_submissions_total`).
- **Grafana**: Auto-provisions Prometheus datasource and AI Options Intelligence dashboard on `:3001`.
- **Encrypted Backups**: Run `infrastructure/backups/backup.sh` via cron; restore with `infrastructure/backups/restore.sh`.
- **Service Isolation**: `market-worker`, `ai-worker`, `celery-worker`, and `reconciliation-worker` run as separate containers from `frontend`, so UI restarts never interrupt order reconciliation or risk monitoring.
