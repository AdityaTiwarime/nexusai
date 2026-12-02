"""Events API: the event log, pipeline health, dead letters (replay) and webhook subscriptions.

Managers and org admins can look; only org admins can replay or manage subscriptions.
Everything is scoped to the caller's organization.
"""

import logging
import secrets
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session, get_settings_dep
from app.core.config import Settings
from app.core.crypto import SecretBox
from app.modules.audit import service as audit
from app.modules.auth.deps import require_roles
from app.modules.auth.models import User
from app.modules.auth.roles import Role
from app.modules.events.models import (
    DomainEvent,
    EventConsumption,
    EventDailyCount,
    WebhookSubscription,
)
from app.modules.events.processor import GROUPS
from app.modules.events.schemas import EVENT_TYPES
from app.modules.integrations.connectors import check_base_url

logger = logging.getLogger("nexusai.events")
router = APIRouter(prefix="/events", tags=["events"])

Session = Annotated[AsyncSession, Depends(get_session)]
Admin = Annotated[User, Depends(require_roles(Role.ORG_ADMIN))]
Viewer = Annotated[User, Depends(require_roles(Role.ORG_ADMIN, Role.MANAGER))]
SettingsDep = Annotated[Settings, Depends(get_settings_dep)]


def get_box(request: Request) -> SecretBox:
    return request.app.state.integrations.box


def get_event_redis(request: Request) -> Redis:
    return request.app.state.event_redis


Box = Annotated[SecretBox, Depends(get_box)]
RedisDep = Annotated[Redis, Depends(get_event_redis)]


# --- schemas ------------------------------------------------------------------------------


class EventOut(BaseModel):
    id: uuid.UUID
    type: str
    version: int
    payload: dict[str, Any]
    occurred_at: datetime
    published_at: datetime | None


class GroupStatus(BaseModel):
    name: str
    pending: int  # delivered to a consumer, not yet acknowledged
    lag: int | None  # in the stream, not yet delivered to this group


class PipelineStatus(BaseModel):
    unpublished: int
    oldest_unpublished_seconds: float | None
    retrying: int
    dead: int
    redis: Literal["ok", "error"]
    stream_length: int | None
    groups: list[GroupStatus]


class DailyCount(BaseModel):
    day: date
    type: str
    count: int


class ConsumptionOut(BaseModel):
    consumer: str
    consumer_label: str
    event_id: uuid.UUID
    event_type: str
    status: str
    attempts: int
    next_attempt_at: datetime | None
    last_error: str | None
    updated_at: datetime


class ReplayRequest(BaseModel):
    consumer: str = Field(max_length=80)
    event_id: uuid.UUID


class SubscriptionCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    url: str = Field(min_length=8, max_length=500)
    event_types: list[str] = Field(min_length=1)

    @field_validator("event_types")
    @classmethod
    def known_types(cls, value: list[str]) -> list[str]:
        unknown = [t for t in value if t != "*" and t not in EVENT_TYPES]
        if unknown:
            raise ValueError(f"Unknown event types: {', '.join(unknown)}")
        return sorted(set(value))


class SubscriptionUpdate(BaseModel):
    status: Literal["active", "disabled"]


class SubscriptionOut(BaseModel):
    id: uuid.UUID
    name: str
    url: str
    event_types: list[str]
    status: str
    last_delivery_at: datetime | None
    last_delivery_status: str | None
    created_at: datetime
    secret: str | None = None  # only in the response that creates it


def _sub_out(sub: WebhookSubscription, secret: str | None = None) -> SubscriptionOut:
    return SubscriptionOut(
        id=sub.id,
        name=sub.name,
        url=sub.url,
        event_types=list(sub.event_types),
        status=sub.status,
        last_delivery_at=sub.last_delivery_at,
        last_delivery_status=sub.last_delivery_status,
        created_at=sub.created_at,
        secret=secret,
    )


# --- event log and health ------------------------------------------------------------------


@router.get("/types")
async def event_types(_: Viewer) -> dict[str, int]:
    """Every event type with its current schema version."""
    return {name: version for name, (version, _schema) in EVENT_TYPES.items()}


