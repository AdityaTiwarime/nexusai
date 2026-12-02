"""Moving events from the outbox to the consumers.

    outbox (PostgreSQL) --relay--> Redis stream --consumer groups--> handlers
                                                                      |
                              retry with backoff <-- failure ---------+
                              dead-letter after event_max_attempts

Delivery is at-least-once at every hop (the relay can publish twice if it crashes
after XADD; Redis redelivers unacknowledged messages). Effects are made exactly-once
by `event_consumptions`: a consumer records an event as handled in the same
transaction as the handler's database changes, so a second delivery is a no-op.
Outbound webhooks can't share a transaction with the receiver, so they are
at-least-once and carry the event ID for the receiver to de-duplicate.
"""

import hashlib
import hmac
import json
import logging
import os
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from opentelemetry import propagate
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import observability as obs
from app.core.config import Settings
from app.core.crypto import SecretBox
from app.modules.events.models import (
    DomainEvent,
    EventConsumption,
    EventDailyCount,
    WebhookSubscription,
)
from app.modules.integrations.connectors import check_base_url

logger = logging.getLogger("nexusai.events")

GROUPS = ("stats", "webhooks")
# A handler returns None when done, or an error message for an expected failure.
Handler = Callable[[AsyncSession, DomainEvent], Awaitable[str | None]]


def webhook_body(event: DomainEvent) -> bytes:
    return json.dumps(
        {
            "id": str(event.id),
            "type": event.type,
            "version": event.version,
            "occurred_at": event.occurred_at.isoformat(),
            "organization_id": str(event.organization_id),
            "data": event.payload,
        },
        separators=(",", ":"),
    ).encode()


