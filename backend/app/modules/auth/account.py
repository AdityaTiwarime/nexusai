"""Account security: email verification, password reset and change, MFA.

Emailed tokens are random (256 bits), single-use, purpose-bound and short-lived; only
their SHA-256 hash is stored. Issuing a new token of a purpose invalidates the older
ones, so only the latest link works.

MFA is TOTP. The secret is encrypted at rest; a code can't be reused (the last accepted
time step is stored); 10 one-time recovery codes are shown once and stored as hashes.
"""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.crypto import SecretBox
from app.core.mailer import Mail, Mailer, send_in_background
from app.modules.audit import service as audit
from app.modules.auth import totp
from app.modules.auth.models import AccountToken, MfaRecoveryCode, User
from app.modules.auth.security import hash_password_async, verify_password_async
from app.modules.auth.service import AuthError, revoke_all_for_user

VERIFY_EMAIL = "verify_email"
RESET_PASSWORD = "reset_password"
RECOVERY_CODES = 10


class TokenError(Exception):
    """The link is invalid, used or expired. One message for all three."""


class MfaError(Exception):
    pass


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _box(settings: Settings) -> SecretBox:
    return SecretBox(settings.encryption_key.get_secret_value())


# --- emailed tokens -----------------------------------------------------------------------


async def create_token(session: AsyncSession, user: User, purpose: str, lifetime: timedelta) -> str:
    now = datetime.now(UTC)
    await session.execute(
        update(AccountToken)
        .where(
            AccountToken.user_id == user.id,
            AccountToken.purpose == purpose,
            AccountToken.used_at.is_(None),
        )
        .values(used_at=now)
    )
    raw = secrets.token_urlsafe(32)
    session.add(
        AccountToken(
            user_id=user.id, purpose=purpose, token_hash=_hash(raw), expires_at=now + lifetime
        )
    )
    return raw


async def consume_token(session: AsyncSession, raw: str, purpose: str) -> User:
    token = await session.scalar(
        select(AccountToken)
        .where(AccountToken.token_hash == _hash(raw), AccountToken.purpose == purpose)
        .with_for_update()
    )
    now = datetime.now(UTC)
    if token is None or token.used_at is not None or token.expires_at <= now:
        raise TokenError("This link is invalid or has expired. Please request a new one.")
    user = await session.get(User, token.user_id)
    if user is None or not user.is_active:
        raise TokenError("This link is invalid or has expired. Please request a new one.")
    token.used_at = now
    return user


def _link(settings: Settings, path: str, token: str) -> str:
    return f"{settings.public_app_url.rstrip('/')}{path}?token={token}"


async def send_verification(
    session: AsyncSession, user: User, *, settings: Settings, mailer: Mailer
) -> None:
    raw = await create_token(
        session, user, VERIFY_EMAIL, timedelta(hours=settings.verify_email_token_hours)
    )
    await session.commit()  # the link must work before the email arrives
    await mailer.send(
        Mail(
            to=user.email,
            subject="Verify your NexusAI email address",
            text=(
                f"Hi {user.full_name},\n\nConfirm your email address by opening this link:\n"
                f"{_link(settings, '/verify-email', raw)}\n\n"
                f"The link works once and expires in {settings.verify_email_token_hours} hours. "
                "If you didn't create an account, ignore this email."
            ),
        )
    )


async def verify_email(session: AsyncSession, raw: str, *, request: Request) -> User:
    user = await consume_token(session, raw, VERIFY_EMAIL)
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)
        audit.record(
            session,
            action="auth.email_verified",
            organization_id=user.organization_id,
            actor_id=user.id,
            request=request,
        )
    await session.commit()
    return user


