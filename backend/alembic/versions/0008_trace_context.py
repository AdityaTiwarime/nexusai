"""Observability: carry the W3C trace context from the request that queued work to the
worker that does it (ingestion jobs) and to event consumers (outbox events).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-02 20:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("ingestion_jobs", sa.Column("traceparent", sa.String(length=64), nullable=True))
    op.add_column("events", sa.Column("traceparent", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("events", "traceparent")
    op.drop_column("ingestion_jobs", "traceparent")
