"""Phase 10 part 2: email verification, password reset and change, MFA (TOTP + recovery
codes, organization enforcement) and OIDC single sign-on against the mock identity
provider (real PKCE, state, nonce and RS256 ID tokens)."""

import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import select, update

from app.core.mailer import MemoryMailer
from app.main import create_app
from app.mock_services import main as mock
from app.modules.audit.models import AuditLog
from app.modules.auth import totp
from app.modules.auth.models import AccountToken, User
from tests.conftest import (
    API,
    PASSWORD,
    TEST_REDIS_URL,
    Account,
    add_user,
    bearer,
    make_settings,
    register_org,
)

NEW_PASSWORD = "Brand-New-Passphrase-42"
ISSUER = "http://mock-services/oidc"


@dataclass
class Env:
    client: httpx.AsyncClient
    app: FastAPI

    @property
    def mail(self) -> MemoryMailer:
        return self.app.state.mailer

    def link_token(self, to: str, path: str) -> str:
        mail = next(m for m in reversed(self.mail.sent) if m.to == to and path in m.text)
        return re.search(rf"{path}\?token=([\w-]+)", mail.text).group(1)


async def _env(client_factory, tmp_path, **overrides) -> AsyncIterator[Env]:
    app = create_app(make_settings(storage_dir=str(tmp_path / "u"), **overrides))
    async for client in client_factory(app):
        app.state.sso_transport = httpx.ASGITransport(app=mock.app)
        yield Env(client, app)


@pytest.fixture
async def env(client_factory, tmp_path) -> AsyncIterator[Env]:
    async for e in _env(client_factory, tmp_path):
        yield e


def _session(env: Env):
    return env.app.state.db.session_factory()


async def _verify(env: Env, email: str) -> None:
    token = env.link_token(email, "/verify-email")
    assert (
        await env.client.post(f"{API}/auth/verify-email", json={"token": token})
    ).status_code == 204


# --- email verification --------------------------------------------------------------------


async def test_registration_sends_a_single_use_verification_link(env: Env):
    admin = await register_org(env.client)
    [mail] = env.mail.sent
    assert mail.to == "admin@acme.com" and "http://localhost:5173/verify-email?token=" in mail.text
    me = (await env.client.get(f"{API}/auth/me", headers=bearer(admin.token))).json()
    assert me["account"]["email_verified"] is False

    token = env.link_token("admin@acme.com", "/verify-email")
    assert (
        await env.client.post(f"{API}/auth/verify-email", json={"token": token})
    ).status_code == 204
    again = await env.client.post(f"{API}/auth/verify-email", json={"token": token})
    assert again.status_code == 400 and "invalid or has expired" in again.json()["detail"]
    me = (await env.client.get(f"{API}/auth/me", headers=bearer(admin.token))).json()
    assert me["account"]["email_verified"] is True


async def test_a_new_link_replaces_the_old_one_and_users_added_by_admins_get_one(env: Env):
    admin = await register_org(env.client)
    first = env.link_token(admin.email, "/verify-email")
    resend = await env.client.post(f"{API}/auth/verify-email/resend", headers=bearer(admin.token))
    assert resend.json() == {"status": "sent"}
    assert (
        await env.client.post(f"{API}/auth/verify-email", json={"token": first})
    ).status_code == 400
    await _verify(env, admin.email)

    await add_user(env.client, admin, "bob@acme.com")
    assert any(m.to == "bob@acme.com" and "/verify-email" in m.text for m in env.mail.sent)


async def test_verification_can_be_required_before_sign_in(client_factory, tmp_path):
    async for env in _env(client_factory, tmp_path, require_email_verification=True):
        await register_org(env.client)
        body = {"email": "admin@acme.com", "password": PASSWORD}
        response = await env.client.post(f"{API}/auth/login", json=body)
        assert response.status_code == 403 and "verify your email" in response.json()["detail"]
        # A wrong password still gets the generic answer (no hint that the account exists).
        wrong = await env.client.post(f"{API}/auth/login", json=body | {"password": "x" * 14})
        assert wrong.status_code == 401
        await _verify(env, "admin@acme.com")
        assert (await env.client.post(f"{API}/auth/login", json=body)).status_code == 200


# --- password reset and change -------------------------------------------------------------


