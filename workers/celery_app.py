from __future__ import annotations

import os

from celery import Celery

BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/1")
RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/2")

celery_app = Celery(
    "ai_options_intelligence",
    broker=BROKER_URL,
    backend=RESULT_BACKEND,
    include=[
        "workers.ai_worker",
        "workers.analytics_worker",
        "workers.live_monitor_worker",
        "workers.paper_execution_worker",
        "workers.scanner_worker",
    ],
)

celery_app.conf.update(
    timezone="Asia/Kolkata",
    enable_utc=True,
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    beat_schedule={
        "monitor-live-positions-5s": {
            "task": "workers.live.monitor_positions",
            "schedule": 5.0,
        },
        "monitor-paper-positions-5s": {
            "task": "workers.paper.monitor_positions",
            "schedule": 5.0,
        },
        "refresh-analytics-snapshots-60s": {
            "task": "workers.analytics.refresh_snapshots",
            "schedule": 60.0,
        },
        "scan-watchlist-5m": {
            "task": "workers.scanner.scan_watchlist",
            "schedule": 300.0,
        },
    },
)


@celery_app.task(name="workers.health_ping")
def health_ping() -> dict[str, str]:
    return {"status": "ok"}
