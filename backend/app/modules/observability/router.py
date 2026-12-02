"""Observability summary for the organization (the in-app Observability page).

Prometheus and Grafana describe the whole platform; this endpoint answers the tenant's
own questions from the database: how is AI Chat doing (answer rate, latency, tokens,
estimated cost), are agents and approvals flowing, are connected systems healthy, is
document processing and event delivery keeping up. Scoped to the caller's organization.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import Float, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session
from app.core.observability import llm_cost_usd, tracing_enabled
from app.modules.agents.models import AgentRun, ApprovalRequest
from app.modules.auth.deps import require_roles
from app.modules.auth.models import User
from app.modules.auth.roles import Role
from app.modules.documents.models import Document, IngestionJob
from app.modules.events.models import EventConsumption
from app.modules.integrations.models import Integration, IntegrationCall
from app.modules.rag.models import Message

router = APIRouter(prefix="/observability", tags=["observability"])

Session = Annotated[AsyncSession, Depends(get_session)]
Viewer = Annotated[User, Depends(require_roles(Role.ORG_ADMIN, Role.MANAGER))]


class ModelUsage(BaseModel):
    model: str
    answers: int
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float


class DayPoint(BaseModel):
    day: date
    questions: int
    no_evidence: int
    tokens: int


class ChatSummary(BaseModel):
    questions: int
    answered: int
    no_evidence: int
    no_evidence_rate: float | None
    latency_p50_ms: float | None
    latency_p95_ms: float | None
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float
    by_model: list[ModelUsage]
    daily: list[DayPoint]


class AgentSummary(BaseModel):
    runs_by_status: dict[str, int]
    approvals_pending: int
    approval_wait_p50_minutes: float | None


class ConnectorHealth(BaseModel):
    kind: str
    calls: int
    failures: int
    success_rate: float | None
    latency_p95_ms: float | None
    avg_attempts: float | None


class PipelineSummary(BaseModel):
    documents_by_status: dict[str, int]
    jobs_failed: int
    jobs_retried: int
    event_dead_letters: int
    event_retrying: int


class ObservabilitySummary(BaseModel):
    days: int
    since: datetime
    tracing_enabled: bool
    chat: ChatSummary
    agents: AgentSummary
    connectors: list[ConnectorHealth]
    pipeline: PipelineSummary


def _pct(column, fraction: float):  # type: ignore[no-untyped-def]
    return func.percentile_cont(fraction).within_group(column.asc())


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(float(value), digits)


@router.get("/summary", response_model=ObservabilitySummary)
async def summary(
    session: Session,
    user: Viewer,
    days: Annotated[int, Query(ge=1, le=90)] = 7,
) -> ObservabilitySummary:
    org = user.organization_id
    since = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=days - 1
    )
    answers = (
        Message.organization_id == org,
        Message.role == "assistant",
        Message.created_at >= since,
    )

    # --- AI Chat ---
    total, no_ev, p50, p95, tok_in, tok_out = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(Message.status == "no_evidence"),
                _pct(Message.latency_ms, 0.5),
                _pct(Message.latency_ms, 0.95),
                func.coalesce(func.sum(Message.input_tokens), 0),
                func.coalesce(func.sum(Message.output_tokens), 0),
            ).where(*answers)
        )
    ).one()
    by_model = []
    for model, count, m_in, m_out in (
        await session.execute(
            select(
                Message.model,
                func.count(),
                func.coalesce(func.sum(Message.input_tokens), 0),
                func.coalesce(func.sum(Message.output_tokens), 0),
            )
            .where(*answers)
            .group_by(Message.model)
            .order_by(func.count().desc())
        )
    ).all():
        model = model or "unknown"
        by_model.append(
            ModelUsage(
                model=model,
                answers=count,
                input_tokens=m_in,
                output_tokens=m_out,
                estimated_cost_usd=round(llm_cost_usd(model, m_in, m_out), 6),
            )
        )
    day = func.date_trunc("day", Message.created_at)
    per_day = {
        d.date(): (q, n, t)
        for d, q, n, t in (
            await session.execute(
                select(
                    day,
                    func.count(),
                    func.count().filter(Message.status == "no_evidence"),
                    func.coalesce(
                        func.sum(
                            func.coalesce(Message.input_tokens, 0)
                            + func.coalesce(Message.output_tokens, 0)
                        ),
                        0,
                    ),
                )
                .where(*answers)
                .group_by(day)
            )
        ).all()
    }
    daily = []
    for i in range(days):
        d = (since + timedelta(days=i)).date()
        q, n, t = per_day.get(d, (0, 0, 0))
        daily.append(DayPoint(day=d, questions=q, no_evidence=n, tokens=t))
    chat = ChatSummary(
        questions=total,
        answered=total - no_ev,
        no_evidence=no_ev,
        no_evidence_rate=_round(no_ev / total, 4) if total else None,
        latency_p50_ms=_round(p50),
        latency_p95_ms=_round(p95),
        input_tokens=tok_in,
        output_tokens=tok_out,
        estimated_cost_usd=round(sum(m.estimated_cost_usd for m in by_model), 6),
        by_model=by_model,
        daily=daily,
    )

    # --- agents and approvals ---
    runs = dict(
        (
            await session.execute(
                select(AgentRun.status, func.count())
                .where(AgentRun.organization_id == org, AgentRun.created_at >= since)
                .group_by(AgentRun.status)
            )
        ).all()
    )
    pending = await session.scalar(
        select(func.count()).where(
            ApprovalRequest.organization_id == org, ApprovalRequest.status == "pending"
        )
    )
    wait = await session.scalar(
        select(
            _pct(
                func.extract("epoch", ApprovalRequest.decided_at - ApprovalRequest.created_at) / 60,
                0.5,
            )
        ).where(
            ApprovalRequest.organization_id == org,
            ApprovalRequest.decided_at.is_not(None),
            ApprovalRequest.decided_at >= since,
        )
    )
    agents = AgentSummary(
        runs_by_status=runs, approvals_pending=pending or 0, approval_wait_p50_minutes=_round(wait)
    )

    # --- connected systems ---
    connectors = []
    for kind, calls, failures, lat95, attempts in (
        await session.execute(
            select(
                Integration.kind,
                func.count(),
                func.count().filter(IntegrationCall.outcome == "failure"),
                _pct(IntegrationCall.latency_ms, 0.95),
                func.avg(cast(IntegrationCall.attempts, Float)),
            )
            .join(Integration, Integration.id == IntegrationCall.integration_id)
            .where(IntegrationCall.organization_id == org, IntegrationCall.created_at >= since)
            .group_by(Integration.kind)
            .order_by(Integration.kind)
        )
    ).all():
        connectors.append(
            ConnectorHealth(
                kind=kind,
                calls=calls,
                failures=failures,
                success_rate=_round((calls - failures) / calls, 4) if calls else None,
                latency_p95_ms=_round(lat95),
                avg_attempts=_round(attempts, 2),
            )
        )

    # --- documents and events ---
    docs = dict(
        (
            await session.execute(
                select(Document.status, func.count())
                .where(Document.organization_id == org)
                .group_by(Document.status)
            )
        ).all()
    )
    failed_jobs, retried_jobs = (
        await session.execute(
            select(
                func.count().filter(IngestionJob.status == "failed"),
                func.count().filter(IngestionJob.attempts > 1),
            ).where(IngestionJob.organization_id == org, IngestionJob.created_at >= since)
        )
    ).one()
    dead, retrying = (
        await session.execute(
            select(
                func.count().filter(EventConsumption.status == "dead"),
                func.count().filter(EventConsumption.status == "retrying"),
            ).where(EventConsumption.organization_id == org)
        )
    ).one()
    pipeline = PipelineSummary(
        documents_by_status=docs,
        jobs_failed=failed_jobs,
        jobs_retried=retried_jobs,
        event_dead_letters=dead,
        event_retrying=retrying,
    )
    return ObservabilitySummary(
        days=days,
        since=since,
        tracing_enabled=tracing_enabled(),
        chat=chat,
        agents=agents,
        connectors=connectors,
        pipeline=pipeline,
    )