async def test_password_reset_flow(env: Env):
    await register_org(env.client)
    env.mail.sent.clear()
    unknown = await env.client.post(
        f"{API}/auth/password/forgot", json={"email": "nobody@acme.com"}
    )
    known = await env.client.post(f"{API}/auth/password/forgot", json={"email": "admin@acme.com"})
    assert unknown.status_code == known.status_code == 202
    assert unknown.json() == known.json()  # the same answer either way
    assert [m.to for m in env.mail.sent] == ["admin@acme.com"]
    token = env.link_token("admin@acme.com", "/reset-password")

    same = await env.client.post(
        f"{API}/auth/password/reset", json={"token": token, "password": PASSWORD}
    )
    assert same.status_code == 400 and "haven't used" in same.json()["detail"]
    # A refused attempt doesn't burn the link.
    reset = await env.client.post(
        f"{API}/auth/password/reset", json={"token": token, "password": NEW_PASSWORD}
    )
    assert reset.status_code == 204
    # The old session was signed out everywhere, and the user is told.
    assert (await env.client.post(f"{API}/auth/refresh")).status_code == 401
    assert env.mail.sent[-1].subject == "Your NexusAI password was changed"
    old = await env.client.post(
        f"{API}/auth/login", json={"email": "admin@acme.com", "password": PASSWORD}
    )
    assert old.status_code == 401
    new = await env.client.post(
        f"{API}/auth/login", json={"email": "admin@acme.com", "password": NEW_PASSWORD}
    )
    assert new.status_code == 200
    reused = await env.client.post(
        f"{API}/auth/password/reset", json={"token": token, "password": "Another-Passphrase-77"}
    )
    assert reused.status_code == 400


async def test_expired_reset_links_and_stored_hashes(env: Env):
    await register_org(env.client)
    await env.client.post(f"{API}/auth/password/forgot", json={"email": "admin@acme.com"})
    token = env.link_token("admin@acme.com", "/reset-password")
    session = _session(env)
    stored = (await session.scalars(select(AccountToken.token_hash))).all()
    assert token not in stored  # only hashes are stored
    await session.execute(
        update(AccountToken).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await session.commit()
    await session.close()
    expired = await env.client.post(
        f"{API}/auth/password/reset", json={"token": token, "password": NEW_PASSWORD}
    )
    assert expired.status_code == 400


async def test_change_password_needs_the_current_one(env: Env):
    admin = await register_org(env.client)
    url = f"{API}/auth/password/change"
    wrong = await env.client.post(
        url,
        headers=bearer(admin.token),
        json={"current_password": "not-the-password", "new_password": NEW_PASSWORD},
    )
    assert wrong.status_code == 400
    ok = await env.client.post(
        url,
        headers=bearer(admin.token),
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
    )
    assert ok.status_code == 204
    # This browser keeps a fresh session; the password works.
    assert (await env.client.post(f"{API}/auth/refresh")).status_code == 200


# --- MFA -----------------------------------------------------------------------------------


def test_totp_matches_the_rfc_6238_test_vector():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # base32 of "12345678901234567890"
    assert totp.code_at(secret, now=59) == "287082"
    assert totp.code_at(secret, now=1111111109) == "081804"
    assert totp.verify(secret, "287082", now=59 + 30) == 1  # previous step allowed (drift)
    assert totp.verify(secret, "287082", now=59 + 90) is None
    assert totp.verify(secret, "287082", now=59, after_step=1) is None  # replay refused


async def _enable_mfa(env: Env, account: Account) -> tuple[str, list[str]]:
    setup = await env.client.post(f"{API}/auth/mfa/setup", headers=bearer(account.token))
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]
    assert setup.json()["otpauth_uri"].startswith("otpauth://totp/NexusAI%3A")
    wrong = await env.client.post(
        f"{API}/auth/mfa/enable", headers=bearer(account.token), json={"code": "000000"}
    )
    assert wrong.status_code == 400
    enabled = await env.client.post(
        f"{API}/auth/mfa/enable",
        headers=bearer(account.token),
        json={"code": totp.code_at(secret, time.time() - 30)},
    )
    assert enabled.status_code == 200, enabled.text
    return secret, enabled.json()["recovery_codes"]


async def _password_step(env: Env, email: str) -> str:
    response = await env.client.post(
        f"{API}/auth/login", json={"email": email, "password": PASSWORD}
    )
    body = response.json()
    assert response.status_code == 200 and body["mfa_required"] is True
    assert body["access_token"] is None and "set-cookie" not in response.headers
    return body["mfa_token"]


