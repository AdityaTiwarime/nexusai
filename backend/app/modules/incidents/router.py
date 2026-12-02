"""Incident investigation endpoints (managers and org admins, own organization only)."""

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_rate_limiter, get_session, get_settings_dep
from app.core.config import Settings
from app.core.rate_limit import Limit, RateLimiter
from app.llm.embeddings import EmbeddingError, EmbeddingProvider
from app.modules.agents.models import AgentRun, ApprovalRequest
from app.modules.auth.deps import require_roles
from app.modules.auth.models import User
from app.modules.auth.roles import Role
from app.modules.incidents import service
from app.modules.incidents.analysis import Analyzer
from app.modules.incidents.models import Incident
from app.modules.rag.router import get_embedder

router = APIRouter(prefix="/incidents", tags=["incidents"])

Session = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
Investigator = Annotated[User, Depends(require_roles(Role.ORG_ADMIN, Role.MANAGER))]
Embedder = Annotated[EmbeddingProvider, Depends(get_embedder)]
Limiter = Annotated[RateLimiter, Depends(get_rate_limiter)]


def get_analyzer(request: Request) -> Analyzer:
    return request.app.state.incident_analyzer


AnalyzerDep = Annotated[Analyzer, Depends(get_analyzer)]


class IncidentCreate(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    severity: Literal["low", "medium", "high"] = "medium"
    # Either an explicit window or "the last N minutes" (default: the last hour).
    window_start: datetime | None = None
    window_end: datetime | None = None
    lookback_minutes: int = Field(default=60, ge=5, le=43_200)


class RemediationCreate(BaseModel):
    # Which hypotheses go into the ticket (default: the top ones).
    hypothesis_ids: list[str] | None = Field(default=None, max_length=6)


class Resolve(BaseModel):
    resolution: str = Field(min_length=3, max_length=2000)


class RemediationOut(BaseModel):
    run_id: uuid.UUID
    status: str
    approval_id: uuid.UUID | None
    approval_status: str | None
    summary: str | None


class IncidentBrief(BaseModel):
    id: uuid.UUID
    title: str
    severity: str
    status: str
    window_start: datetime
    window_end: datetime
    evidence_count: int
    hypothesis_count: int
    top_hypothesis: str | None
    created_at: datetime
    resolved_at: datetime | None


class IncidentOut(BaseModel):
    id: uuid.UUID
    title: str
    description: str | None
    severity: str
    status: str
    window_start: datetime
    window_end: datetime
    analyzer: str
    investigated_at: datetime
    evidence: list[dict[str, Any]]
    timeline: list[dict[str, Any]]
    hypotheses: list[dict[str, Any]]
    runbooks: list[dict[str, Any]]
    remediation: RemediationOut | None
    opened_by_email: str | None
    resolved_by_email: str | None
    resolved_at: datetime | None
    resolution: str | None
    created_at: datetime


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, service.Conflict):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    if isinstance(exc, service.Invalid):
        return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
    if isinstance(exc, EmbeddingError):
        return HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The AI service is temporarily unavailable. Please try again.",
        )
    return HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


async def _out(session: AsyncSession, incident: Incident) -> IncidentOut:
    emails = {}
    ids = {i for i in (incident.opened_by, incident.resolved_by) if i}
    if ids:
        rows = await session.execute(select(User.id, User.email).where(User.id.in_(ids)))
        emails = dict(rows.tuples().all())
    remediation = None
    if incident.remediation_run_id:
        run = await session.get(AgentRun, incident.remediation_run_id)
        approval = await session.scalar(
            select(ApprovalRequest).where(
                ApprovalRequest.agent_run_id == incident.remediation_run_id
            )
        )
        if run is not None:
            remediation = RemediationOut(
                run_id=run.id,
                status=run.status,
                approval_id=approval.id if approval else None,
                approval_status=approval.status if approval else None,
                summary=run.summary,
            )
    return IncidentOut(
        id=incident.id,
        title=incident.title,
        description=incident.description,
        severity=incident.severity,
        status=incident.status,
        window_start=incident.window_start,
        window_end=incident.window_end,
        analyzer=incident.analyzer,
        investigated_at=incident.investigated_at,
        evidence=incident.evidence,
        timeline=incident.timeline,
        hypotheses=incident.hypotheses,
        runbooks=incident.runbooks,
        remediation=remediation,
        opened_by_email=emails.get(incident.opened_by),
        resolved_by_email=emails.get(incident.resolved_by),
        resolved_at=incident.resolved_at,
        resolution=incident.resolution,
        created_at=incident.created_at,
    )


async def _limit(limiter: RateLimiter, settings: Settings, caller: User) -> None:
    decision = await limiter.hit(
        Limit("incident", settings.incident_rate_limit_per_user, 60), str(caller.id)
    )
    if not decision.allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many investigations. Please wait a moment.",
            headers={"Retry-After": str(decision.retry_after)},
        )


