from __future__ import annotations

import os

from celery import Celery
from celery.schedules import crontab

BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/1")
RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/2")

celery_app = Celery(
    "ai_options_intelligence",
    broker=BROKER_URL,
    backend=RESULT_BACKEND,
    include=[
        "workers.ai_worker",
        "workers.analytics_worker",
        "workers.delivery_worker",
        "workers.angel_session_worker",
        "workers.live_monitor_worker",
        "workers.market_data_worker",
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
        "monitor-delivery-positions-10s": {
            "task": "workers.delivery.monitor_positions",
            "schedule": 10.0,
        },
        "refresh-analytics-snapshots-60s": {
            "task": "workers.analytics.refresh_snapshots",
            "schedule": 60.0,
        },
        "scan-watchlist-5m": {
            "task": "workers.scanner.scan_watchlist",
            "schedule": 300.0,
        },
        "record-1m-option-chain": {
            "task": "workers.market.record_1m_option_chain",
            "schedule": 60.0,
        },
        "nightly-historical-candle-backfill-1830-ist": {
            "task": "workers.market.nightly_backfill",
            "schedule": crontab(minute=30, hour=18, day_of_week="mon-fri"),
        },
        "nightly-contract-gap-backfill-1900-ist": {
            "task": "workers.market.contract_gap_backfill",
            "schedule": crontab(minute=0, hour=19, day_of_week="mon-fri"),
        },
        "weekly-recorder-archive-sun-0200-ist": {
            "task": "workers.market.recorder_archive",
            "schedule": crontab(minute=0, hour=2, day_of_week="sun"),
        },
        "sync-scrip-master-0845-ist": {
            "task": "workers.market.sync_scrip_master",
            "schedule": crontab(minute=45, hour=8, day_of_week="mon-fri"),
        },
        "angel-pre-open-login-0850-ist": {
            "task": "workers.angel.pre_open_login",
            "schedule": crontab(minute=50, hour=8, day_of_week="mon-fri"),
        },
        "angel-post-market-logout-1550-ist": {
            "task": "workers.angel.post_market_logout",
            "schedule": crontab(minute=50, hour=15, day_of_week="mon-fri"),
        },
    },
)


@celery_app.task(name="workers.health_ping")
def health_ping() -> dict[str, str]:
    return {"status": "ok"}