async def test_mfa_sign_in_with_codes_and_recovery_codes(env: Env):
    admin = await register_org(env.client)
    secret, codes = await _enable_mfa(env, admin)
    assert len(codes) == 10 and len(set(codes)) == 10

    challenge = await _password_step(env, admin.email)
    url = f"{API}/auth/login/mfa"
    bad = await env.client.post(url, json={"mfa_token": challenge, "code": "123456"})
    assert bad.status_code == 401
    code = totp.code_at(secret)
    ok = await env.client.post(url, json={"mfa_token": challenge, "code": code})
    assert ok.status_code == 200 and ok.json()["access_token"]
    replay = await env.client.post(url, json={"mfa_token": challenge, "code": code})
    assert replay.status_code == 401  # a code works once

    challenge = await _password_step(env, admin.email)
    recovered = await env.client.post(url, json={"mfa_token": challenge, "recovery_code": codes[0]})
    assert recovered.status_code == 200
    again = await env.client.post(url, json={"mfa_token": challenge, "recovery_code": codes[0]})
    assert again.status_code == 401
    status = (await env.client.get(f"{API}/auth/mfa", headers=bearer(admin.token))).json()
    assert status == {
        "enabled": True,
        "required_by_organization": False,
        "recovery_codes_remaining": 9,
    }

    forged = await env.client.post(
        url, json={"mfa_token": admin.token, "code": totp.code_at(secret)}
    )
    assert forged.status_code == 401  # an access token is not an MFA challenge

    session = _session(env)
    user = await session.scalar(select(User).where(User.email == admin.email))
    assert secret not in user.mfa_secret_encrypted  # encrypted at rest
    actions = set((await session.scalars(select(AuditLog.action))).all())
    await session.close()
    assert {"auth.mfa_enabled", "auth.mfa_failed", "auth.mfa_recovery_code_used"} <= actions


async def test_turning_mfa_off_needs_password_and_code(env: Env):
    admin = await register_org(env.client)
    secret, _ = await _enable_mfa(env, admin)
    url = f"{API}/auth/mfa/disable"
    no_code = await env.client.post(
        url, headers=bearer(admin.token), json={"password": PASSWORD, "code": "000000"}
    )
    assert no_code.status_code == 400
    ok = await env.client.post(
        url, headers=bearer(admin.token), json={"password": PASSWORD, "code": totp.code_at(secret)}
    )
    assert ok.status_code == 204
    assert env.mail.sent[-1].subject == "Two-factor authentication was turned off"
    login = await env.client.post(
        f"{API}/auth/login", json={"email": admin.email, "password": PASSWORD}
    )
    assert login.json()["access_token"]


async def test_organization_can_require_mfa(env: Env):
    admin = await register_org(env.client)
    employee = await add_user(env.client, admin, "bob@acme.com")
    url = f"{API}/organizations/current/security"
    early = await env.client.patch(url, headers=bearer(admin.token), json={"require_mfa": True})
    assert early.status_code == 409  # the admin must not lock themselves out
    await _enable_mfa(env, admin)
    assert (
        await env.client.patch(url, headers=bearer(admin.token), json={"require_mfa": True})
    ).status_code == 200

    blocked = await env.client.get(f"{API}/documents", headers=bearer(employee.token))
    assert blocked.status_code == 403 and blocked.headers["x-nexus-action"] == "mfa-setup"
    me = (await env.client.get(f"{API}/auth/me", headers=bearer(employee.token))).json()
    assert me["account"]["mfa_setup_required"] is True
    await _enable_mfa(env, employee)
    assert (
        await env.client.get(f"{API}/documents", headers=bearer(employee.token))
    ).status_code == 200
    off = await env.client.post(
        f"{API}/auth/mfa/disable",
        headers=bearer(employee.token),
        json={"password": PASSWORD, "code": "123456"},
    )
    assert off.status_code == 409


async def test_mfa_guessing_is_rate_limited(client_factory, tmp_path):
    redis = Redis.from_url(TEST_REDIS_URL)
    await redis.flushdb()
    await redis.aclose()
    async for env in _env(
        client_factory, tmp_path, rate_limit_enabled=True, mfa_failures_per_user=3
    ):
        admin = await register_org(env.client)
        secret, _ = await _enable_mfa(env, admin)
        challenge = await _password_step(env, admin.email)
        url = f"{API}/auth/login/mfa"
        for _ in range(3):
            assert (
                await env.client.post(url, json={"mfa_token": challenge, "code": "000000"})
            ).status_code == 401
        locked = await env.client.post(
            url, json={"mfa_token": challenge, "code": totp.code_at(secret)}
        )
        assert locked.status_code == 429  # even the right code waits


