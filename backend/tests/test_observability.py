"""Observability: Prometheus metrics, OpenTelemetry traces across API, worker, events and
connectors, trace IDs in logs, LLM token/cost accounting and the organization summary API.

Spans are captured in memory for the whole suite (see `conftest.SPANS`).
"""

import json
import logging
import re

import httpx
import pytest
from opentelemetry.trace import SpanKind, StatusCode
from prometheus_client import REGISTRY
from redis.asyncio import Redis
from sqlalchemy import select

from app.core import observability as obs
from app.core.logging import JsonFormatter
from app.llm.embeddings import HashingEmbedder
from app.main import create_app
from app.mock_services import main as mock
from app.modules.documents.storage import LocalStorage
from app.modules.events.models import DomainEvent
from app.modules.events.processor import EventProcessor
from app.modules.rag.answer import LLMAnswerer
from app.worker.ingestion import Ingestor
from tests.conftest import (
    API,
    SPANS,
    TEST_REDIS_URL,
    add_user,
    bearer,
    drain,
    make_settings,
    register_org,
    upload,
)
from tests.test_answering import _chat, _reply

HANDBOOK = b"Employees may work from home on Fridays. Expenses are approved by managers."


def metric(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def spans(name: str | None = None) -> list:
    finished = SPANS.get_finished_spans()
    return [s for s in finished if name is None or s.name == name]


def trace_of(span) -> list:
    return [s for s in SPANS.get_finished_spans() if s.context.trace_id == span.context.trace_id]


# --- metrics ---------------------------------------------------------------------------


async def test_metrics_use_route_templates_not_raw_paths(client):
    admin = await register_org(client)
    before = metric(
        "nexus_http_requests_total",
        method="GET",
        route="/api/v1/documents/{document_id}",
        status="404",
    )
    for _ in range(3):
        missing = "00000000-0000-0000-0000-000000000001"
        await client.get(f"{API}/documents/{missing}", headers=bearer(admin.token))

    body = (await client.get("/metrics")).text
    assert "nexus_http_request_duration_seconds_bucket" in body
    assert "00000000-0000-0000-0000-000000000001" not in body  # no IDs in labels
    after = metric(
        "nexus_http_requests_total",
        method="GET",
        route="/api/v1/documents/{document_id}",
        status="404",
    )
    assert after - before == 3


async def test_metrics_token_is_required_when_configured(client_factory, tmp_path):
    app = create_app(make_settings(storage_dir=str(tmp_path), metrics_token="scrape-secret"))
    async for client in client_factory(app):
        assert (await client.get("/metrics")).status_code == 401
        wrong = await client.get("/metrics", headers=bearer("nope"))
        assert wrong.status_code == 401
        ok = await client.get("/metrics", headers=bearer("scrape-secret"))
        assert ok.status_code == 200
        assert ok.headers["content-type"].startswith("text/plain")


async def test_metrics_can_be_disabled(client_factory, tmp_path):
    app = create_app(make_settings(storage_dir=str(tmp_path), metrics_enabled=False))
    async for client in client_factory(app):
        assert (await client.get("/metrics")).status_code == 404


# --- traces ----------------------------------------------------------------------------


async def test_a_question_is_one_trace_from_request_to_database(client, ingestor):
    admin = await register_org(client)
    await upload(client, admin, data=HANDBOOK)
    await drain(ingestor)
    answered_before = metric("nexus_rag_questions_total", outcome="answered")
    SPANS.clear()

    response = await client.post(
        f"{API}/chat/ask",
        headers={**bearer(admin.token), "X-Request-ID": "req-trace-1"},
        json={"question": "Who approves expenses?"},
    )
    assert response.status_code == 200, response.text
    assert metric("nexus_rag_questions_total", outcome="answered") == answered_before + 1

    [server] = [s for s in spans() if s.kind == SpanKind.SERVER]
    assert server.name == "POST /api/v1/chat/ask"
    assert server.attributes["http.route"] == "/api/v1/chat/ask"
    assert server.attributes["http.response.status_code"] == 200
    assert server.attributes["nexus.request_id"] == "req-trace-1"
    # The response tells support which trace to look up.
    assert response.headers["x-trace-id"] == format(server.context.trace_id, "032x")

    in_trace = trace_of(server)
    names = {s.name for s in in_trace}
    assert {"rag.retrieve", "rag.answer"} <= names
    retrieve = next(s for s in in_trace if s.name == "rag.retrieve")
    assert retrieve.parent.span_id == server.context.span_id
    assert retrieve.attributes["nexus.passages"] >= 1
    # Database queries are child spans, recorded without their bound values.
    db_spans = [s for s in in_trace if s.attributes.get("db.system") == "postgresql"]
    assert db_spans
    assert all("Who approves" not in json.dumps(dict(s.attributes)) for s in db_spans)


async def test_an_incoming_traceparent_is_continued(client):
    parent_trace = "4bf92f3577b34da6a3ce929d0e0e4736"
    response = await client.get(
        f"{API}/health/live",
        headers={"traceparent": f"00-{parent_trace}-00f067aa0ba902b7-01"},
    )
    assert response.headers["x-trace-id"] == parent_trace
    [server] = [s for s in spans() if s.kind == SpanKind.SERVER]
    assert format(server.parent.span_id, "016x") == "00f067aa0ba902b7"


async def test_server_errors_mark_the_span_as_failed(client_factory, tmp_path):
    app = create_app(make_settings(storage_dir=str(tmp_path)))

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("kaboom")

    async for client in client_factory(app):
        response = await client.get("/boom")
        assert response.status_code == 500
    [server] = [s for s in spans() if s.kind == SpanKind.SERVER]
    assert server.status.status_code == StatusCode.ERROR
    assert server.attributes["http.response.status_code"] == 500


async def test_log_lines_carry_the_trace_id(client, caplog):
    caplog.set_level(logging.INFO, logger="nexusai.access")
    response = await client.get(f"{API}/health/live")
    record = next(r for r in caplog.records if r.getMessage() == "request completed")
    line = json.loads(JsonFormatter().format(record))
    # The access log is written inside the request span, so it carries its trace ID.
    assert line["trace_id"] == response.headers["x-trace-id"]
    assert re.fullmatch(r"[0-9a-f]{16}", line["span_id"])


async def test_the_worker_joins_the_upload_trace(client, ingestor):
    admin = await register_org(client)
    response = await upload(client, admin, data=HANDBOOK)
    assert response.status_code == 201
    upload_trace = response.headers["x-trace-id"]
    done_before = metric("nexus_ingestion_jobs_total", outcome="done")

    await drain(ingestor)

    [job] = spans("ingestion.job")
    assert format(job.context.trace_id, "032x") == upload_trace
    assert job.attributes["nexus.outcome"] == "done"
    assert metric("nexus_ingestion_jobs_total", outcome="done") == done_before + 1


# --- LLM accounting ----------------------------------------------------------------------


async def test_llm_tokens_and_estimated_cost(client_factory, settings, ingestor):
    # "gpt-test" matches the dated "gpt-test-2026" the provider returns, by prefix.
    priced = settings.model_copy(update={"llm_prices_usd_per_million": {"gpt-test": (1.0, 4.0)}})
    app = create_app(priced)
    async for client in client_factory(app):
        app.state.answerer = LLMAnswerer(_chat(lambda r: _reply("Managers approve them [1].")))
        admin = await register_org(client)
        await upload(client, admin, data=HANDBOOK)
        await drain(ingestor)
        tokens_before = metric("nexus_llm_tokens_total", model="gpt-test-2026", direction="input")
        cost_before = metric("nexus_llm_cost_usd_total", model="gpt-test-2026")

        response = await client.post(
            f"{API}/chat/ask",
            headers=bearer(admin.token),
            json={"question": "Who approves expenses?"},
        )
        assert response.status_code == 200, response.text

        # 321 input and 12 output tokens at $1 / $4 per million.
        assert metric(
            "nexus_llm_tokens_total", model="gpt-test-2026", direction="input"
        ) == pytest.approx(tokens_before + 321)
        assert metric("nexus_llm_cost_usd_total", model="gpt-test-2026") == pytest.approx(
            cost_before + (321 * 1.0 + 12 * 4.0) / 1e6
        )
        [llm] = spans("llm.chat")
        assert llm.attributes["gen_ai.usage.input_tokens"] == 321
        assert llm.attributes["nexus.purpose"] == "answer"

        summary = (
            await client.get(f"{API}/observability/summary", headers=bearer(admin.token))
        ).json()
        chat = summary["chat"]
        assert chat["questions"] == 1 and chat["answered"] == 1
        assert (chat["input_tokens"], chat["output_tokens"]) == (321, 12)
        assert chat["estimated_cost_usd"] == pytest.approx(0.000369)
        assert chat["by_model"][0]["model"] == "gpt-test-2026"


def test_cost_of_unpriced_models_is_zero():
    obs.set_prices({"gpt-4o-mini": (0.15, 0.6)})
    assert obs.llm_cost_usd("llama-3-local", 1000, 1000) == 0
    assert obs.llm_cost_usd("gpt-4o-mini-2024-07-18", 1_000_000, 0) == pytest.approx(0.15)


async def test_llm_failures_are_counted(client_factory, settings, ingestor):
    app = create_app(settings)
    async for client in client_factory(app):
        app.state.answerer = LLMAnswerer(_chat(lambda r: httpx.Response(503, json={})))
        admin = await register_org(client)
        await upload(client, admin, data=HANDBOOK)
        await drain(ingestor)
        before = metric(
            "nexus_llm_requests_total",
            model="gpt-test",
            purpose="answer",
            outcome="retryable_error",
        )
        response = await client.post(
            f"{API}/chat/ask", headers=bearer(admin.token), json={"question": "Expenses?"}
        )
        assert response.status_code == 503
        after = metric(
            "nexus_llm_requests_total",
            model="gpt-test",
            purpose="answer",
            outcome="retryable_error",
        )
        assert after == before + 1
        [llm] = spans("llm.chat")
        assert llm.status.status_code == StatusCode.ERROR


# --- agents, connectors and events in one trace -------------------------------------------


@pytest.fixture
async def connected(client_factory, tmp_path):
    settings = make_settings(
        storage_dir=str(tmp_path),
        integration_retry_base_seconds=0,
        integration_max_retry_after_seconds=0,
        public_api_url="http://test",
    )
    app = create_app(settings)
    mock.reset()
    async for client in client_factory(app):
        app.state.integrations.transport = httpx.ASGITransport(app=mock.app)
        mock.webhook_transport = httpx.ASGITransport(app=app)
        yield client, app
    mock.webhook_transport = None
    mock.reset()


async def test_an_approved_action_is_traced_through_the_connector(connected):
    client, app = connected
    admin = await register_org(client)
    manager = await add_user(client, admin, "manager@acme.com", "manager")
    response = await client.post(
        f"{API}/integrations",
        headers=bearer(admin.token),
        json={
            "kind": "servicenow",
            "name": "ServiceNow",
            "base_url": "http://mock-services:9000",
            "secrets": {"username": mock.SN_USER, "password": mock.SN_PASSWORD},
        },
    )
    assert response.status_code == 201, response.text
    run = (
        await client.post(
            f"{API}/agents/runs",
            headers=bearer(admin.token),
            json={"request": "Open a high priority ticket: the VPN is down for everyone."},
        )
    ).json()
    completed_before = metric("nexus_agent_runs_total", status="completed")
    calls_before = metric(
        "nexus_connector_calls_total",
        kind="servicenow",
        operation="create_incident",
        outcome="success",
    )
    mock.state.traceparents.clear()
    SPANS.clear()

    approve = await client.post(
        f"{API}/approvals/{run['approval']['id']}/approve", headers=bearer(manager.token), json={}
    )
    assert approve.status_code == 200, approve.text
    assert approve.json()["status"] == "completed"
    assert metric("nexus_agent_runs_total", status="completed") == completed_before + 1
    assert (
        metric(
            "nexus_connector_calls_total",
            kind="servicenow",
            operation="create_incident",
            outcome="success",
        )
        == calls_before + 1
    )

    [server] = [s for s in spans() if s.kind == SpanKind.SERVER and "approve" in s.name]
    names = {s.name for s in trace_of(server)}
    assert {
        "agent.execute",
        "agent.tool.create_ticket",
        "connector.servicenow.create_incident",
    } <= (names)
    # ServiceNow received our trace context, so its own logs/traces can be joined to ours.
    trace_id = format(server.context.trace_id, "032x")
    assert any(tp.split("-")[1] == trace_id for tp in mock.state.traceparents)

    # The events written by this request carry its trace for their consumers.
    async with app.state.db.session_factory() as session:
        saved = (await session.scalars(select(DomainEvent.traceparent))).all()
    assert any(tp and tp.split("-")[1] == trace_id for tp in saved)


async def test_event_consumers_and_webhooks_join_the_original_trace(client_factory, tmp_path):
    settings = make_settings(
        storage_dir=str(tmp_path),
        event_stream_key=f"test:obs:{tmp_path.name}",
        event_claim_idle_seconds=0,
    )
    app = create_app(settings)
    mock.reset()
    redis = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    async for client in client_factory(app):
        admin = await register_org(client)
        sub = await client.post(
            f"{API}/events/subscriptions",
            headers=bearer(admin.token),
            json={
                "name": "Sink",
                "url": "http://mock-services/_mock/sink/acme",
                "event_types": ["*"],
            },
        )
        assert sub.status_code == 201, sub.text
        response = await upload(client, admin, data=HANDBOOK)
        processor = EventProcessor(
            app.state.db.session_factory,
            redis,
            settings,
            transport=httpx.ASGITransport(app=mock.app),
        )
        worker = Ingestor(
            app.state.db.session_factory,
            LocalStorage(settings.storage_dir),
            HashingEmbedder(),
            settings,
            "test",
        )
        await drain(worker)
        delivered_before = metric(
            "nexus_event_deliveries_total", group="webhook", outcome="success"
        )
        await processor.ensure_groups()
        for _ in range(10):
            if not await processor.run_once():
                break

    upload_trace = response.headers["x-trace-id"]
    # upload request -> worker job -> document.processed event -> webhook delivery: one trace
    [job] = spans("ingestion.job")
    webhook = next(s for s in spans() if s.name == "event.webhook document.processed")
    assert format(job.context.trace_id, "032x") == upload_trace
    assert format(webhook.context.trace_id, "032x") == upload_trace
    assert any(tp.split("-")[1] == upload_trace for tp in mock.state.traceparents)
    assert metric("nexus_event_deliveries_total", group="webhook", outcome="success") == (
        delivered_before + 1
    )
    assert metric("nexus_event_outbox_backlog") == 0
    await redis.delete(settings.event_stream_key)
    await redis.aclose()
    mock.reset()


# --- organization summary ----------------------------------------------------------------


async def test_summary_reports_answers_documents_and_is_tenant_scoped(client, ingestor):
    admin = await register_org(client)
    await upload(client, admin, data=HANDBOOK)
    await upload(client, admin, "empty.txt", b"")  # rejected, never queued
    await drain(ingestor)
    for question in ("Who approves expenses?", "What is the dress code on Mars?"):
        await client.post(
            f"{API}/chat/ask", headers=bearer(admin.token), json={"question": question}
        )

    body = (
        await client.get(f"{API}/observability/summary?days=7", headers=bearer(admin.token))
    ).json()
    chat = body["chat"]
    assert (chat["questions"], chat["answered"], chat["no_evidence"]) == (2, 1, 1)
    assert chat["no_evidence_rate"] == 0.5
    assert chat["latency_p95_ms"] >= chat["latency_p50_ms"] >= 0
    assert chat["estimated_cost_usd"] == 0  # offline answerer: no tokens, no cost
    assert len(chat["daily"]) == 7 and chat["daily"][-1]["questions"] == 2
    assert body["pipeline"]["documents_by_status"] == {"ready": 1}
    assert body["tracing_enabled"] is True

    other = await register_org(client, "Globex", "admin@globex.com")
    theirs = (await client.get(f"{API}/observability/summary", headers=bearer(other.token))).json()
    assert theirs["chat"]["questions"] == 0
    assert theirs["pipeline"]["documents_by_status"] == {}


async def test_summary_is_for_managers_and_admins(client):
    admin = await register_org(client)
    employee = await add_user(client, admin, "employee@acme.com", "employee")
    manager = await add_user(client, admin, "manager@acme.com", "manager")
    url = f"{API}/observability/summary"
    assert (await client.get(url, headers=bearer(employee.token))).status_code == 403
    assert (await client.get(url, headers=bearer(manager.token))).status_code == 200
    assert (await client.get(url)).status_code == 401
    assert (await client.get(f"{url}?days=0", headers=bearer(admin.token))).status_code == 422
