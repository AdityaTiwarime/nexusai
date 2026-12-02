"""Domain events: outbox, Redis stream relay, exactly-once consumers, retries, dead
letters and replay, signed outbound webhooks.

Uses the real test PostgreSQL and Redis (a separate stream key per test) and the
in-process mock services as the customer's webhook endpoint.
"""

import hashlib
import hmac
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
import pytest
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy import func, select

from app.main import create_app
from app.mock_services import main as mock
from app.modules.audit.models import AuditLog
from app.modules.events.models import DomainEvent, EventConsumption
from app.modules.events.processor import EventProcessor
from app.modules.events.schemas import UnknownEventType
from app.modules.events.service import emit
from tests.conftest import (
    API,
    TEST_REDIS_URL,
    Account,
    add_user,
    bearer,
    drain,
    make_settings,
    register_org,
    upload,
)

SINK = "http://mock-services/_mock/sink/acme"
TICKET_AND_EMAIL = (
    "Customer jane@globex.com can't log in to the portal. "
    "Open a high priority ticket and email her."
)


@dataclass
class Ctx:
    client: httpx.AsyncClient
    app: object
    processor: EventProcessor
    redis: Redis
    settings: object

    async def pump(self, rounds: int = 20) -> None:
        """Run relay + consumers + due retries until nothing is left to do."""
        await self.processor.ensure_groups()
        for _ in range(rounds):
            if not await self.processor.run_once():
                return

    async def count(self, model, *where) -> int:
        async with self.processor.sessions() as session:
            return await session.scalar(select(func.count()).select_from(model).where(*where))


@pytest.fixture
async def ctx(client_factory, tmp_path) -> AsyncIterator[Ctx]:
    settings = make_settings(
        storage_dir=str(tmp_path / "uploads"),  # same folder as the `ingestor` fixture
        event_stream_key=f"nexusai:test-events:{uuid.uuid4().hex}",
        event_retry_base_seconds=0,
        event_max_attempts=3,
        event_claim_idle_seconds=0,
    )
    app = create_app(settings)
    mock.reset()
    redis = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    async for client in client_factory(app):
        processor = EventProcessor(
            app.state.db.session_factory,
            redis,
            settings,
            transport=httpx.ASGITransport(app=mock.app),
            consumer_name="test-consumer",
        )
        yield Ctx(client, app, processor, redis, settings)
    await redis.delete(settings.event_stream_key)
    await redis.aclose()
    mock.reset()


@pytest.fixture
async def ingest(ctx: Ctx, ingestor):
    async def run() -> None:
        await drain(ingestor)

    return run