# --- single sign-on ------------------------------------------------------------------------


async def _configure_sso(env: Env, admin: Account, **overrides) -> httpx.Response:
    body = {
        "issuer": ISSUER,
        "client_id": mock.OIDC_CLIENT_ID,
        "client_secret": mock.OIDC_CLIENT_SECRET,
        "email_domains": ["acme.com"],
    } | overrides
    return await env.client.put(
        f"{API}/organizations/current/sso", headers=bearer(admin.token), json=body
    )


async def _sso_sign_in(env: Env, email: str, slug: str = "acme-corp") -> httpx.Response:
    """Browser steps: start -> identity provider -> callback (returns the callback response)."""
    start = await env.client.get(f"{API}/auth/sso/{slug}/start", params={"login_hint": email})
    assert start.status_code == 302, start.text
    authorize = urlsplit(start.headers["location"])
    params = {k: v[0] for k, v in parse_qs(authorize.query).items()}
    assert params["code_challenge_method"] == "S256" and params["nonce"] and params["state"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mock.app), base_url="http://mock-services"
    ) as idp:
        approved = await idp.get(authorize.path, params=params)
    assert approved.status_code == 302, approved.text
    back = urlsplit(approved.headers["location"])
    assert back.path == "/api/v1/auth/sso/callback"
    return await env.client.get(f"{API}/auth/sso/callback?{back.query}")


async def test_sso_signs_in_and_provisions_users(env: Env):
    admin = await register_org(env.client)
    unverified = await _configure_sso(env, admin)
    assert unverified.status_code == 422  # domain claim needs a verified admin
    await _verify(env, admin.email)
    configured = await _configure_sso(env, admin)
    assert configured.status_code == 200, configured.text
    out = configured.json()
    assert "client_secret" not in out and out["login_url"].endswith("/auth/sso/acme-corp/start")
    lookup = (await env.client.get(f"{API}/auth/sso/lookup", params={"email": "x@ACME.com"})).json()
    assert lookup == {"sso": True, "organization": "acme-corp"}

    callback = await _sso_sign_in(env, "carol.jones@acme.com")
    assert callback.status_code == 303
    assert callback.headers["location"] == "http://localhost:5173/sso/complete"
    refreshed = await env.client.post(f"{API}/auth/refresh")
    assert refreshed.status_code == 200
    me = (
        await env.client.get(f"{API}/auth/me", headers=bearer(refreshed.json()["access_token"]))
    ).json()
    assert me["user"]["email"] == "carol.jones@acme.com" and me["user"]["role"] == "employee"
    assert me["user"]["organization_id"] == admin.organization_id
    assert me["account"] == {
        "email_verified": True,
        "mfa_enabled": False,
        "mfa_setup_required": False,
        "sso_only": True,
    }
    # No password exists for this account.
    login = await env.client.post(
        f"{API}/auth/login", json={"email": "carol.jones@acme.com", "password": PASSWORD}
    )
    assert login.status_code == 401


async def test_sso_refuses_bad_states_domains_and_other_tenants(env: Env):
    admin = await register_org(env.client)
    await register_org(env.client, "Globex", "admin@globex.com")
    await _verify(env, admin.email)
    await _configure_sso(env, admin)

    start = await env.client.get(
        f"{API}/auth/sso/acme-corp/start", params={"login_hint": "a@acme.com"}
    )
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    forged = await env.client.get(
        f"{API}/auth/sso/callback", params={"code": "x", "state": "forged"}
    )
    assert "sso_error=" in forged.headers["location"] and "expired" in forged.headers["location"]
    bad_code = await env.client.get(
        f"{API}/auth/sso/callback", params={"code": "bad", "state": state}
    )
    assert "didn" in bad_code.headers["location"]  # "The identity provider didn't accept..."
    replay = await env.client.get(
        f"{API}/auth/sso/callback", params={"code": "bad", "state": state}
    )
    assert "expired" in replay.headers["location"]  # state is single use

    for email, reason in (
        ("mallory@evil.com", "domain"),
        ("unverified.user@acme.com", "confirm"),
    ):
        callback = await _sso_sign_in(env, email)
        assert (
            "sso_error=" in callback.headers["location"] and reason in callback.headers["location"]
        )

    # An existing account in another organization is never signed in through Acme's IdP.
    async with _session(env) as session:
        await session.execute(
            update(User).where(User.email == "admin@globex.com").values(email="ops@acme.com")
        )
        await session.commit()
    callback = await _sso_sign_in(env, "ops@acme.com")
    assert "another%20organization" in callback.headers["location"]

    no_sso = await env.client.get(f"{API}/auth/sso/globex/start")
    assert "isn" in no_sso.headers["location"]