@router.post("", response_model=IncidentOut, status_code=status.HTTP_201_CREATED)
async def open_incident(
    body: IncidentCreate,
    request: Request,
    caller: Investigator,
    session: Session,
    settings: SettingsDep,
    analyzer: AnalyzerDep,
    embedder: Embedder,
    limiter: Limiter,
) -> IncidentOut:
    await _limit(limiter, settings, caller)
    try:
        start, end = service.resolve_window(
            start=body.window_start,
            end=body.window_end,
            lookback_minutes=body.lookback_minutes,
            max_hours=settings.incident_max_window_hours,
            now=datetime.now(UTC),
        )
        incident = await service.open_incident(
            session,
            user=caller,
            title=body.title,
            description=body.description,
            severity=body.severity,
            start=start,
            end=end,
            analyzer=analyzer,
            embedder=embedder,
            settings=settings,
            http_request=request,
        )
    except service.Invalid as exc:
        raise _http(exc) from None
    return await _out(session, incident)


@router.get("", response_model=list[IncidentBrief])
async def list_incidents(
    caller: Investigator,
    session: Session,
    status_filter: Annotated[Literal["open", "resolved"] | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[IncidentBrief]:
    query = select(Incident).where(Incident.organization_id == caller.organization_id)
    if status_filter:
        query = query.where(Incident.status == status_filter)
    rows = (await session.scalars(query.order_by(Incident.created_at.desc()).limit(limit))).all()
    return [
        IncidentBrief(
            id=i.id,
            title=i.title,
            severity=i.severity,
            status=i.status,
            window_start=i.window_start,
            window_end=i.window_end,
            evidence_count=len(i.evidence),
            hypothesis_count=len(i.hypotheses),
            top_hypothesis=i.hypotheses[0]["statement"] if i.hypotheses else None,
            created_at=i.created_at,
            resolved_at=i.resolved_at,
        )
        for i in rows
    ]


@router.get("/summary")
async def incidents_summary(caller: Investigator, session: Session) -> dict[str, int]:
    rows = await session.execute(
        select(Incident.status, func.count())
        .where(Incident.organization_id == caller.organization_id)
        .group_by(Incident.status)
    )
    counts = dict(rows.tuples().all())
    return {"open": counts.get("open", 0), "resolved": counts.get("resolved", 0)}


@router.get("/{incident_id}", response_model=IncidentOut)
async def get_incident(
    incident_id: uuid.UUID, caller: Investigator, session: Session
) -> IncidentOut:
    try:
        incident = await service.get(session, incident_id, caller)
    except service.NotFound as exc:
        raise _http(exc) from None
    return await _out(session, incident)


@router.post("/{incident_id}/investigate", response_model=IncidentOut)
async def reinvestigate(
    incident_id: uuid.UUID,
    request: Request,
    caller: Investigator,
    session: Session,
    settings: SettingsDep,
    analyzer: AnalyzerDep,
    embedder: Embedder,
    limiter: Limiter,
) -> IncidentOut:
    await _limit(limiter, settings, caller)
    try:
        incident = await service.get(session, incident_id, caller)
        incident = await service.reinvestigate(
            session,
            incident,
            user=caller,
            analyzer=analyzer,
            embedder=embedder,
            settings=settings,
            http_request=request,
        )
    except (service.NotFound, service.Conflict) as exc:
        raise _http(exc) from None
    return await _out(session, incident)


@router.post("/{incident_id}/remediation", response_model=IncidentOut)
async def propose_remediation(
    incident_id: uuid.UUID,
    body: RemediationCreate,
    request: Request,
    caller: Investigator,
    session: Session,
    settings: SettingsDep,
    embedder: Embedder,
) -> IncidentOut:
    try:
        incident = await service.get(session, incident_id, caller)
        await service.propose_remediation(
            session,
            incident,
            user=caller,
            hypothesis_ids=body.hypothesis_ids,
            embedder=embedder,
            settings=settings,
            integrations=request.app.state.integrations,
            http_request=request,
        )
        incident = await service.get(session, incident_id, caller)
    except (service.NotFound, service.Conflict, service.Invalid, EmbeddingError) as exc:
        await session.rollback()
        raise _http(exc) from None
    return await _out(session, incident)


@router.post("/{incident_id}/resolve", response_model=IncidentOut)
async def resolve(
    incident_id: uuid.UUID, body: Resolve, request: Request, caller: Investigator, session: Session
) -> IncidentOut:
    try:
        incident = await service.get(session, incident_id, caller)
        incident = await service.resolve(
            session, incident, user=caller, resolution=body.resolution, http_request=request
        )
    except (service.NotFound, service.Conflict) as exc:
        raise _http(exc) from None
    return await _out(session, incident)