def webhook_signature(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return "sha256=" + digest.hexdigest()


class EventProcessor:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        consumer_name: str | None = None,
    ) -> None:
        self.sessions = sessions
        self.redis = redis
        self.settings = settings
        self.box = SecretBox(settings.encryption_key.get_secret_value())
        self.transport = transport
        self.consumer_name = consumer_name or f"{socket.gethostname()}-{os.getpid()}"
        self.key = settings.event_stream_key

    # --- setup ---------------------------------------------------------------------------

    async def ensure_groups(self) -> None:
        for group in GROUPS:
            try:
                await self.redis.xgroup_create(self.key, group, id="0", mkstream=True)
            except ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise

    # --- relay: outbox -> stream -----------------------------------------------------------

    async def relay_once(self) -> int:
        """Publish unpublished events in order. Returns how many were published."""
        published = 0
        async with self.sessions() as session:
            rows = (
                await session.scalars(
                    select(DomainEvent)
                    .where(DomainEvent.published_at.is_(None))
                    .order_by(DomainEvent.occurred_at, DomainEvent.seq)
                    .limit(self.settings.event_batch_size)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            for event in rows:
                try:
                    await self.redis.xadd(
                        self.key,
                        {
                            "event_id": str(event.id),
                            "type": event.type,
                            "organization_id": str(event.organization_id),
                        },
                        maxlen=self.settings.event_stream_maxlen,
                        approximate=True,
                    )
                except RedisError as exc:
                    # Stays in the outbox; nothing is lost while Redis is down.
                    event.publish_attempts += 1
                    event.last_publish_error = f"{type(exc).__name__}: {exc}"[:500]
                    logger.warning("event relay: redis unavailable", extra={"error": str(exc)})
                    break
                event.published_at = datetime.now(UTC)
                event.publish_attempts += 1
                event.last_publish_error = None
                published += 1
            await session.commit()
        if published:
            obs.EVENTS_PUBLISHED.inc(published)
        return published

    async def update_gauges(self) -> None:
        """Pipeline health for Prometheus (all organizations: it describes the pipeline)."""
        async with self.sessions() as session:
            backlog, oldest = (
                await session.execute(
                    select(func.count(), func.min(DomainEvent.occurred_at)).where(
                        DomainEvent.published_at.is_(None)
                    )
                )
            ).one()
            dead = await session.scalar(
                select(func.count()).where(EventConsumption.status == "dead")
            )
        obs.OUTBOX_BACKLOG.set(backlog)
        obs.OUTBOX_OLDEST.set((datetime.now(UTC) - oldest).total_seconds() if oldest else 0)
        obs.DEAD_LETTERS.set(dead or 0)

    # --- consume: stream -> handlers -------------------------------------------------------

    async def consume_once(self) -> int:
        handled = 0
        count = self.settings.event_batch_size
        for group in GROUPS:
            # Messages a crashed consumer took but never acknowledged.
            claimed = await self.redis.xautoclaim(
                self.key,
                group,
                self.consumer_name,
                min_idle_time=self.settings.event_claim_idle_seconds * 1000,
                start_id="0-0",
                count=count,
            )
            messages = [m for m in claimed[1] if m and m[1]]
            fresh = await self.redis.xreadgroup(
                group, self.consumer_name, {self.key: ">"}, count=count
            )
            for _stream, entries in fresh or []:
                messages.extend(entries)
            for message_id, fields in messages:
                await self._dispatch(group, fields)
                # Acknowledge only after the outcome (done/retrying/dead) is committed.
                await self.redis.xack(self.key, group, message_id)
                handled += 1
        return handled

    async def _dispatch(self, group: str, fields: dict[str, Any]) -> None:
        try:
            event_id = uuid.UUID(fields["event_id"])
        except (KeyError, ValueError):
            logger.error("malformed stream message", extra={"fields": fields})
            return
        async with self.sessions() as session:
            event = await session.get(DomainEvent, event_id)
            if event is None:  # organization deleted meanwhile
                return
            if group == "stats":
                targets = [("stats", self._count)]
            else:
                subscriptions = (
                    await session.scalars(
                        select(WebhookSubscription).where(
                            WebhookSubscription.organization_id == event.organization_id,
                            WebhookSubscription.status == "active",
                        )
                    )
                ).all()
                targets = [
                    (f"webhook:{s.id}", self._deliverer(s.id))
                    for s in subscriptions
                    if "*" in s.event_types or event.type in s.event_types
                ]
        for consumer, handler in targets:
            await self.process(consumer, event_id, handler)

    # --- the exactly-once / retry / dead-letter core --------------------------------------

    async def process(
        self, consumer: str, event_id: uuid.UUID, handler: Handler, *, from_retry: bool = False
    ) -> str:
        """Run `handler` for one event at most once successfully. Returns the new status."""
        async with self.sessions() as session:
            event = await session.get(DomainEvent, event_id)
            if event is None:
                return "missing"
            await session.execute(
                insert(EventConsumption)
                .values(
                    consumer=consumer,
                    event_id=event_id,
                    organization_id=event.organization_id,
                    status="retrying",
                    attempts=0,
                )
                .on_conflict_do_nothing()
            )
            # Row lock: two consumers handling the same event run one after the other.
            row = await session.scalar(
                select(EventConsumption)
                .where(EventConsumption.consumer == consumer, EventConsumption.event_id == event_id)
                .with_for_update()
            )
            assert row is not None
            if row.status in ("done", "dead") or (
                row.status == "retrying" and row.attempts > 0 and not from_retry
            ):
                await session.commit()  # duplicate delivery, or a retry is already scheduled
                return "duplicate"

            error: str | None
            kind = consumer.split(":", 1)[0]  # "stats" or "webhook": bounded metric label
            # The span joins the trace of the change that produced the event.
            with obs.tracer.start_as_current_span(
                f"event.{kind} {event.type}",
                context=obs.context_from(event.traceparent),
                attributes={
                    "nexus.event_id": str(event_id),
                    "nexus.event_type": event.type,
                    "nexus.consumer": kind,
                    "nexus.attempt": row.attempts + 1,
                },
            ) as span:
                try:
                    async with session.begin_nested():  # handler changes roll back on exceptions
                        error = await handler(session, event)
                except Exception as exc:
                    logger.exception("event handler failed", extra={"consumer": consumer})
                    error = f"{type(exc).__name__}: {exc}"
                if error is not None:
                    obs.mark_error(span, error[:200])

            row.attempts += 1
            if error is None:
                row.status, row.next_attempt_at, row.last_error = "done", None, None
            elif row.attempts >= self.settings.event_max_attempts:
                row.status, row.next_attempt_at, row.last_error = "dead", None, error[:500]
                logger.warning(
                    "event dead-lettered",
                    extra={"consumer": consumer, "event_id": str(event_id), "error": error},
                )
            else:
                delay = self.settings.event_retry_base_seconds * (2 ** (row.attempts - 1))
                row.status, row.last_error = "retrying", error[:500]
                row.next_attempt_at = datetime.now(UTC) + timedelta(seconds=delay)
            status = row.status
            await session.commit()
            obs.EVENT_DELIVERIES.labels(kind, "success" if status == "done" else status).inc()
            return status

    async def retry_once(self) -> int:
        """Run consumptions whose retry time has come."""
        async with self.sessions() as session:
            due = (
                await session.execute(
                    select(EventConsumption.consumer, EventConsumption.event_id)
                    .where(
                        EventConsumption.status == "retrying",
                        EventConsumption.next_attempt_at <= datetime.now(UTC),
                    )
                    .order_by(EventConsumption.next_attempt_at)
                    .limit(self.settings.event_batch_size)
                )
            ).all()
        for consumer, event_id in due:
            await self.process(consumer, event_id, self.handler_for(consumer), from_retry=True)
        return len(due)

    def handler_for(self, consumer: str) -> Handler:
        if consumer == "stats":
            return self._count
        if consumer.startswith("webhook:"):
            return self._deliverer(uuid.UUID(consumer.removeprefix("webhook:")))
        raise ValueError(f"unknown consumer {consumer}")

    async def run_once(self) -> bool:
        """One pass of relay, consume and retry. Returns True if anything happened."""
        relayed = await self.relay_once()
        consumed = await self.consume_once()
        retried = await self.retry_once()
        await self.update_gauges()
        return bool(relayed or consumed or retried)

    # --- consumers ------------------------------------------------------------------------

    async def _count(self, session: AsyncSession, event: DomainEvent) -> str | None:
        """Read model: events per organization, day and type (exactly once per event)."""
        day = event.occurred_at.astimezone(UTC).date()
        await session.execute(
            insert(EventDailyCount)
            .values(organization_id=event.organization_id, day=day, type=event.type, count=1)
            .on_conflict_do_update(
                index_elements=["organization_id", "day", "type"],
                set_={"count": EventDailyCount.count + 1},
            )
        )
        return None

    def _deliverer(self, subscription_id: uuid.UUID) -> Handler:
        async def deliver(session: AsyncSession, event: DomainEvent) -> str | None:
            sub = await session.get(WebhookSubscription, subscription_id)
            if sub is None or sub.status != "active":
                return None  # removed or paused: nothing to deliver
            try:
                url = check_base_url(sub.url, self.settings.integration_allowed_hosts)
            except ValueError as exc:
                return str(exc)
            body = webhook_body(event)
            timestamp = str(int(time.time()))
            secret = self.box.decrypt(sub.secret_encrypted)["secret"]
            headers = {
                "Content-Type": "application/json",
                "X-NexusAI-Event-Id": str(event.id),
                "X-NexusAI-Event-Type": event.type,
                "X-NexusAI-Timestamp": timestamp,
                "X-NexusAI-Signature": webhook_signature(secret, timestamp, body),
            }
            propagate.inject(headers)  # receivers can join the trace of the original change
            sub.last_delivery_at = datetime.now(UTC)
            try:
                async with httpx.AsyncClient(
                    timeout=self.settings.webhook_delivery_timeout_seconds,
                    transport=self.transport,
                    follow_redirects=False,  # a redirect could leave the allowlist
                ) as client:
                    response = await client.post(url, content=body, headers=headers)
            except httpx.HTTPError as exc:
                sub.last_delivery_status = f"error: {type(exc).__name__}"
                return f"delivery failed: {type(exc).__name__}"
            sub.last_delivery_status = f"HTTP {response.status_code}"
            if response.status_code >= 300:
                return f"endpoint returned HTTP {response.status_code}"
            return None

        return deliver
