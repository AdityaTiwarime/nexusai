"""Recording events (the write side of the outbox)."""

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.observability import current_traceparent
from app.modules.events.models import DomainEvent
from app.modules.events.schemas import EVENT_TYPES, UnknownEventType


def emit(
    session: AsyncSession, *, organization_id: uuid.UUID, type: str, payload: dict[str, Any]
) -> DomainEvent:
    """Add an event to the caller's transaction.

    It commits or rolls back together with the change it describes. Invalid payloads
    raise immediately (pydantic.ValidationError), in the code that produced them.
    """
    if type not in EVENT_TYPES:
        raise UnknownEventType(type)
    version, schema = EVENT_TYPES[type]
    data = schema.model_validate(payload).model_dump(mode="json")
    event = DomainEvent(
        id=uuid.uuid4(),
        organization_id=organization_id,
        type=type,
        version=version,
        payload=data,
        traceparent=current_traceparent(),
    )
    session.add(event)
    return event
