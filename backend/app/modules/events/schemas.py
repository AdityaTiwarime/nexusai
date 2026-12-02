"""Event types and their payload schemas.

Every event type has a version and a strict schema. Payloads are validated when the
event is recorded, so a consumer never sees an event that doesn't match its contract.
Changing a payload incompatibly means a new version (e.g. "ticket.created" v2) while
consumers still accept v1 until they're updated.
"""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DocumentProcessed(_Payload):
    document_id: uuid.UUID
    title: str
    version: int
    status: Literal["ready", "failed"]
    chunk_count: int | None = None
    error: str | None = None


class ApprovalRequested(_Payload):
    approval_id: uuid.UUID
    run_id: uuid.UUID
    requested_by: uuid.UUID
    actions: list[str]
    expires_at: datetime


class ApprovalDecided(_Payload):
    approval_id: uuid.UUID
    run_id: uuid.UUID
    decision: Literal["approved", "rejected"]
    decided_by: uuid.UUID


class AgentRunFinished(_Payload):
    run_id: uuid.UUID
    status: Literal["completed", "failed", "rejected"]
    summary: str | None = None


class TicketCreated(_Payload):
    run_id: uuid.UUID
    ticket_number: str
    priority: str | None = None
    external_number: str | None = None


class TicketStatusChanged(_Payload):
    ticket_id: uuid.UUID
    ticket_number: str
    status: str
    source: Literal["servicenow"]


class IncidentOpened(_Payload):
    incident_id: uuid.UUID
    title: str
    severity: Literal["low", "medium", "high"]
    evidence_count: int
    hypothesis_count: int


class IncidentResolved(_Payload):
    incident_id: uuid.UUID
    title: str
    resolved_by: uuid.UUID


# type -> (current version, schema)
EVENT_TYPES: dict[str, tuple[int, type[_Payload]]] = {
    "document.processed": (1, DocumentProcessed),
    "approval.requested": (1, ApprovalRequested),
    "approval.decided": (1, ApprovalDecided),
    "agent_run.finished": (1, AgentRunFinished),
    "ticket.created": (1, TicketCreated),
    "ticket.status_changed": (1, TicketStatusChanged),
    "incident.opened": (1, IncidentOpened),
    "incident.resolved": (1, IncidentResolved),
}


class UnknownEventType(ValueError):
    pass
