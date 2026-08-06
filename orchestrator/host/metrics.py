"""Prometheus metrics for the Maestro host (U-24 observability).

Two flavours of metric live here:

  * an in-process COUNTER for HTTP requests, incremented by a middleware in
    app.py on every response (bounded labels: method + status);

  * scrape-time GAUGES that the `GET /metrics` handler populates from the DB on
    each scrape (failure-queue depth by status, events-appended by kind, LLM
    cost/tokens by module+model). Deriving these from the DB at scrape time
    keeps the numbers correct across host restarts and avoids coupling the
    (storage-blind) agent to Prometheus. The handler is resilient: a DB fault
    leaves the last-known gauge values in place and still returns 200.

A dedicated CollectorRegistry (not the process-global default) is used so the
metric objects are created exactly once at import and repeated `create_app`
calls in the test suite never trip prometheus_client's duplicate-series guard.
"""

from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    generate_latest,
)

# Re-export so callers import the content type from one place.
__all__ = [
    "CONTENT_TYPE_LATEST",
    "REGISTRY",
    "HTTP_REQUESTS",
    "QUEUE_DEPTH",
    "EVENTS_TOTAL",
    "LLM_COST",
    "LLM_TOKENS",
    "QUEUE_STATUSES",
    "render",
]

REGISTRY = CollectorRegistry()

# Statuses a failure-queue row can hold — the gauge reports every one, filling
# zero for those with no current rows so a panel shows a stable series set.
QUEUE_STATUSES: tuple[str, ...] = ("pending", "processing", "failed", "handled", "dead")

HTTP_REQUESTS = Counter(
    "maestro_http_requests_total",
    "HTTP requests handled by the host, labelled by method and status code.",
    ["method", "status"],
    registry=REGISTRY,
)

QUEUE_DEPTH = Gauge(
    "maestro_failure_queue_depth",
    "Failure-queue rows by status (drainer health); set at scrape time.",
    ["status"],
    registry=REGISTRY,
)

EVENTS_TOTAL = Gauge(
    "maestro_events_total",
    "Timeline events appended, by kind; set at scrape time.",
    ["kind"],
    registry=REGISTRY,
)

LLM_COST = Gauge(
    "maestro_llm_cost_usd",
    "Cumulative LLM spend in USD, by module and model; set at scrape time.",
    ["module", "model"],
    registry=REGISTRY,
)

LLM_TOKENS = Gauge(
    "maestro_llm_tokens",
    "Cumulative LLM tokens, by module, model and direction; set at scrape time.",
    ["module", "model", "direction"],
    registry=REGISTRY,
)


def render() -> bytes:
    """Serialise the registry to the Prometheus text exposition format."""
    return generate_latest(REGISTRY)
