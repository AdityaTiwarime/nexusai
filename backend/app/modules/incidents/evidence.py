"""Evidence gathering: what NexusAI's own records say happened in a time window.

Everything here is a fact read from the database, never a guess. Each source becomes
zero or more evidence items, and each item keeps references to the rows it came from,
so a person can check it.

Sources (all scoped to one organization):
- integration_calls: failed calls to ServiceNow / Salesforce / email, grouped by system
  and operation, with the HTTP status classes (auth, rate limit, server, network)
- integrations: connections whose last health check failed (current state)
- event_consumptions: webhook / stats deliveries that are retrying or dead-lettered
- ingestion_jobs: documents that failed to process, grouped by error
- agent_runs: failed runs and their step errors
- messages: AI Chat no-evidence rate and latency compared with the week before
- audit_logs: configuration changes in the window and the two hours before it
"""

import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.agents.models import AgentRun, RunStatus
from app.modules.audit.models import AuditLog
from app.modules.documents.models import Document, IngestionJob, JobStatus
from app.modules.events.models import DomainEvent, EventConsumption, WebhookSubscription
from app.modules.integrations.models import Integration, IntegrationCall
from app.modules.rag.models import AnswerStatus, Message, MessageRole

# Changes this long before the window are still collected: a bad change usually comes first.
CHANGE_LOOKBACK = timedelta(hours=2)
CHANGE_ACTIONS = (
    "integration.created",
    "integration.updated",
    "integration.deleted",
    "integration.webhook_secret_rotated",
    "event.subscription_created",
    "event.subscription_updated",
    "event.subscription_deleted",
    "document.deleted",
    "document.updated",
    "user.updated",
)
MAX_REFS = 20
NO_EVIDENCE_RATE = 0.3
MIN_MESSAGES = 3
LATENCY_FACTOR = 2.0


@dataclass
class Evidence:
    kind: str
    source: str
    summary: str
    first_at: datetime
    last_at: datetime
    count: int = 1
    attributes: dict[str, Any] = field(default_factory=dict)
    refs: list[dict[str, str]] = field(default_factory=list)
    id: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "source": self.source,
            "summary": self.summary,
            "first_at": self.first_at.isoformat(),
            "last_at": self.last_at.isoformat(),
            "count": self.count,
            "attributes": self.attributes,
            "refs": self.refs[:MAX_REFS],
        }


def status_class(http_status: int | None) -> str:
    if http_status in (401, 403):
        return "auth"
    if http_status == 429:
        return "rate_limited"
    if http_status is None:
        return "network"
    if http_status >= 500:
        return "server"
    return "client"


def _short(text: str | None, limit: int = 200) -> str | None:
    if not text:
        return None
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


_ID_LIKE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f-]{27,}\b|\b\d{3,}\b")


def _error_key(error: str | None) -> str:
    """Group 'failed: doc 4711' and 'failed: doc 4712' together."""
    return _ID_LIKE.sub("#", (error or "unknown error").lower())[:120]


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


async def _connector_failures(
    session: AsyncSession, org: uuid.UUID, start: datetime, end: datetime
) -> list[Evidence]:
    rows = (
        await session.execute(
            select(IntegrationCall, Integration.kind, Integration.name)
            .join(Integration, Integration.id == IntegrationCall.integration_id)
            .where(
                IntegrationCall.organization_id == org,
                IntegrationCall.created_at >= start,
                IntegrationCall.created_at < end,
            )
            .order_by(IntegrationCall.created_at)
        )
    ).all()
    calls: dict[uuid.UUID, list] = defaultdict(list)
    names: dict[uuid.UUID, tuple[str, str]] = {}
    for call, kind, name in rows:
        calls[call.integration_id].append(call)
        names[call.integration_id] = (kind, name)

    # One item per connected system: a broken credential fails every operation alike.
    items = []
    for integration_id, group in calls.items():
        failed = [c for c in group if c.outcome != "success"]
        if not failed:
            continue
        kind, name = names[integration_id]
        classes: dict[str, int] = defaultdict(int)
        operations: dict[str, int] = defaultdict(int)
        for c in failed:
            classes[status_class(c.http_status)] += 1
            operations[c.operation] += 1
        statuses = sorted({c.http_status for c in failed if c.http_status is not None})
        last_success = max(
            (
                c.created_at
                for c in group
                if c.outcome == "success" and c.created_at < failed[0].created_at
            ),
            default=None,
        )
        items.append(
            Evidence(
                kind="connector_failures",
                source="integration_calls",
                summary=(
                    f"{_plural(len(failed), 'failed call')} to {name} ({kind}) out of {len(group)}"
                    + (f"; HTTP {', '.join(map(str, statuses))}" if statuses else "")
                    + f" ({', '.join(sorted(operations))})"
                ),
                first_at=failed[0].created_at,
                last_at=failed[-1].created_at,
                count=len(failed),
                attributes={
                    "integration_id": str(integration_id),
                    "integration_kind": kind,
                    "integration_name": name,
                    "operations": dict(operations),
                    "calls": len(group),
                    "failures": len(failed),
                    "failure_classes": dict(classes),
                    "http_statuses": statuses,
                    "retried_calls": sum(1 for c in group if c.attempts > 1),
                    "last_success_before": last_success.isoformat() if last_success else None,
                    "sample_error": _short(failed[-1].error),
                },
                refs=[{"type": "integration_call", "id": str(c.id)} for c in failed],
            )
        )
    return items


