from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

http_requests_total = Counter(
    "http_requests_total",
    "Total HTTP requests processed",
    ["method", "path", "status_code"],
)

http_request_duration_seconds = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "path"],
)

market_data_lag_ms = Gauge(
    "market_data_lag_ms",
    "Latest observed market tick lag in milliseconds",
    ["underlying"],
)

nim_inference_latency_seconds = Histogram(
    "nim_inference_latency_seconds",
    "Hosted NVIDIA NIM inference latency in seconds",
    ["profile"],
)

nim_inference_errors_total = Counter(
    "nim_inference_errors_total",
    "NVIDIA NIM inference error count",
    ["profile", "error_type"],
)

risk_checks_rejected_total = Counter(
    "risk_checks_rejected_total",
    "Deterministic risk engine rejection count",
    ["rule_code"],
)

order_submissions_total = Counter(
    "order_submissions_total",
    "Total order submissions by mode and status",
    ["mode", "status"],
)