async def test_enforced_sso_turns_off_passwords_except_for_admins(env: Env):
    admin = await register_org(env.client)
    await add_user(env.client, admin, "bob@acme.com")
    await _verify(env, admin.email)
    assert (
        await _configure_sso(env, admin, enforce_sso=True, auto_provision=False)
    ).status_code == 200

    bob = await env.client.post(
        f"{API}/auth/login", json={"email": "bob@acme.com", "password": PASSWORD}
    )
    assert bob.status_code == 403 and "single sign-on" in bob.json()["detail"]
    boss = await env.client.post(
        f"{API}/auth/login", json={"email": admin.email, "password": PASSWORD}
    )
    assert boss.status_code == 200  # break-glass account

    env.mail.sent.clear()
    await env.client.post(f"{API}/auth/password/forgot", json={"email": "bob@acme.com"})
    [notice] = env.mail.sent
    assert "single sign-on" in notice.text and "token=" not in notice.text

    assert (await _sso_sign_in(env, "bob@acme.com")).headers["location"].endswith("/sso/complete")
    stranger = await _sso_sign_in(env, "new.person@acme.com")
    assert "invite" in stranger.headers["location"]  # auto-provisioning is off


async def test_sso_settings_are_validated(env: Env):
    admin = await register_org(env.client)
    employee = await add_user(env.client, admin, "bob@acme.com")
    await _verify(env, admin.email)
    not_allowed = await _configure_sso(env, admin, issuer="https://idp.attacker.example/oidc")
    assert (
        not_allowed.status_code == 422 and "NEXUS_SSO_ALLOWED_HOSTS" in not_allowed.json()["detail"]
    )
    other_domain = await _configure_sso(env, admin, email_domains=["globex.com"])
    assert other_domain.status_code == 422
    missing_secret = await _configure_sso(env, admin, client_secret=None)
    assert missing_secret.status_code == 422
    forbidden = await _configure_sso(env, employee)
    assert forbidden.status_code == 403
    assert (await _configure_sso(env, admin)).status_code == 200
    # Updating without a secret keeps the stored one.
    assert (await _configure_sso(env, admin, client_secret=None, enforce_sso=True)).json()[
        "enforce_sso"
    ] is True
    url = f"{API}/organizations/current/sso"
    assert (await env.client.delete(url, headers=bearer(admin.token))).status_code == 204
    assert (await env.client.get(url, headers=bearer(admin.token))).json() is None


# --- SMTP sender ---------------------------------------------------------------------------


async def test_smtp_mailer_sends_through_a_real_smtp_conversation():
    """A tiny SMTP server (asyncio) records the conversation; nothing leaves the machine."""
    import asyncio

    from app.core.mailer import Mail, SmtpMailer

    received: list[bytes] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"220 test ESMTP\r\n")
        data_mode = False
        while line := await reader.readline():
            if data_mode:
                if line == b".\r\n":
                    data_mode = False
                    writer.write(b"250 queued\r\n")
                else:
                    received.append(line)
                continue
            command = line[:4].upper()
            if command in (b"EHLO", b"HELO"):
                writer.write(b"250 test\r\n")
            elif command == b"DATA":
                data_mode = True
                writer.write(b"354 go ahead\r\n")
            elif command == b"QUIT":
                writer.write(b"221 bye\r\n")
                await writer.drain()
                break
            else:
                writer.write(b"250 ok\r\n")
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    settings = make_settings(
        mail_backend="smtp", smtp_host="127.0.0.1", smtp_port=port, smtp_password=""
    )
    ok = await SmtpMailer(settings).send(Mail("a@acme.com", "Hello", "Link: https://x/verify"))
    server.close()
    await server.wait_closed()
    text = b"".join(received).decode()
    assert ok and "Subject: Hello" in text and "To: a@acme.com" in text and "verify" in text

    down = make_settings(
        mail_backend="smtp", smtp_host="127.0.0.1", smtp_port=1, smtp_timeout_seconds=1
    )
    assert (
        await SmtpMailer(down).send(Mail("a@acme.com", "Hello", "x")) is False
    )  # logged, never raised
