"""Incidents: an investigation of a time window in one organization.

The three JSONB lists are kept apart on purpose:

- evidence: facts read from NexusAI's own records (connector call log, event deliveries,
  ingestion jobs, agent runs, chat answers, audit log). Each item has an ID (E1, E2, ...)
  and points at the rows it was built from.
- timeline: evidence put in time order. Every entry cites an evidence ID.
- hypotheses: possible explanations. Written by the rule analyzer or an LLM, never
  stored as fact, and each must cite the evidence IDs that support it.

Remediation is never automatic: it is an agent run that waits for a manager's approval.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import Timestamps, UUIDPrimaryKey


class Severity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class IncidentStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


class Incident(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "incidents"
    __table_args__ = (
        CheckConstraint("severity IN ('low', 'medium', 'high')", name="severity_valid"),
        CheckConstraint("status IN ('open', 'resolved')", name="status_valid"),
        CheckConstraint("window_end > window_start", name="window_valid"),
        Index("ix_incidents_organization_id_created_at", "organization_id", "created_at"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=IncidentStatus.OPEN)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    opened_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    # Who wrote the hypotheses: "rules" or "llm:<model>".
    analyzer: Mapped[str] = mapped_column(String(100), nullable=False)
    investigated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    timeline: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    hypotheses: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    # Passages from the organization's own documents (runbooks) that match the hypotheses.
    runbooks: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    remediation_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="SET NULL")
    )
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution: Mapped[str | None] = mapped_column(String(2000))