async def _unhealthy_connectors(
    session: AsyncSession, org: uuid.UUID, now: datetime
) -> list[Evidence]:
    rows = (
        await session.scalars(
            select(Integration).where(
                Integration.organization_id == org,
                Integration.health_status == "error",
                Integration.status == "active",
            )
        )
    ).all()
    return [
        Evidence(
            kind="connector_unhealthy",
            source="integrations",
            summary=f"{i.name} ({i.kind}) failed its last health check",
            first_at=i.health_checked_at or now,
            last_at=i.health_checked_at or now,
            attributes={
                "integration_id": str(i.id),
                "integration_kind": i.kind,
                "integration_name": i.name,
                "last_error": _short(i.last_error),
                "current_state": True,
            },
            refs=[{"type": "integration", "id": str(i.id)}],
        )
        for i in rows
    ]


async def _event_delivery_failures(
    session: AsyncSession, org: uuid.UUID, start: datetime, end: datetime
) -> list[Evidence]:
    rows = (
        await session.execute(
            select(EventConsumption, DomainEvent.type)
            .join(DomainEvent, DomainEvent.id == EventConsumption.event_id)
            .where(
                EventConsumption.organization_id == org,
                EventConsumption.status.in_(("retrying", "dead")),
                EventConsumption.updated_at >= start,
                EventConsumption.updated_at < end,
            )
            .order_by(EventConsumption.updated_at)
        )
    ).all()
    groups: dict[tuple[str, str], list] = defaultdict(list)
    for consumption, event_type in rows:
        groups[(consumption.consumer, consumption.status)].append((consumption, event_type))

    subscription_ids = {
        uuid.UUID(consumer.split(":", 1)[1])
        for consumer, _ in groups
        if consumer.startswith("webhook:")
    }
    subscriptions = {}
    if subscription_ids:
        found = await session.scalars(
            select(WebhookSubscription).where(WebhookSubscription.id.in_(subscription_ids))
        )
        subscriptions = {s.id: s for s in found}

    items = []
    for (consumer, status), group in groups.items():
        consumptions = [c for c, _ in group]
        label = consumer
        attributes: dict[str, Any] = {"consumer": consumer, "status": status}
        if consumer.startswith("webhook:"):
            sub = subscriptions.get(uuid.UUID(consumer.split(":", 1)[1]))
            if sub is not None:
                label = f"webhook '{sub.name}' ({urlsplit(sub.url).hostname})"
                attributes |= {
                    "subscription_id": str(sub.id),
                    "endpoint_host": urlsplit(sub.url).hostname,
                }
        state = "dead-lettered" if status == "dead" else "retrying"
        items.append(
            Evidence(
                kind="event_delivery_failures",
                source="event_consumptions",
                summary=f"{_plural(len(group), 'event delivery')} to {label} {state}",
                first_at=consumptions[0].updated_at,
                last_at=consumptions[-1].updated_at,
                count=len(group),
                attributes=attributes
                | {
                    "event_types": sorted({t for _, t in group}),
                    "max_attempts": max(c.attempts for c in consumptions),
                    "sample_error": _short(consumptions[-1].last_error),
                },
                refs=[{"type": "event", "id": str(c.event_id)} for c in consumptions],
            )
        )
    return items