async def request_password_reset(
    session: AsyncSession, email: str, *, settings: Settings, mailer: Mailer, request: Request
) -> None:
    """Sends a link if the account can use a password. Says nothing either way."""
    user = await session.scalar(select(User).where(User.email == email))
    if user is None or not user.is_active:
        return
    from app.modules.auth.sso import sso_required  # local import: sso imports this module

    if await sso_required(session, user):
        send_in_background(
            mailer,
            Mail(
                to=user.email,
                subject="NexusAI password reset",
                text=(
                    "Someone asked to reset your NexusAI password. Your organization signs in "
                    "with single sign-on, so there is no NexusAI password to reset: use "
                    "'Sign in with SSO' on the login page."
                ),
            ),
        )
        return
    raw = await create_token(
        session, user, RESET_PASSWORD, timedelta(minutes=settings.password_reset_token_minutes)
    )
    audit.record(
        session,
        action="auth.password_reset_requested",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=request,
    )
    await session.commit()
    send_in_background(
        mailer,
        Mail(
            to=user.email,
            subject="Reset your NexusAI password",
            text=(
                f"Hi {user.full_name},\n\nOpen this link to choose a new password:\n"
                f"{_link(settings, '/reset-password', raw)}\n\n"
                f"It works once and expires in {settings.password_reset_token_minutes} minutes. "
                "If you didn't ask for this, ignore this email; your password stays the same."
            ),
        ),
    )


async def _password_changed(
    session: AsyncSession, user: User, *, mailer: Mailer, request: Request, action: str
) -> None:
    # Every session ends: whoever knew the old password (or holds a token) is signed out.
    await revoke_all_for_user(session, user.id)
    audit.record(
        session,
        action=action,
        organization_id=user.organization_id,
        actor_id=user.id,
        request=request,
    )
    await session.commit()
    await mailer.send(
        Mail(
            to=user.email,
            subject="Your NexusAI password was changed",
            text=(
                "Your NexusAI password was just changed and all your sessions were signed out. "
                "If this wasn't you, reset your password now and tell your administrator."
            ),
        )
    )


async def reset_password(
    session: AsyncSession, raw: str, new_password: str, *, mailer: Mailer, request: Request
) -> User:
    user = await consume_token(session, raw, RESET_PASSWORD)
    await _check_password(user, new_password)
    user.password_hash = await hash_password_async(new_password)
    # Opening the emailed link proves the address works.
    user.email_verified_at = user.email_verified_at or datetime.now(UTC)
    await _password_changed(
        session, user, mailer=mailer, request=request, action="auth.password_reset"
    )
    return user


async def change_password(
    session: AsyncSession,
    user: User,
    current: str,
    new_password: str,
    *,
    mailer: Mailer,
    request: Request,
) -> None:
    if not await verify_password_async(user.password_hash, current):
        raise AuthError("Current password is incorrect")
    await _check_password(user, new_password)
    user.password_hash = await hash_password_async(new_password)
    await _password_changed(
        session, user, mailer=mailer, request=request, action="auth.password_changed"
    )


async def _check_password(user: User, password: str) -> None:
    local = user.email.split("@")[0]
    lowered = password.lower()
    if lowered == user.email or (len(local) >= 4 and local in lowered):
        raise AuthError("Password must not contain your email address")
    if user.password_hash and await verify_password_async(user.password_hash, password):
        raise AuthError("Choose a password you haven't used for this account")


# --- MFA ----------------------------------------------------------------------------------


def _recovery_hash(code: str) -> str:
    return _hash(code.strip().replace("-", "").replace(" ", "").lower())


async def begin_mfa_setup(
    session: AsyncSession, user: User, *, settings: Settings
) -> tuple[str, str]:
    if user.mfa_enabled_at is not None:
        raise MfaError("Two-factor authentication is already on")
    secret = totp.new_secret()
    user.mfa_secret_encrypted = _box(settings).encrypt({"secret": secret})
    await session.commit()
    uri = totp.provisioning_uri(secret, account=user.email, issuer=settings.mfa_issuer)
    return secret, uri


def _secret(user: User, settings: Settings) -> str:
    if not user.mfa_secret_encrypted:
        raise MfaError("Start two-factor setup first")
    return _box(settings).decrypt(user.mfa_secret_encrypted)["secret"]


