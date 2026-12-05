import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session
from app.core.crypto import SecretBox
from app.modules.audit import service as audit
from app.modules.auth import sso
from app.modules.auth.deps import require_org_member, require_roles
from app.modules.auth.models import Organization, SsoConnection, User
from app.modules.auth.roles import Role
from app.modules.auth.schemas import OrganizationOut

router = APIRouter(tags=["organizations"])
Session = Annotated[AsyncSession, Depends(get_session)]


@router.get("/organizations/current", response_model=OrganizationOut)
async def current_organization(
    caller: Annotated[User, Depends(require_org_member())], session: Session
) -> Organization:
    return await session.get(Organization, caller.organization_id)


@router.get("/admin/organizations", response_model=list[OrganizationOut])
async def list_all_organizations(
    _: Annotated[User, Depends(require_roles(Role.SUPER_ADMIN))], session: Session
) -> list[Organization]:
    """Platform-wide view, only for the super admin who operates NexusAI itself."""
    return list(await session.scalars(select(Organization).order_by(Organization.created_at)))


# --- security settings (Phase 10) ---------------------------------------------------------


OrgAdmin = Annotated[User, Depends(require_roles(Role.ORG_ADMIN))]
_DOMAIN = re.compile(r"^(?=.{3,253}$)([a-z0-9-]{1,63}\.)+[a-z]{2,63}$")


class SecuritySettings(BaseModel):
    require_mfa: bool


@router.patch("/organizations/current/security", response_model=OrganizationOut)
async def update_security(
    body: SecuritySettings, caller: OrgAdmin, session: Session, request: Request
) -> Organization:
    org = await session.get(Organization, caller.organization_id)
    assert org is not None
    if body.require_mfa and caller.mfa_enabled_at is None and caller.password_hash is not None:
        # Otherwise the admin would lock themselves out of everything but MFA setup.
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Turn on two-factor for your own account first"
        )
    org.require_mfa = body.require_mfa
    audit.record(
        session,
        action="organization.security_updated",
        organization_id=org.id,
        actor_id=caller.id,
        request=request,
        target_type="organization",
        target_id=org.id,
        details={"require_mfa": body.require_mfa},
    )
    await session.commit()
    await session.refresh(org)
    return org


class SsoConnectionIn(BaseModel):
    issuer: str = Field(min_length=8, max_length=500)
    client_id: str = Field(min_length=1, max_length=255)
    # Leave out on update to keep the stored secret.
    client_secret: str | None = Field(default=None, min_length=1, max_length=500)
    email_domains: list[str] = Field(min_length=1, max_length=20)
    enabled: bool = True
    enforce_sso: bool = False
    auto_provision: bool = True
    default_role: Literal["employee", "manager"] = "employee"

    @field_validator("email_domains")
    @classmethod
    def clean_domains(cls, value: list[str]) -> list[str]:
        cleaned = sorted({d.strip().lower().lstrip("@") for d in value if d.strip()})
        for domain in cleaned:
            if not _DOMAIN.match(domain):
                raise ValueError(f"'{domain}' is not a valid domain")
        if not cleaned:
            raise ValueError("Add at least one email domain")
        return cleaned


class SsoConnectionOut(BaseModel):
    id: uuid.UUID
    issuer: str
    client_id: str
    email_domains: list[str]
    enabled: bool
    enforce_sso: bool
    auto_provision: bool
    default_role: str
    redirect_uri: str
    login_url: str
    updated_at: datetime


def _sso_out(connection: SsoConnection, org: Organization, settings) -> SsoConnectionOut:
    return SsoConnectionOut(
        id=connection.id,
        issuer=connection.issuer,
        client_id=connection.client_id,
        email_domains=connection.email_domains,
        enabled=connection.enabled,
        enforce_sso=connection.enforce_sso,
        auto_provision=connection.auto_provision,
        default_role=connection.default_role,
        redirect_uri=sso.redirect_uri(settings),
        login_url=f"{settings.public_api_url.rstrip('/')}{settings.api_prefix}/auth/sso/{org.slug}/start",
        updated_at=connection.updated_at,
    )


@router.get("/organizations/current/sso", response_model=SsoConnectionOut | None)
async def get_sso(caller: OrgAdmin, session: Session, request: Request) -> SsoConnectionOut | None:
    connection = await sso.connection_for_org(session, caller.organization_id)
    org = await session.get(Organization, caller.organization_id)
    return _sso_out(connection, org, request.app.state.settings) if connection else None


@router.put("/organizations/current/sso", response_model=SsoConnectionOut)
async def put_sso(
    body: SsoConnectionIn, caller: OrgAdmin, session: Session, request: Request
) -> SsoConnectionOut:
    settings = request.app.state.settings
    org = await session.get(Organization, caller.organization_id)
    assert org is not None
    allowed = await sso.verified_admin_domains(session, org.id)
    unclaimed = [d for d in body.email_domains if d not in allowed]
    if unclaimed:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Only domains of your organization's verified admins can be used: "
            f"{', '.join(unclaimed)} isn't one of them",
        )
    if taken := await sso.domain_taken(session, body.email_domains, org.id):
        raise HTTPException(status.HTTP_409_CONFLICT, f"{taken} is used by another organization")
    try:
        # Proves the issuer is allowed, reachable and a real OIDC provider before saving.
        await sso.discover(body.issuer, settings, request.app.state.sso_transport)
    except sso.SsoError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None

    connection = await sso.connection_for_org(session, org.id)
    if connection is None and not body.client_secret:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The client secret is required")
    if connection is None:
        connection = SsoConnection(organization_id=org.id)
        session.add(connection)
    if body.client_secret:
        box = SecretBox(settings.encryption_key.get_secret_value())
        connection.client_secret_encrypted = box.encrypt({"client_secret": body.client_secret})
    connection.issuer = body.issuer.strip().rstrip("/")
    connection.client_id = body.client_id.strip()
    connection.email_domains = body.email_domains
    connection.enabled = body.enabled
    connection.enforce_sso = body.enforce_sso
    connection.auto_provision = body.auto_provision
    connection.default_role = body.default_role
    await session.flush()
    audit.record(
        session,
        action="organization.sso_updated",
        organization_id=org.id,
        actor_id=caller.id,
        request=request,
        target_type="sso_connection",
        target_id=connection.id,
        details={
            "issuer": connection.issuer,
            "domains": connection.email_domains,
            "enforce_sso": connection.enforce_sso,
            "secret_changed": bool(body.client_secret),
        },
    )
    await session.commit()
    await session.refresh(connection)
    return _sso_out(connection, org, settings)


@router.delete("/organizations/current/sso", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sso(caller: OrgAdmin, session: Session, request: Request) -> Response:
    connection = await sso.connection_for_org(session, caller.organization_id)
    if connection is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    await session.delete(connection)
    audit.record(
        session,
        action="organization.sso_deleted",
        organization_id=caller.organization_id,
        actor_id=caller.id,
        request=request,
        target_type="sso_connection",
        target_id=connection.id,
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
