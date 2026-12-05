"""Single sign-on with OpenID Connect (authorization code flow + PKCE).

Security checks, in order:
- The issuer host must be on NEXUS_SSO_ALLOWED_HOSTS (no SSRF through a configured URL),
  and the discovery document must name the same issuer.
- `state` (CSRF) is random, single use and expires; it is kept in Redis with the PKCE
  verifier and the `nonce`, never in the browser.
- The ID token signature is checked against the provider's JWKS, with the algorithm
  pinned to RS256/ES256, and `iss`, `aud`, `exp`, `iat` and `nonce` are verified.
- The email must be verified by the provider and in one of the connection's domains.
- An existing account in another organization is never signed in (no cross-tenant
  takeover). New accounts are created only if the connection allows it.
"""

import base64
import hashlib
import json
import logging
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.crypto import SecretBox
from app.modules.audit import service as audit
from app.modules.auth.models import Organization, SsoConnection, User
from app.modules.auth.roles import Role

logger = logging.getLogger("nexusai.sso")

STATE_PREFIX = "nexus:sso:state:"
ID_TOKEN_ALGORITHMS = ["RS256", "ES256"]
DISCOVERY_TTL = 600


class SsoError(Exception):
    """Message is safe to show to the user."""


@dataclass(frozen=True)
class ProviderConfig:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str


_discovery_cache: dict[str, tuple[float, ProviderConfig]] = {}