@router.get("", response_model=list[EventOut])
async def list_events(
    session: Session,
    user: Viewer,
    type: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[DomainEvent]:
    query = select(DomainEvent).where(DomainEvent.organization_id == user.organization_id)
    if type:
        query = query.where(DomainEvent.type == type)
    query = query.order_by(DomainEvent.occurred_at.desc(), DomainEvent.seq.desc()).limit(limit)
    return list((await session.scalars(query)).all())


@router.get("/status", response_model=PipelineStatus)
async def pipeline_status(
    session: Session, user: Viewer, redis: RedisDep, settings: SettingsDep
) -> PipelineStatus:
    org = user.organization_id
    unpublished, oldest = (
        await session.execute(
            select(func.count(), func.min(DomainEvent.occurred_at)).where(
                DomainEvent.organization_id == org, DomainEvent.published_at.is_(None)
            )
        )
    ).one()
    counts = dict(
        (
            await session.execute(
                select(EventConsumption.status, func.count())
                .where(EventConsumption.organization_id == org)
                .group_by(EventConsumption.status)
            )
        ).all()
    )
    groups: list[GroupStatus] = []
    stream_length: int | None = None
    redis_state: Literal["ok", "error"] = "ok"
    try:  # stream figures are global (all organizations): they describe the pipeline itself
        stream_length = await redis.xlen(settings.event_stream_key)
        info = {g["name"]: g for g in await redis.xinfo_groups(settings.event_stream_key)}
        for name in GROUPS:
            g = info.get(name, {})
            groups.append(
                GroupStatus(name=name, pending=int(g.get("pending", 0)), lag=g.get("lag"))
            )
    except RedisError as exc:
        redis_state = "error"
        logger.warning("event status: redis unavailable", extra={"error": str(exc)})
    return PipelineStatus(
        unpublished=unpublished,
        oldest_unpublished_seconds=(datetime.now(UTC) - oldest).total_seconds() if oldest else None,
        retrying=counts.get("retrying", 0),
        dead=counts.get("dead", 0),
        redis=redis_state,
        stream_length=stream_length,
        groups=groups,
    )


@router.get("/stats", response_model=list[DailyCount])
async def daily_counts(
    session: Session, user: Viewer, days: Annotated[int, Query(ge=1, le=90)] = 7
) -> list[DailyCount]:
    since = datetime.now(UTC).date() - timedelta(days=days - 1)
    rows = await session.scalars(
        select(EventDailyCount)
        .where(
            EventDailyCount.organization_id == user.organization_id, EventDailyCount.day >= since
        )
        .order_by(EventDailyCount.day, EventDailyCount.type)
    )
    return [DailyCount(day=r.day, type=r.type, count=r.count) for r in rows]


# --- dead letters ---------------------------------------------------------------------------


async def _labels(session: AsyncSession, org: uuid.UUID) -> dict[str, str]:
    subs = await session.scalars(
        select(WebhookSubscription).where(WebhookSubscription.organization_id == org)
    )
    return {
        "stats": "Activity statistics",
        **{f"webhook:{s.id}": f"Webhook: {s.name}" for s in subs},
    }


@router.get("/failures", response_model=list[ConsumptionOut])
async def list_failures(
    session: Session,
    user: Viewer,
    status_: Annotated[Literal["dead", "retrying"] | None, Query(alias="status")] = None,
) -> list[ConsumptionOut]:
    statuses = [status_] if status_ else ["dead", "retrying"]
    rows = (
        await session.execute(
            select(EventConsumption, DomainEvent.type)
            .join(DomainEvent, DomainEvent.id == EventConsumption.event_id)
            .where(
                EventConsumption.organization_id == user.organization_id,
                EventConsumption.status.in_(statuses),
            )
            .order_by(EventConsumption.updated_at.desc())
            .limit(200)
        )
    ).all()
    labels = await _labels(session, user.organization_id)
    return [
        ConsumptionOut(
            consumer=c.consumer,
            consumer_label=labels.get(c.consumer, c.consumer),
            event_id=c.event_id,
            event_type=event_type,
            status=c.status,
            attempts=c.attempts,
            next_attempt_at=c.next_attempt_at,
            last_error=c.last_error,
            updated_at=c.updated_at,
        )
        for c, event_type in rows
    ]


@router.post("/failures/replay", status_code=status.HTTP_202_ACCEPTED)
async def replay(
    body: ReplayRequest, session: Session, user: Admin, request: Request
) -> dict[str, str]:
    """Send a dead-lettered event to its consumer again (after fixing the cause)."""
    row = await session.scalar(
        select(EventConsumption)
        .where(
            EventConsumption.consumer == body.consumer,
            EventConsumption.event_id == body.event_id,
            EventConsumption.organization_id == user.organization_id,
        )
        .with_for_update()
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    if row.status != "dead":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Only dead letters can be replayed (this one is {row.status}).",
        )
    row.status, row.attempts, row.next_attempt_at = "retrying", 0, datetime.now(UTC)
    audit.record(
        session,
        action="event.replayed",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=request,
        target_type="event",
        target_id=body.event_id,
        details={"consumer": body.consumer, "last_error": row.last_error},
    )
    await session.commit()
    return {"status": "scheduled"}


# --- webhook subscriptions ----------------------------------------------------------------------


async def _get_sub(session: AsyncSession, sub_id: uuid.UUID, user: User) -> WebhookSubscription:
    sub = await session.get(WebhookSubscription, sub_id)
    if sub is None or sub.organization_id != user.organization_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return sub


@router.get("/subscriptions", response_model=list[SubscriptionOut])
async def list_subscriptions(session: Session, user: Viewer) -> list[SubscriptionOut]:
    subs = await session.scalars(
        select(WebhookSubscription)
        .where(WebhookSubscription.organization_id == user.organization_id)
        .order_by(WebhookSubscription.created_at)
    )
    return [_sub_out(s) for s in subs]


@router.post("/subscriptions", response_model=SubscriptionOut, status_code=status.HTTP_201_CREATED)
async def create_subscription(
    body: SubscriptionCreate,
    session: Session,
    user: Admin,
    box: Box,
    settings: SettingsDep,
    request: Request,
) -> SubscriptionOut:
    try:
        url = check_base_url(body.url, settings.integration_allowed_hosts)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    secret = secrets.token_urlsafe(32)
    sub = WebhookSubscription(
        organization_id=user.organization_id,
        name=body.name.strip(),
        url=url,
        event_types=body.event_types,
        secret_encrypted=box.encrypt({"secret": secret}),
        status="active",
        created_by=user.id,
    )
    session.add(sub)
    await session.flush()
    audit.record(
        session,
        action="event.subscription_created",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=request,
        target_type="webhook_subscription",
        target_id=sub.id,
        details={"url": url, "event_types": body.event_types},
    )
    await session.commit()
    await session.refresh(sub)
    return _sub_out(sub, secret=secret)  # shown once


@router.patch("/subscriptions/{sub_id}", response_model=SubscriptionOut)
async def update_subscription(
    sub_id: uuid.UUID, body: SubscriptionUpdate, session: Session, user: Admin, request: Request
) -> SubscriptionOut:
    sub = await _get_sub(session, sub_id, user)
    sub.status = body.status
    audit.record(
        session,
        action="event.subscription_updated",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=request,
        target_type="webhook_subscription",
        target_id=sub.id,
        details={"status": body.status},
    )
    await session.commit()
    await session.refresh(sub)
    return _sub_out(sub)


@router.delete("/subscriptions/{sub_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_subscription(
    sub_id: uuid.UUID, session: Session, user: Admin, request: Request
) -> Response:
    sub = await _get_sub(session, sub_id, user)
    audit.record(
        session,
        action="event.subscription_deleted",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=request,
        target_type="webhook_subscription",
        target_id=sub.id,
        details={"url": sub.url},
    )
    await session.delete(sub)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