async def _ingestion_failures(
    session: AsyncSession, org: uuid.UUID, start: datetime, end: datetime
) -> list[Evidence]:
    when = func.coalesce(IngestionJob.finished_at, IngestionJob.created_at)
    rows = (
        await session.execute(
            select(IngestionJob, Document.title)
            .join(Document, Document.id == IngestionJob.document_id)
            .where(
                IngestionJob.organization_id == org,
                IngestionJob.last_error.is_not(None),
                or_(
                    IngestionJob.status == JobStatus.FAILED,
                    and_(IngestionJob.attempts > 1, IngestionJob.status != JobStatus.FAILED),
                ),
                when >= start,
                when < end,
            )
            .order_by(when)
        )
    ).all()
    groups: dict[str, list] = defaultdict(list)
    for job, title in rows:
        groups[_error_key(job.last_error)].append((job, title))
    items = []
    for group in groups.values():
        jobs = [j for j, _ in group]
        failed = sum(1 for j in jobs if j.status == JobStatus.FAILED)
        at = [j.finished_at or j.created_at for j in jobs]
        items.append(
            Evidence(
                kind="ingestion_failures",
                source="ingestion_jobs",
                summary=(
                    f"{_plural(len(jobs), 'document job')} hit the same error"
                    f" ({failed} failed for good): {_short(jobs[-1].last_error, 120)}"
                ),
                first_at=min(at),
                last_at=max(at),
                count=len(jobs),
                attributes={
                    "failed": failed,
                    "retried": len(jobs) - failed,
                    "documents": sorted({t for _, t in group})[:10],
                    "sample_error": _short(jobs[-1].last_error),
                },
                refs=[{"type": "document", "id": str(j.document_id)} for j in jobs],
            )
        )
    return items


async def _agent_failures(
    session: AsyncSession, org: uuid.UUID, start: datetime, end: datetime
) -> list[Evidence]:
    when = func.coalesce(AgentRun.completed_at, AgentRun.created_at)
    runs = (
        await session.scalars(
            select(AgentRun)
            .where(
                AgentRun.organization_id == org,
                AgentRun.status == RunStatus.FAILED,
                when >= start,
                when < end,
            )
            .order_by(when)
        )
    ).all()
    if not runs:
        return []
    errors: list[str] = []
    tools: dict[str, int] = defaultdict(int)
    for run in runs:
        for step in run.steps:
            if step.get("status") == "failed":
                tools[step["tool"]] += 1
                if step.get("error"):
                    errors.append(step["error"])
        if run.error:
            errors.append(run.error)
    at = [r.completed_at or r.created_at for r in runs]
    return [
        Evidence(
            kind="agent_failures",
            source="agent_runs",
            summary=(
                f"{_plural(len(runs), 'agent run')} failed"
                + (f"; failing tools: {', '.join(sorted(tools))}" if tools else "")
            ),
            first_at=min(at),
            last_at=max(at),
            count=len(runs),
            attributes={
                "failed_tools": dict(tools),
                "sample_errors": list(dict.fromkeys(_short(e) for e in errors))[:3],
            },
            refs=[{"type": "agent_run", "id": str(r.id)} for r in runs],
        )
    ]


