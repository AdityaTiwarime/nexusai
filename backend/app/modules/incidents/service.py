"""Opening, investigating, remediating and resolving incidents.

Investigation = gather evidence -> timeline -> hypotheses -> runbook passages.
Remediation = an agent run with a fixed plan (create a ticket that carries the
evidence and labels hypotheses as unconfirmed). It is a mutating action, so it waits
for a manager's approval like any other agent action; nothing changes on its own.
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import observability as obs
from app.core.config import Settings
from app.llm.embeddings import EmbeddingError, EmbeddingProvider
from app.modules.agents import service as agents
from app.modules.agents.models import AgentRun, RunStatus
from app.modules.agents.planner import PlannedStep
from app.modules.audit import service as audit
from app.modules.auth.models import User
from app.modules.events.service import emit
from app.modules.incidents import evidence as ev
from app.modules.incidents.analysis import AnalysisError, Analyzer, Hypothesis, RuleAnalyzer
from app.modules.incidents.models import Incident, IncidentStatus
from app.modules.integrations.runtime import IntegrationRuntime
from app.modules.rag.retrieval import retrieve

logger = logging.getLogger("nexusai.incidents")

RUNBOOK_PASSAGES_PER_HYPOTHESIS = 2
RUNBOOK_HYPOTHESES = 3
# A remediation run in one of these states can be replaced by a new proposal.
REPLACEABLE = {RunStatus.REJECTED, RunStatus.EXPIRED, RunStatus.FAILED}


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class Invalid(Exception):
    pass


def resolve_window(
    *,
    start: datetime | None,
    end: datetime | None,
    lookback_minutes: int,
    max_hours: int,
    now: datetime,
) -> tuple[datetime, datetime]:
    end = (end or now).astimezone(UTC)
    start = (start or end - timedelta(minutes=lookback_minutes)).astimezone(UTC)
    if end > now + timedelta(minutes=5):
        raise Invalid("The window can't end in the future.")
    if start >= end:
        raise Invalid("The window must start before it ends.")
    if end - start > timedelta(hours=max_hours):
        raise Invalid(f"The window can be at most {max_hours} hours long.")
    return start, end


async def _runbooks(
    session: AsyncSession,
    *,
    user: User,
    title: str,
    hypotheses: list[Hypothesis],
    embedder: EmbeddingProvider,
    settings: Settings,
) -> list[dict[str, Any]]:
    """Passages from the organization's own documents that match the hypotheses.

    Uses the normal retrieval (tenant and role filters, evidence threshold), so a
    runbook appears only if it really matches and the investigator may read it.
    """
    queries = [(h.id, h.runbook_query) for h in hypotheses[:RUNBOOK_HYPOTHESES] if h.runbook_query]
    if not queries:
        queries = [(None, title)]
    found: dict[str, dict[str, Any]] = {}
    for hypothesis_id, query in queries:
        result = await retrieve(
            session,
            user=user,
            query=query,
            embedder=embedder,
            settings=settings,
            top_k=RUNBOOK_PASSAGES_PER_HYPOTHESIS,
        )
        for p in result.passages:
            key = str(p.chunk_id)
            if key not in found:
                found[key] = {
                    "document_id": str(p.document_id),
                    "document_title": p.document_title,
                    "chunk_index": p.chunk_index,
                    "page_start": p.page_start,
                    "excerpt": p.content[:600],
                    "score": round(p.score, 3),
                    "for_hypotheses": [],
                }
            if hypothesis_id and hypothesis_id not in found[key]["for_hypotheses"]:
                found[key]["for_hypotheses"].append(hypothesis_id)
    return sorted(found.values(), key=lambda r: -r["score"])


async def _investigate(
    session: AsyncSession,
    incident: Incident,
    *,
    user: User,
    analyzer: Analyzer,
    embedder: EmbeddingProvider,
    settings: Settings,
) -> None:
    now = datetime.now(UTC)
    with obs.tracer.start_as_current_span(
        "incident.investigate", attributes={"nexus.analyzer": analyzer.name}
    ) as span:
        evidence = await ev.gather(
            session, incident.organization_id, incident.window_start, incident.window_end, now
        )
        analyzer_name = analyzer.name
        try:
            hypotheses = await analyzer.analyze(incident.title, evidence)
        except AnalysisError as exc:
            # The evidence is still worth having; fall back to the rules and say so.
            logger.warning("incident analyzer failed, using rules", extra={"error": str(exc)})
            hypotheses = await RuleAnalyzer().analyze(incident.title, evidence)
            analyzer_name = f"rules (fallback: {analyzer.name} failed)"[:100]
        try:
            runbooks = await _runbooks(
                session,
                user=user,
                title=incident.title,
                hypotheses=hypotheses,
                embedder=embedder,
                settings=settings,
            )
        except EmbeddingError as exc:
            logger.warning("runbook search failed", extra={"error": str(exc)})
            runbooks = []
        span.set_attribute("nexus.evidence", len(evidence))
        span.set_attribute("nexus.hypotheses", len(hypotheses))

    incident.evidence = [e.to_json() for e in evidence]
    incident.timeline = ev.build_timeline(evidence)
    incident.hypotheses = [h.to_json(analyzer_name) for h in hypotheses]
    incident.runbooks = runbooks
    incident.analyzer = analyzer_name
    incident.investigated_at = now


async def open_incident(
    session: AsyncSession,
    *,
    user: User,
    title: str,
    description: str | None,
    severity: str,
    start: datetime,
    end: datetime,
    analyzer: Analyzer,
    embedder: EmbeddingProvider,
    settings: Settings,
    http_request: Request | None,
) -> Incident:
    incident = Incident(
        id=uuid.uuid4(),
        organization_id=user.organization_id,
        title=title.strip(),
        description=(description or "").strip() or None,
        severity=severity,
        status=IncidentStatus.OPEN,
        window_start=start,
        window_end=end,
        opened_by=user.id,
        analyzer=analyzer.name,
        investigated_at=datetime.now(UTC),
    )
    await _investigate(
        session, incident, user=user, analyzer=analyzer, embedder=embedder, settings=settings
    )
    session.add(incident)
    await session.flush()
    audit.record(
        session,
        action="incident.opened",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=http_request,
        target_type="incident",
        target_id=incident.id,
        details={
            "severity": severity,
            "evidence": len(incident.evidence),
            "hypotheses": len(incident.hypotheses),
            "analyzer": incident.analyzer,
        },
    )
    emit(
        session,
        organization_id=user.organization_id,
        type="incident.opened",
        payload={
            "incident_id": incident.id,
            "title": incident.title,
            "severity": severity,
            "evidence_count": len(incident.evidence),
            "hypothesis_count": len(incident.hypotheses),
        },
    )
    await session.commit()
    await session.refresh(incident)
    return incident


async def get(session: AsyncSession, incident_id: uuid.UUID, user: User) -> Incident:
    incident = await session.get(Incident, incident_id)
    if incident is None or incident.organization_id != user.organization_id:
        raise NotFound
    return incident


async def reinvestigate(
    session: AsyncSession,
    incident: Incident,
    *,
    user: User,
    analyzer: Analyzer,
    embedder: EmbeddingProvider,
    settings: Settings,
    http_request: Request | None,
) -> Incident:
    if incident.status == IncidentStatus.RESOLVED:
        raise Conflict("This incident is resolved.")
    await _investigate(
        session, incident, user=user, analyzer=analyzer, embedder=embedder, settings=settings
    )
    audit.record(
        session,
        action="incident.reinvestigated",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=http_request,
        target_type="incident",
        target_id=incident.id,
        details={"evidence": len(incident.evidence), "hypotheses": len(incident.hypotheses)},
    )
    await session.commit()
    await session.refresh(incident)
    return incident


class _FixedPlanner:
    """Hands the agent workflow a plan built here; it is still validated like any plan."""

    name = "incident"

    def __init__(self, steps: list[PlannedStep]) -> None:
        self.steps = steps

    async def plan(self, request: str) -> list[PlannedStep]:
        return self.steps


def remediation_ticket(incident: Incident, hypothesis_ids: list[str] | None) -> dict[str, Any]:
    """Ticket arguments: evidence as fact, hypotheses clearly marked as unconfirmed."""
    chosen = [h for h in incident.hypotheses if not hypothesis_ids or h["id"] in hypothesis_ids][:3]
    window = f"{incident.window_start:%Y-%m-%d %H:%M} to {incident.window_end:%Y-%m-%d %H:%M} UTC"
    lines = [f"Incident window: {window}. Severity: {incident.severity}.", ""]
    if incident.description:
        lines += [incident.description, ""]
    lines.append("Observed evidence (from NexusAI records):")
    lines += [f"- {e['id']}: {e['summary']}" for e in incident.evidence[:8]] or ["- none"]
    if chosen:
        lines += ["", "Hypotheses (NOT confirmed, to investigate):"]
        lines += [
            f"- {h['id']} ({h['confidence']} confidence, cites {', '.join(h['evidence_ids'])}): "
            f"{h['statement']}"
            for h in chosen
        ]
        checks = [c for h in chosen for c in h.get("next_checks", [])][:6]
        if checks:
            lines += ["", "Suggested checks:"] + [f"- {c}" for c in checks]
    if incident.runbooks:
        lines += [
            "",
            "Runbooks: " + ", ".join(dict.fromkeys(r["document_title"] for r in incident.runbooks)),
        ]
    description = "\n".join(lines)
    if len(description) > 4000:
        description = description[:3999] + "…"
    return {
        "title": f"Incident: {incident.title}"[:200],
        "description": description,
        "priority": incident.severity,
    }


async def propose_remediation(
    session: AsyncSession,
    incident: Incident,
    *,
    user: User,
    hypothesis_ids: list[str] | None,
    embedder: EmbeddingProvider,
    settings: Settings,
    integrations: IntegrationRuntime | None,
    http_request: Request | None,
) -> AgentRun:
    if incident.status == IncidentStatus.RESOLVED:
        raise Conflict("This incident is resolved.")
    if hypothesis_ids:
        unknown = set(hypothesis_ids) - {h["id"] for h in incident.hypotheses}
        if unknown:
            raise Invalid(f"Unknown hypotheses: {', '.join(sorted(unknown))}")
    if incident.remediation_run_id:
        current = await session.get(AgentRun, incident.remediation_run_id)
        if current is not None and current.status not in REPLACEABLE:
            raise Conflict("A remediation for this incident is already waiting or done.")

    planner = _FixedPlanner(
        [
            PlannedStep(
                tool="create_ticket",
                args=remediation_ticket(incident, hypothesis_ids),
                reason="Track the incident follow-up with the evidence and hypotheses attached.",
            )
        ]
    )
    incident_id = incident.id
    run = await agents.start_run(
        session,
        user=user,
        request_text=f"Remediate incident '{incident.title}' ({incident_id})",
        planner=planner,
        embedder=embedder,
        settings=settings,
        http_request=http_request,
        integrations=integrations,
    )
    # start_run committed; attach the run to the incident in a new transaction.
    incident = await session.get(Incident, incident_id)
    assert incident is not None
    incident.remediation_run_id = run.id
    audit.record(
        session,
        action="incident.remediation_proposed",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=http_request,
        target_type="incident",
        target_id=incident.id,
        details={"run_id": str(run.id), "status": run.status},
    )
    await session.commit()
    return run


async def resolve(
    session: AsyncSession,
    incident: Incident,
    *,
    user: User,
    resolution: str,
    http_request: Request | None,
) -> Incident:
    if incident.status == IncidentStatus.RESOLVED:
        raise Conflict("This incident is already resolved.")
    incident.status = IncidentStatus.RESOLVED
    incident.resolved_by = user.id
    incident.resolved_at = datetime.now(UTC)
    incident.resolution = resolution.strip()
    audit.record(
        session,
        action="incident.resolved",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=http_request,
        target_type="incident",
        target_id=incident.id,
        details={},
    )
    emit(
        session,
        organization_id=user.organization_id,
        type="incident.resolved",
        payload={"incident_id": incident.id, "title": incident.title, "resolved_by": user.id},
    )
    await session.commit()
    await session.refresh(incident)
    return incident