async def enable_mfa(
    session: AsyncSession,
    user: User,
    code: str,
    *,
    settings: Settings,
    mailer: Mailer,
    request: Request,
) -> list[str]:
    if user.mfa_enabled_at is not None:
        raise MfaError("Two-factor authentication is already on")
    step = totp.verify(_secret(user, settings), code)
    if step is None:
        raise MfaError("That code didn't match. Check the time on your phone and try again.")
    user.mfa_enabled_at = datetime.now(UTC)
    user.mfa_last_step = step
    codes = await _new_recovery_codes(session, user.id)
    audit.record(
        session,
        action="auth.mfa_enabled",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=request,
    )
    await session.commit()
    await mailer.send(
        Mail(
            to=user.email,
            subject="Two-factor authentication is on",
            text="Two-factor authentication was turned on for your NexusAI account.",
        )
    )
    return codes


async def _new_recovery_codes(session: AsyncSession, user_id: uuid.UUID) -> list[str]:
    await session.execute(
        MfaRecoveryCode.__table__.delete().where(MfaRecoveryCode.user_id == user_id)
    )
    codes = []
    for _ in range(RECOVERY_CODES):
        raw = secrets.token_hex(5)  # 40 bits each, single use, behind the password
        codes.append(f"{raw[:5]}-{raw[5:]}")
        session.add(MfaRecoveryCode(user_id=user_id, code_hash=_recovery_hash(raw)))
    return codes


async def check_second_factor(
    session: AsyncSession,
    user: User,
    *,
    code: str | None,
    recovery_code: str | None,
    settings: Settings,
    request: Request,
) -> str:
    """Accept a TOTP code or an unused recovery code. Returns which one was used."""
    if code:
        step = totp.verify(_secret(user, settings), code, after_step=user.mfa_last_step)
        if step is not None:
            user.mfa_last_step = step
            return "totp"
    elif recovery_code:
        row = await session.scalar(
            select(MfaRecoveryCode)
            .where(
                MfaRecoveryCode.user_id == user.id,
                MfaRecoveryCode.code_hash == _recovery_hash(recovery_code),
                MfaRecoveryCode.used_at.is_(None),
            )
            .with_for_update()
        )
        if row is not None:
            row.used_at = datetime.now(UTC)
            audit.record(
                session,
                action="auth.mfa_recovery_code_used",
                organization_id=user.organization_id,
                actor_id=user.id,
                request=request,
            )
            return "recovery_code"
    audit.record(
        session,
        action="auth.mfa_failed",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=request,
    )
    raise MfaError("Invalid code")


async def remaining_recovery_codes(session: AsyncSession, user_id: uuid.UUID) -> int:
    rows = await session.scalars(
        select(MfaRecoveryCode.id).where(
            MfaRecoveryCode.user_id == user_id, MfaRecoveryCode.used_at.is_(None)
        )
    )
    return len(rows.all())


async def regenerate_recovery_codes(
    session: AsyncSession, user: User, *, password: str, request: Request
) -> list[str]:
    if user.mfa_enabled_at is None:
        raise MfaError("Two-factor authentication is off")
    if not await verify_password_async(user.password_hash, password):
        raise AuthError("Password is incorrect")
    codes = await _new_recovery_codes(session, user.id)
    audit.record(
        session,
        action="auth.mfa_recovery_codes_regenerated",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=request,
    )
    await session.commit()
    return codes


async def disable_mfa(
    session: AsyncSession,
    user: User,
    *,
    password: str,
    code: str,
    settings: Settings,
    mailer: Mailer,
    request: Request,
) -> None:
    if user.mfa_enabled_at is None:
        raise MfaError("Two-factor authentication is off")
    if not await verify_password_async(user.password_hash, password):
        raise AuthError("Password is incorrect")
    await check_second_factor(
        session, user, code=code, recovery_code=None, settings=settings, request=request
    )
    user.mfa_enabled_at = None
    user.mfa_secret_encrypted = None
    user.mfa_last_step = None
    await session.execute(
        MfaRecoveryCode.__table__.delete().where(MfaRecoveryCode.user_id == user.id)
    )
    audit.record(
        session,
        action="auth.mfa_disabled",
        organization_id=user.organization_id,
        actor_id=user.id,
        request=request,
    )
    await session.commit()
    await mailer.send(
        Mail(
            to=user.email,
            subject="Two-factor authentication was turned off",
            text=(
                "Two-factor authentication was turned off for your NexusAI account. "
                "If this wasn't you, reset your password and tell your administrator."
            ),
        )
    )