async def _chat_signals(
    session: AsyncSession, org: uuid.UUID, start: datetime, end: datetime
) -> list[Evidence]:
    def answers(lo: datetime, hi: datetime):
        return select(Message).where(
            Message.organization_id == org,
            Message.role == MessageRole.ASSISTANT,
            Message.created_at >= lo,
            Message.created_at < hi,
        )

    current = (await session.scalars(answers(start, end).order_by(Message.created_at))).all()
    if len(current) < MIN_MESSAGES:
        return []
    items = []
    no_evidence = [m for m in current if m.status == AnswerStatus.NO_EVIDENCE]
    rate = len(no_evidence) / len(current)
    if rate >= NO_EVIDENCE_RATE:
        items.append(
            Evidence(
                kind="chat_no_evidence",
                source="messages",
                summary=(
                    f"{len(no_evidence)} of {len(current)} AI Chat questions ({rate:.0%}) "
                    "got no answer because no document supported one"
                ),
                first_at=no_evidence[0].created_at,
                last_at=no_evidence[-1].created_at,
                count=len(no_evidence),
                attributes={"answers": len(current), "no_evidence_rate": round(rate, 3)},
                refs=[{"type": "message", "id": str(m.id)} for m in no_evidence],
            )
        )

    p95 = func.percentile_cont(0.95).within_group(Message.latency_ms)
    baseline_start = start - timedelta(days=7)
    baseline = await session.execute(
        select(p95, func.count(Message.latency_ms)).where(
            Message.organization_id == org,
            Message.role == MessageRole.ASSISTANT,
            Message.created_at >= baseline_start,
            Message.created_at < start,
        )
    )
    baseline_p95, baseline_n = baseline.one()
    current_p95 = (
        await session.execute(
            select(p95).where(
                Message.organization_id == org,
                Message.role == MessageRole.ASSISTANT,
                Message.created_at >= start,
                Message.created_at < end,
            )
        )
    ).scalar()
    if (
        baseline_n >= MIN_MESSAGES
        and baseline_p95
        and current_p95
        and current_p95 >= LATENCY_FACTOR * baseline_p95
    ):
        slow = [m for m in current if (m.latency_ms or 0) >= baseline_p95]
        items.append(
            Evidence(
                kind="chat_latency",
                source="messages",
                summary=(
                    f"AI Chat p95 latency was {current_p95:.0f} ms, "
                    f"{current_p95 / baseline_p95:.1f}x the previous 7 days ({baseline_p95:.0f} ms)"
                ),
                first_at=(slow or current)[0].created_at,
                last_at=(slow or current)[-1].created_at,
                count=len(slow),
                attributes={
                    "p95_ms": round(current_p95),
                    "baseline_p95_ms": round(baseline_p95),
                    "models": sorted({m.model for m in current if m.model}),
                },
                refs=[{"type": "message", "id": str(m.id)} for m in slow],
            )
        )
    return items


async def _changes(
    session: AsyncSession, org: uuid.UUID, start: datetime, end: datetime
) -> list[Evidence]:
    rows = (
        await session.scalars(
            select(AuditLog)
            .where(
                AuditLog.organization_id == org,
                AuditLog.action.in_(CHANGE_ACTIONS),
                AuditLog.created_at >= start - CHANGE_LOOKBACK,
                AuditLog.created_at < end,
            )
            .order_by(AuditLog.created_at)
            .limit(20)
        )
    ).all()
    items = []
    for entry in rows:
        details = entry.details or {}
        changed = details.get("changed")
        what = f" ({', '.join(changed)})" if isinstance(changed, list) and changed else ""
        before = " before the window" if entry.created_at < start else ""
        items.append(
            Evidence(
                kind="config_change",
                source="audit_logs",
                summary=f"{entry.action}{what} on {entry.target_type or 'organization'}{before}",
                first_at=entry.created_at,
                last_at=entry.created_at,
                attributes={
                    "action": entry.action,
                    "target_type": entry.target_type,
                    "target_id": entry.target_id,
                    "changed": changed if isinstance(changed, list) else None,
                    "actor_id": str(entry.actor_id) if entry.actor_id else None,
                },
                refs=[{"type": "audit_log", "id": str(entry.id)}],
            )
        )
    return items


async def gather(
    session: AsyncSession, organization_id: uuid.UUID, start: datetime, end: datetime, now: datetime
) -> list[Evidence]:
    items: list[Evidence] = []
    items += await _changes(session, organization_id, start, end)
    items += await _connector_failures(session, organization_id, start, end)
    items += await _unhealthy_connectors(session, organization_id, now)
    items += await _event_delivery_failures(session, organization_id, start, end)
    items += await _ingestion_failures(session, organization_id, start, end)
    items += await _agent_failures(session, organization_id, start, end)
    items += await _chat_signals(session, organization_id, start, end)
    items.sort(key=lambda e: (e.first_at, e.kind))
    for number, item in enumerate(items, start=1):
        item.id = f"E{number}"
    return items


def build_timeline(evidence: list[Evidence]) -> list[dict[str, Any]]:
    """Evidence in time order. Each entry cites the evidence it comes from."""
    entries = []
    for e in evidence:
        if e.kind == "connector_unhealthy":
            text = e.summary
        elif e.count > 1 and e.last_at != e.first_at:
            text = f"First of: {e.summary}"
        else:
            text = e.summary
        entries.append(
            {"at": e.first_at.isoformat(), "kind": e.kind, "text": text, "evidence_id": e.id}
        )
        if e.count > 1 and e.last_at != e.first_at and e.kind != "connector_unhealthy":
            entries.append(
                {
                    "at": e.last_at.isoformat(),
                    "kind": e.kind,
                    "text": f"Last of: {e.summary}",
                    "evidence_id": e.id,
                }
            )
    entries.sort(key=lambda t: t["at"])
    return entries