def check_issuer(issuer: str, allowed_hosts: list[str]) -> str:
    parts = urlsplit(issuer.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SsoError("The issuer must be an http(s) URL")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise SsoError("The issuer URL can't contain credentials, a query or a fragment")
    host = parts.hostname.lower()
    if not any(host == h or (h.startswith(".") and host.endswith(h)) for h in allowed_hosts):
        raise SsoError(
            f"Host '{host}' is not allowed. Ask an administrator to add it to "
            "NEXUS_SSO_ALLOWED_HOSTS."
        )
    return issuer.strip().rstrip("/")


def _same_host(url: str, issuer: str) -> bool:
    return urlsplit(url).hostname == urlsplit(issuer).hostname


async def discover(
    issuer: str, settings: Settings, transport: httpx.AsyncBaseTransport | None = None
) -> ProviderConfig:
    issuer = check_issuer(issuer, settings.sso_allowed_hosts)
    cached = _discovery_cache.get(issuer)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    try:
        async with httpx.AsyncClient(
            timeout=settings.sso_timeout_seconds, transport=transport, follow_redirects=False
        ) as client:
            response = await client.get(f"{issuer}/.well-known/openid-configuration")
            response.raise_for_status()
            doc = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise SsoError("Couldn't read the identity provider's configuration") from exc
    try:
        config = ProviderConfig(
            issuer=str(doc["issuer"]).rstrip("/"),
            authorization_endpoint=str(doc["authorization_endpoint"]),
            token_endpoint=str(doc["token_endpoint"]),
            jwks_uri=str(doc["jwks_uri"]),
        )
    except (KeyError, TypeError) as exc:
        raise SsoError("The identity provider's configuration is incomplete") from exc
    if config.issuer != issuer:
        raise SsoError("The identity provider reports a different issuer")
    # Server-to-server calls stay on the issuer's (allowlisted) host.
    if not (_same_host(config.token_endpoint, issuer) and _same_host(config.jwks_uri, issuer)):
        raise SsoError("The identity provider's endpoints must be on the issuer's host")
    _discovery_cache[issuer] = (time.monotonic() + DISCOVERY_TTL, config)
    return config


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    return verifier, challenge


def redirect_uri(settings: Settings) -> str:
    return f"{settings.public_api_url.rstrip('/')}{settings.api_prefix}/auth/sso/callback"


async def connection_for_org(
    session: AsyncSession, organization_id: uuid.UUID
) -> SsoConnection | None:
    return await session.scalar(
        select(SsoConnection).where(SsoConnection.organization_id == organization_id)
    )


async def sso_required(session: AsyncSession, user: User) -> bool:
    """Password sign-in is off for this user (org admins keep it as a break-glass account)."""
    if user.organization_id is None or user.role == Role.ORG_ADMIN.value:
        return False
    connection = await connection_for_org(session, user.organization_id)
    return bool(connection and connection.enabled and connection.enforce_sso)


async def lookup(session: AsyncSession, email: str) -> Organization | None:
    domain = email.rsplit("@", 1)[-1].lower()
    rows = await session.execute(
        select(Organization, SsoConnection)
        .join(SsoConnection, SsoConnection.organization_id == Organization.id)
        .where(SsoConnection.enabled.is_(True), Organization.is_active.is_(True))
    )
    for org, connection in rows.tuples():
        if domain in connection.email_domains:
            return org
    return None


async def start(
    session: AsyncSession,
    redis: Redis,
    *,
    organization_slug: str,
    login_hint: str | None,
    settings: Settings,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    org = await session.scalar(select(Organization).where(Organization.slug == organization_slug))
    connection = await connection_for_org(session, org.id) if org else None
    if org is None or not org.is_active or connection is None or not connection.enabled:
        raise SsoError("Single sign-on isn't set up for this organization")
    provider = await discover(connection.issuer, settings, transport)
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier, challenge = _pkce_pair()
    try:
        await redis.set(
            STATE_PREFIX + state,
            json.dumps({"org": str(org.id), "nonce": nonce, "verifier": verifier}),
            ex=settings.sso_state_minutes * 60,
        )
    except (RedisError, OSError) as exc:
        raise SsoError("Single sign-on is temporarily unavailable") from exc
    params = {
        "response_type": "code",
        "client_id": connection.client_id,
        "redirect_uri": redirect_uri(settings),
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if login_hint:
        params["login_hint"] = login_hint
    return f"{provider.authorization_endpoint}?{urlencode(params)}"


async def _take_state(redis: Redis, state: str) -> dict[str, str]:
    try:
        raw = await redis.getdel(STATE_PREFIX + state)
    except (RedisError, OSError) as exc:
        raise SsoError("Single sign-on is temporarily unavailable") from exc
    if not raw:
        raise SsoError("This sign-in link expired or was already used. Please try again.")
    return json.loads(raw)


async def _id_token_claims(
    provider: ProviderConfig,
    connection: SsoConnection,
    *,
    code: str,
    verifier: str,
    nonce: str,
    settings: Settings,
    transport: httpx.AsyncBaseTransport | None,
) -> dict[str, Any]:
    secret = SecretBox(settings.encryption_key.get_secret_value()).decrypt(
        connection.client_secret_encrypted
    )["client_secret"]
    try:
        async with httpx.AsyncClient(
            timeout=settings.sso_timeout_seconds, transport=transport, follow_redirects=False
        ) as client:
            token_response = await client.post(
                provider.token_endpoint,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri(settings),
                    "client_id": connection.client_id,
                    "client_secret": secret,
                    "code_verifier": verifier,
                },
            )
            token_response.raise_for_status()
            id_token = token_response.json()["id_token"]
            jwks_response = await client.get(provider.jwks_uri)
            jwks_response.raise_for_status()
            jwks = jwt.PyJWKSet.from_dict(jwks_response.json())
    except (httpx.HTTPError, ValueError, KeyError, jwt.PyJWKSetError) as exc:
        logger.warning("sso token exchange failed", extra={"error": type(exc).__name__})
        raise SsoError("The identity provider didn't accept the sign-in") from exc

    try:
        kid = jwt.get_unverified_header(id_token).get("kid")
        key = next((k for k in jwks.keys if k.key_id == kid), None)
        if key is None:
            raise SsoError("The sign-in token is signed with an unknown key")
        claims = jwt.decode(
            id_token,
            key=key.key,
            algorithms=ID_TOKEN_ALGORITHMS,  # pinned: never "none" or HS*
            audience=connection.client_id,
            issuer=provider.issuer,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            leeway=30,
        )
    except jwt.PyJWTError as exc:
        raise SsoError("The sign-in token is invalid") from exc
    if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
        raise SsoError("The sign-in token doesn't belong to this sign-in")
    return claims


async def complete(
    session: AsyncSession,
    redis: Redis,
    *,
    code: str,
    state: str,
    settings: Settings,
    request: Request,
    transport: httpx.AsyncBaseTransport | None = None,
) -> User:
    saved = await _take_state(redis, state)
    org = await session.get(Organization, uuid.UUID(saved["org"]))
    connection = await connection_for_org(session, org.id) if org else None
    if org is None or not org.is_active or connection is None or not connection.enabled:
        raise SsoError("Single sign-on isn't set up for this organization")
    provider = await discover(connection.issuer, settings, transport)
    claims = await _id_token_claims(
        provider,
        connection,
        code=code,
        verifier=saved["verifier"],
        nonce=saved["nonce"],
        settings=settings,
        transport=transport,
    )

    email = str(claims.get("email", "")).strip().lower()
    if not email or claims.get("email_verified") is not True:
        raise SsoError("Your identity provider didn't confirm your email address")
    if email.rsplit("@", 1)[-1] not in connection.email_domains:
        raise SsoError("Your email domain isn't allowed for this organization")

    user = await session.scalar(select(User).where(User.email == email))
    if user is not None and user.organization_id != org.id:
        audit.record(
            session,
            action="auth.sso_login_refused",
            organization_id=org.id,
            actor_id=None,
            request=request,
            details={"reason": "account_in_other_organization"},
        )
        await session.commit()
        raise SsoError("This email already belongs to another organization")
    if user is None:
        if not connection.auto_provision:
            raise SsoError("You don't have an account yet. Ask your administrator to invite you.")
        user = User(
            organization_id=org.id,
            email=email,
            full_name=str(claims.get("name") or email.split("@")[0])[:120],
            password_hash=None,
            role=connection.default_role,
            email_verified_at=datetime.now(UTC),
        )
        session.add(user)
        await session.flush()
        audit.record(
            session,
            action="user.provisioned_by_sso",
            organization_id=org.id,
            actor_id=user.id,
            request=request,
            target_type="user",
            target_id=user.id,
            details={"email": email, "role": user.role},
        )
    if not user.is_active:
        raise SsoError("Your account is deactivated")
    user.last_login_at = datetime.now(UTC)
    user.email_verified_at = user.email_verified_at or datetime.now(UTC)
    audit.record(
        session,
        action="auth.sso_login",
        organization_id=org.id,
        actor_id=user.id,
        request=request,
        details={"issuer": provider.issuer},
    )
    return user


async def verified_admin_domains(session: AsyncSession, organization_id: uuid.UUID) -> set[str]:
    """Domains an org may claim: those of its own verified org admins.

    A light form of domain ownership: you can't route another company's emails to your
    identity provider unless one of your verified admins uses that domain.
    """
    emails = await session.scalars(
        select(User.email).where(
            User.organization_id == organization_id,
            User.role == Role.ORG_ADMIN.value,
            User.email_verified_at.is_not(None),
            User.is_active.is_(True),
        )
    )
    return {e.rsplit("@", 1)[-1] for e in emails}


async def domain_taken(
    session: AsyncSession, domains: list[str], organization_id: uuid.UUID
) -> str | None:
    rows = await session.scalars(
        select(SsoConnection).where(SsoConnection.organization_id != organization_id)
    )
    for other in rows:
        for domain in domains:
            if domain in other.email_domains:
                return domain
    return None
