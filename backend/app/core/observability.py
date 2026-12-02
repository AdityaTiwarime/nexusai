"""Metrics (Prometheus) and traces (OpenTelemetry).

Metrics are always collected in-process and served at /metrics (API) or on the worker's
metrics port. Label values are bounded on purpose: route templates instead of raw paths,
model names, outcomes. Never IDs, emails or tenant names, which would explode the number
of series and leak data to whoever can read the metrics.

Tracing is off unless NEXUS_OTEL_EXPORTER_OTLP_ENDPOINT is set. When on, every HTTP
request becomes a server span; database queries, outbound HTTP (LLM provider, connectors,
webhooks) and the important steps (retrieval, answering, agent steps, ingestion, event
handling) become child spans. Outbound calls carry a W3C `traceparent` header, and log
lines carry `trace_id`, so a request can be followed across API, worker and connectors.
"""

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import Span, Status, StatusCode
from prometheus_client import Counter, Gauge, Histogram

from app import __version__

logger = logging.getLogger("nexusai.observability")

tracer = trace.get_tracer("nexusai")

# --- metrics ------------------------------------------------------------------------------

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)

HTTP_REQUESTS = Counter(
    "nexus_http_requests_total", "HTTP requests handled", ["method", "route", "status"]
)
HTTP_LATENCY = Histogram(
    "nexus_http_request_duration_seconds",
    "HTTP request latency",
    ["method", "route"],
    buckets=LATENCY_BUCKETS,
)
RAG_QUESTIONS = Counter("nexus_rag_questions_total", "Questions answered by AI Chat", ["outcome"])
RAG_STAGE_LATENCY = Histogram(
    "nexus_rag_stage_duration_seconds",
    "Time spent in each RAG stage",
    ["stage"],
    buckets=LATENCY_BUCKETS,
)
LLM_REQUESTS = Counter(
    "nexus_llm_requests_total", "Calls to the LLM provider", ["model", "purpose", "outcome"]
)
LLM_LATENCY = Histogram(
    "nexus_llm_request_duration_seconds",
    "LLM provider latency",
    ["model", "purpose"],
    buckets=LATENCY_BUCKETS,
)
LLM_TOKENS = Counter("nexus_llm_tokens_total", "LLM tokens used", ["model", "direction"])
LLM_COST = Counter("nexus_llm_cost_usd_total", "Estimated LLM cost in USD", ["model"])
AGENT_RUNS = Counter("nexus_agent_runs_total", "Agent runs by final status", ["status"])
AGENT_STEPS = Counter("nexus_agent_steps_total", "Agent tool executions", ["tool", "outcome"])
APPROVALS = Counter("nexus_approvals_total", "Approval decisions", ["decision"])
CONNECTOR_CALLS = Counter(
    "nexus_connector_calls_total",
    "Calls to external systems",
    ["kind", "operation", "outcome"],
)
CONNECTOR_LATENCY = Histogram(
    "nexus_connector_call_duration_seconds",
    "External system latency (all attempts)",
    ["kind", "operation"],
    buckets=LATENCY_BUCKETS,
)
INGESTION_JOBS = Counter("nexus_ingestion_jobs_total", "Document processing jobs", ["outcome"])
INGESTION_LATENCY = Histogram(
    "nexus_ingestion_duration_seconds",
    "Document processing time",
    buckets=(0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300),
)
EVENTS_PUBLISHED = Counter("nexus_events_published_total", "Events relayed to the stream")
EVENT_DELIVERIES = Counter(
    "nexus_event_deliveries_total", "Event handling by consumer group", ["group", "outcome"]
)
OUTBOX_BACKLOG = Gauge("nexus_event_outbox_backlog", "Events waiting to be published")
OUTBOX_OLDEST = Gauge(
    "nexus_event_outbox_oldest_seconds", "Age of the oldest unpublished event (0 if none)"
)
DEAD_LETTERS = Gauge("nexus_event_dead_letters", "Event deliveries in the dead-letter state")
WORKER_HEARTBEAT = Gauge("nexus_worker_last_loop_timestamp", "Unix time of the last worker loop")

_prices: dict[str, tuple[float, float]] = {}


def set_prices(prices: dict[str, tuple[float, float]]) -> None:
    _prices.clear()
    _prices.update(prices)


def llm_cost_usd(model: str, input_tokens: int | None, output_tokens: int | None) -> float:
    """Estimated cost; 0 for models without a configured price (e.g. self-hosted)."""
    price = _prices.get(model)
    if price is None:
        # Providers return dated names ("gpt-4o-mini-2024-07-18"): match the longest prefix.
        matches = [name for name in _prices if model.startswith(name)]
        if not matches:
            return 0.0
        price = _prices[max(matches, key=len)]
    return ((input_tokens or 0) * price[0] + (output_tokens or 0) * price[1]) / 1_000_000


def record_llm(
    *,
    model: str,
    purpose: str,
    outcome: str,
    seconds: float,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> float:
    LLM_REQUESTS.labels(model, purpose, outcome).inc()
    LLM_LATENCY.labels(model, purpose).observe(seconds)
    if input_tokens:
        LLM_TOKENS.labels(model, "input").inc(input_tokens)
    if output_tokens:
        LLM_TOKENS.labels(model, "output").inc(output_tokens)
    cost = llm_cost_usd(model, input_tokens, output_tokens)
    if cost:
        LLM_COST.labels(model).inc(cost)
    return cost


@contextmanager
def timed(histogram: Histogram, *labels: str) -> Iterator[None]:
    start = time.perf_counter()
    try:
        yield
    finally:
        (histogram.labels(*labels) if labels else histogram).observe(time.perf_counter() - start)


# --- tracing ------------------------------------------------------------------------------

_provider: TracerProvider | None = None


def configure_tracing(
    *,
    service_name: str,
    endpoint: str = "",
    sample_ratio: float = 1.0,
    processor: SpanProcessor | None = None,
) -> bool:
    """Install the tracer provider once per process. Returns True if tracing is on.

    `processor` lets tests capture spans in memory instead of exporting them.
    """
    global _provider
    if _provider is not None:
        return True
    if not endpoint and processor is None:
        return False
    provider = TracerProvider(
        resource=Resource.create({"service.name": service_name, "service.version": __version__}),
        sampler=ParentBased(TraceIdRatioBased(sample_ratio)),
    )
    if processor is not None:
        provider.add_span_processor(processor)
    if endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint.rstrip('/')}/v1/traces"))
        )
    trace.set_tracer_provider(provider)
    _instrument_libraries()
    _provider = provider
    logger.info("tracing enabled", extra={"service": service_name, "endpoint": endpoint or None})
    return True


def tracing_enabled() -> bool:
    return _provider is not None


def instrument_engine(engine: Any) -> None:
    """Database spans for one SQLAlchemy engine (no-op while tracing is off)."""
    if _provider is None:
        return
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    # Statements are recorded with their placeholders, never with bound values.
    SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine, enable_commenter=False)


def _instrument_libraries() -> None:
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    # Spans for every outbound HTTP call, plus the `traceparent` header that lets the
    # receiving system join the trace.
    HTTPXClientInstrumentor().instrument()


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None


def mark_error(span: Span, message: str) -> None:
    span.set_status(Status(StatusCode.ERROR, message))


def current_traceparent() -> str | None:
    """The W3C traceparent of the current span, to store with work handed to another process."""
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier.get("traceparent")


def context_from(traceparent: str | None) -> otel_context.Context | None:
    """Rebuild the context saved by `current_traceparent` (None = start a new trace)."""
    return propagate.extract({"traceparent": traceparent}) if traceparent else None