async def _events(ctx: Ctx, account: Account, **params) -> list[dict]:
    response = await ctx.client.get(f"{API}/events", headers=bearer(account.token), params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def _subscribe(ctx: Ctx, admin: Account, types=("document.processed",), url=SINK) -> dict:
    response = await ctx.client.post(
        f"{API}/events/subscriptions",
        headers=bearer(admin.token),
        json={"name": "Acme CRM", "url": url, "event_types": list(types)},
    )
    assert response.status_code == 201, response.text
    return response.json()


# --- recording (outbox) ------------------------------------------------------------------


async def test_payloads_must_match_their_schema(ctx: Ctx):
    admin = await register_org(ctx.client)
    org = uuid.UUID(admin.organization_id)
    async with ctx.processor.sessions() as session:
        with pytest.raises(UnknownEventType):
            emit(session, organization_id=org, type="document.deleted", payload={})
        with pytest.raises(ValidationError):  # wrong status value
            emit(
                session,
                organization_id=org,
                type="agent_run.finished",
                payload={"run_id": uuid.uuid4(), "status": "exploded"},
            )
        with pytest.raises(ValidationError):  # unknown field
            emit(
                session,
                organization_id=org,
                type="agent_run.finished",
                payload={"run_id": uuid.uuid4(), "status": "completed", "secret": "x"},
            )


async def test_an_event_commits_with_its_change_or_not_at_all(ctx: Ctx):
    admin = await register_org(ctx.client)
    org = uuid.UUID(admin.organization_id)
    payload = {"run_id": uuid.uuid4(), "status": "completed"}
    async with ctx.processor.sessions() as session:
        emit(session, organization_id=org, type="agent_run.finished", payload=payload)
        await session.rollback()  # the change failed: its event must not exist
    assert await ctx.count(DomainEvent) == 0
    async with ctx.processor.sessions() as session:
        emit(session, organization_id=org, type="agent_run.finished", payload=payload)
        await session.commit()
    assert await ctx.count(DomainEvent) == 1


async def test_processed_document_flows_to_the_log_and_the_stats(ctx: Ctx, ingest):
    admin = await register_org(ctx.client)
    assert (await upload(ctx.client, admin)).status_code == 201
    await ingest()

    [event] = await _events(ctx, admin)
    assert event["type"] == "document.processed"
    assert event["payload"]["status"] == "ready"
    assert event["payload"]["title"] == "handbook"
    assert event["published_at"] is None  # still in the outbox

    await ctx.pump()
    [event] = await _events(ctx, admin)
    assert event["published_at"] is not None
    stats = (await ctx.client.get(f"{API}/events/stats", headers=bearer(admin.token))).json()
    assert [(s["type"], s["count"]) for s in stats] == [("document.processed", 1)]

    status = (await ctx.client.get(f"{API}/events/status", headers=bearer(admin.token))).json()
    assert status["unpublished"] == 0 and status["dead"] == 0 and status["redis"] == "ok"
    assert status["stream_length"] == 1
    assert {g["name"]: g["pending"] for g in status["groups"]} == {"stats": 0, "webhooks": 0}


async def test_agent_workflow_emits_its_lifecycle(ctx: Ctx):
    admin = await register_org(ctx.client)
    manager = await add_user(ctx.client, admin, "manager@acme.com", "manager")
    employee = await add_user(ctx.client, admin, "employee@acme.com", "employee")
    run = (
        await ctx.client.post(
            f"{API}/agents/runs", headers=bearer(employee.token), json={"request": TICKET_AND_EMAIL}
        )
    ).json()
    [approval] = (
        await ctx.client.get(f"{API}/approvals?status=pending", headers=bearer(manager.token))
    ).json()
    response = await ctx.client.post(
        f"{API}/approvals/{approval['id']}/approve", headers=bearer(manager.token), json={}
    )
    assert response.status_code == 200, response.text

    events = list(reversed(await _events(ctx, admin)))
    assert [e["type"] for e in events] == [
        "approval.requested",
        "approval.decided",
        "ticket.created",
        "agent_run.finished",
    ]
    requested, decided, ticket, finished = (e["payload"] for e in events)
    assert requested["actions"] == ["create_ticket", "notify_customer"]
    assert decided["decision"] == "approved" and decided["decided_by"] == manager.user_id
    assert ticket["ticket_number"] == "TCK-1001" and ticket["priority"] == "high"
    assert finished == {"run_id": run["id"], "status": "completed", "summary": finished["summary"]}


# --- delivery guarantees -------------------------------------------------------------------


async def test_duplicate_deliveries_have_their_effect_once(ctx: Ctx, ingest):
    admin = await register_org(ctx.client)
    await upload(ctx.client, admin)
    await ingest()
    await ctx.pump()
    [event] = await _events(ctx, admin)
    # The relay crashed after XADD but before committing: the same event is published again.
    await ctx.redis.xadd(
        ctx.settings.event_stream_key,
        {"event_id": event["id"], "type": event["type"], "organization_id": admin.organization_id},
    )
    await ctx.pump()
    # And a consumer handles it directly once more.
    status = await ctx.processor.process(
        "stats", uuid.UUID(event["id"]), ctx.processor.handler_for("stats")
    )
    assert status == "duplicate"
    stats = (await ctx.client.get(f"{API}/events/stats", headers=bearer(admin.token))).json()
    assert stats[0]["count"] == 1


async def test_events_wait_in_the_outbox_while_redis_is_down(ctx: Ctx, ingest):
    admin = await register_org(ctx.client)
    await upload(ctx.client, admin)
    await ingest()
    down = Redis.from_url(
        "redis://127.0.0.1:1/0", decode_responses=True, socket_connect_timeout=0.5
    )
    broken = EventProcessor(ctx.processor.sessions, down, ctx.settings)
    assert await broken.relay_once() == 0
    await down.aclose()
    async with ctx.processor.sessions() as session:
        event = await session.scalar(select(DomainEvent))
        assert event.published_at is None
        assert event.publish_attempts == 1 and "ConnectionError" in event.last_publish_error
    status = (await ctx.client.get(f"{API}/events/status", headers=bearer(admin.token))).json()
    assert status["unpublished"] == 1 and status["oldest_unpublished_seconds"] >= 0

    await ctx.pump()  # Redis is back
    assert (await ctx.client.get(f"{API}/events/stats", headers=bearer(admin.token))).json()[0][
        "count"
    ] == 1


async def test_messages_of_a_crashed_consumer_are_reclaimed(ctx: Ctx, ingest):
    admin = await register_org(ctx.client)
    await upload(ctx.client, admin)
    await ingest()
    await ctx.processor.ensure_groups()
    await ctx.processor.relay_once()
    # Another worker read the message and died before acknowledging it.
    taken = await ctx.redis.xreadgroup(
        "stats", "crashed-worker", {ctx.settings.event_stream_key: ">"}, count=10
    )
    assert len(taken[0][1]) == 1
    await ctx.pump()
    stats = (await ctx.client.get(f"{API}/events/stats", headers=bearer(admin.token))).json()
    assert stats[0]["count"] == 1
    pending = await ctx.redis.xpending(ctx.settings.event_stream_key, "stats")
    assert pending["pending"] == 0


# --- webhooks, retries, dead letters -----------------------------------------------------------


async def test_subscribers_receive_signed_events(ctx: Ctx, ingest):
    admin = await register_org(ctx.client)
    sub = await _subscribe(ctx, admin)
    assert sub["secret"]  # shown once
    listed = (
        await ctx.client.get(f"{API}/events/subscriptions", headers=bearer(admin.token))
    ).json()
    assert listed[0]["secret"] is None

    await upload(ctx.client, admin)
    await ingest()
    await ctx.pump()

    [received] = mock.state.sink
    headers, body = received["headers"], received["body"].encode()
    expected = hmac.new(
        sub["secret"].encode(), f"{headers['x-nexusai-timestamp']}.".encode() + body, hashlib.sha256
    ).hexdigest()
    assert headers["x-nexusai-signature"] == f"sha256={expected}"
    data = json.loads(body)
    assert data["type"] == headers["x-nexusai-event-type"] == "document.processed"
    assert data["id"] == headers["x-nexusai-event-id"]
    assert data["data"]["status"] == "ready"
    [sub] = (
        await ctx.client.get(f"{API}/events/subscriptions", headers=bearer(admin.token))
    ).json()
    assert sub["last_delivery_status"] == "HTTP 200"


async def test_only_subscribed_types_are_delivered(ctx: Ctx, ingest):
    admin = await register_org(ctx.client)
    await _subscribe(ctx, admin, types=("ticket.created",))
    await upload(ctx.client, admin)
    await ingest()
    await ctx.pump()
    assert mock.state.sink == []


async def test_failing_endpoint_is_retried_dead_lettered_and_replayed(ctx: Ctx, ingest):
    admin = await register_org(ctx.client)
    manager = await add_user(ctx.client, admin, "manager@acme.com", "manager")
    await _subscribe(ctx, admin)
    mock.state.faults["sink"] = mock.Fault("error")
    await upload(ctx.client, admin)
    await ingest()
    await ctx.pump()

    [failure] = (
        await ctx.client.get(f"{API}/events/failures", headers=bearer(manager.token))
    ).json()
    assert failure["status"] == "dead"
    assert failure["attempts"] == 3  # event_max_attempts
    assert failure["last_error"] == "endpoint returned HTTP 500"
    assert failure["consumer_label"] == "Webhook: Acme CRM"
    assert mock.state.sink == []
    # Statistics are a separate consumer and were not affected.
    stats = (await ctx.client.get(f"{API}/events/stats", headers=bearer(admin.token))).json()
    assert stats[0]["count"] == 1

    replay = {"consumer": failure["consumer"], "event_id": failure["event_id"]}
    url = f"{API}/events/failures/replay"
    assert (
        await ctx.client.post(url, headers=bearer(manager.token), json=replay)
    ).status_code == 403
    mock.state.faults["sink"] = mock.Fault("ok")  # the customer fixed their endpoint
    response = await ctx.client.post(url, headers=bearer(admin.token), json=replay)
    assert response.status_code == 202, response.text
    again = await ctx.client.post(url, headers=bearer(admin.token), json=replay)
    assert again.status_code == 409  # no longer a dead letter
    await ctx.pump()

    assert len(mock.state.sink) == 1
    assert (
        await ctx.client.get(f"{API}/events/failures", headers=bearer(admin.token))
    ).json() == []
    assert await ctx.count(AuditLog, AuditLog.action == "event.replayed") == 1


async def test_a_transient_failure_recovers_without_a_dead_letter(ctx: Ctx, ingest):
    admin = await register_org(ctx.client)
    await _subscribe(ctx, admin)
    mock.state.faults["sink"] = mock.Fault("flaky", remaining=1)
    await upload(ctx.client, admin)
    await ingest()
    await ctx.pump()
    assert len(mock.state.sink) == 1
    async with ctx.processor.sessions() as session:
        rows = (await session.scalars(select(EventConsumption))).all()
    webhook = next(r for r in rows if r.consumer.startswith("webhook:"))
    assert (webhook.status, webhook.attempts) == ("done", 2)


async def test_retries_wait_for_their_backoff(ctx: Ctx, ingest):
    admin = await register_org(ctx.client)
    await _subscribe(ctx, admin)
    ctx.settings.event_retry_base_seconds = 3600  # far in the future
    mock.state.faults["sink"] = mock.Fault("error")
    await upload(ctx.client, admin)
    await ingest()
    await ctx.pump()
    [failure] = (await ctx.client.get(f"{API}/events/failures", headers=bearer(admin.token))).json()
    assert failure["status"] == "retrying" and failure["attempts"] == 1
    assert failure["next_attempt_at"] is not None


async def test_subscription_urls_must_be_allowlisted_and_types_known(ctx: Ctx):
    admin = await register_org(ctx.client)
    for body in (
        {"name": "x", "url": "http://169.254.169.254/latest", "event_types": ["*"]},
        {"name": "x", "url": SINK, "event_types": ["document.deleted"]},
    ):
        response = await ctx.client.post(
            f"{API}/events/subscriptions", headers=bearer(admin.token), json=body
        )
        assert response.status_code == 422, response.text


async def test_disabled_or_deleted_subscriptions_receive_nothing(ctx: Ctx, ingest):
    admin = await register_org(ctx.client)
    sub = await _subscribe(ctx, admin, types=("*",))
    url = f"{API}/events/subscriptions/{sub['id']}"
    patched = await ctx.client.patch(url, headers=bearer(admin.token), json={"status": "disabled"})
    assert patched.json()["status"] == "disabled"
    await upload(ctx.client, admin)
    await ingest()
    await ctx.pump()
    assert mock.state.sink == []
    assert (await ctx.client.delete(url, headers=bearer(admin.token))).status_code == 204


# --- access control ---------------------------------------------------------------------------


async def test_events_are_tenant_scoped_and_role_restricted(ctx: Ctx, ingest):
    admin = await register_org(ctx.client)
    employee = await add_user(ctx.client, admin, "employee@acme.com", "employee")
    sub = await _subscribe(ctx, admin)
    await upload(ctx.client, admin)
    await ingest()

    other = await register_org(ctx.client, "Globex", "admin@globex.com")
    assert await _events(ctx, other) == []
    assert (
        await ctx.client.get(f"{API}/events/subscriptions", headers=bearer(other.token))
    ).json() == []
    foreign = f"{API}/events/subscriptions/{sub['id']}"
    assert (await ctx.client.delete(foreign, headers=bearer(other.token))).status_code == 404
    [event] = await _events(ctx, admin)
    replay = await ctx.client.post(
        f"{API}/events/failures/replay",
        headers=bearer(other.token),
        json={"consumer": "stats", "event_id": event["id"]},
    )
    assert replay.status_code == 404

    for path in ("", "/status", "/stats", "/failures", "/subscriptions"):
        response = await ctx.client.get(f"{API}/events{path}", headers=bearer(employee.token))
        assert response.status_code == 403, path
    assert (await ctx.client.get(f"{API}/events")).status_code == 401
