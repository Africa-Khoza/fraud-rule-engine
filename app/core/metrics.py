"""Prometheus metrics.

When `PROMETHEUS_MULTIPROC_DIR` is set (as it is in the container, which runs several worker
processes), metrics are aggregated across workers at scrape time.
"""

import os

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from prometheus_client import multiprocess as prometheus_multiprocess

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 10)
FAST_BUCKETS = (0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 5)

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests handled.", ["method", "route", "status"]
)
HTTP_REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency.",
    ["method", "route"],
    buckets=LATENCY_BUCKETS,
)
HTTP_REQUESTS_IN_PROGRESS = Gauge(
    "http_requests_in_progress",
    "HTTP requests currently being handled.",
    multiprocess_mode="livesum",
)

TRANSACTIONS_PROCESSED = Counter(
    "fraud_transactions_processed_total",
    "Transaction events processed, by outcome and resulting risk level.",
    ["outcome", "risk_level"],
)
TRANSACTION_PROCESSING_DURATION = Histogram(
    "fraud_transaction_processing_seconds",
    "Time to evaluate and persist one transaction event.",
    buckets=LATENCY_BUCKETS,
)
ACCOUNT_LOCK_WAIT = Histogram(
    "fraud_account_lock_wait_seconds",
    "Time spent waiting for the per-account processing lock (indicates hot accounts).",
    buckets=FAST_BUCKETS,
)

RULE_TRIGGERED = Counter("fraud_rule_triggered_total", "Rule hits.", ["rule"])
RULE_ERRORS = Counter("fraud_rule_errors_total", "Rules that raised during evaluation.", ["rule"])
RULE_DURATION = Histogram(
    "fraud_rule_duration_seconds", "Per-rule evaluation latency.", ["rule"], buckets=FAST_BUCKETS
)

DB_ERRORS = Counter("db_errors_total", "Database errors surfaced to clients.", ["kind"])
DB_POOL_CHECKED_OUT = Gauge(
    "db_pool_connections_checked_out",
    "Database connections currently checked out of the pool.",
    multiprocess_mode="livesum",
)
DB_POOL_CAPACITY = Gauge(
    "db_pool_connections_capacity",
    "Maximum connections the pool may open (pool size + overflow).",
    multiprocess_mode="livesum",
)


def render_latest() -> tuple[bytes, str]:
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        prometheus_multiprocess.MultiProcessCollector(registry)  # type: ignore[no-untyped-call]
        return generate_latest(registry), CONTENT_TYPE_LATEST
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
