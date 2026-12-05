"""Auth endpoints: register, login (+ MFA step), refresh, logout, me, email verification,
password reset and change, MFA management and OIDC single sign-on.

The access token is returned in the JSON body (the frontend keeps it in memory).
The refresh token is set as an httpOnly, SameSite=Strict cookie scoped to the
auth endpoints, so page scripts can never read it.
"""

from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_rate_limiter, get_session, get_settings_dep
from app.core.config import Settings
from app.core.mailer import Mailer
from app.core.rate_limit import Decision, Limit, RateLimiter
from app.modules.auth import account, service, sso
from app.modules.auth.deps import SetupUser, mfa_setup_required
from app.modules.auth.models import Organization, User
from app.modules.auth.schemas import (
    AccountState,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    LoginRequest,
    LoginResponse,
    MeResponse,
    MfaCodeRequest,
    MfaDisableRequest,
    MfaLoginRequest,
    MfaSetupResponse,
    MfaStatus,
    OrganizationOut,
    PasswordConfirm,
    RecoveryCodesResponse,
    RegisterRequest,
    ResetPasswordRequest,
    TokenRequest,
    TokenResponse,
    UserOut,
)
from app.modules.auth.security import (
    InvalidTokenError,
    create_mfa_challenge,
    decode_mfa_challenge,
)

router = APIRouter(prefix="/auth", tags=["auth"])

Session = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
Limiter = Annotated[RateLimiter, Depends(get_rate_limiter)]


def get_mailer(request: Request) -> Mailer:
    return request.app.state.mailer


MailerDep = Annotated[Mailer, Depends(get_mailer)]


def _limits(settings: Settings) -> dict[str, Limit]:
    return {
        "login_ip": Limit("login_ip", settings.login_rate_limit_per_ip, 60),
        "login_account": Limit("login_fail", settings.login_failures_per_account, 15 * 60),
        "register_ip": Limit("register_ip", settings.register_rate_limit_per_ip, 3600),
        "reset": Limit("password_reset", settings.password_reset_rate_limit, 3600),
        "verify_resend": Limit("verify_resend", 3, 3600),
        "mfa": Limit("mfa_fail", settings.mfa_failures_per_user, 15 * 60),
    }


def _too_many(decision: Decision) -> HTTPException:
    return HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS,
        "Too many attempts. Please wait and try again.",
        headers={"Retry-After": str(decision.retry_after)},
    )


def _client_ip(request: Request) -> str:
    # Behind the bundled nginx, uvicorn's --proxy-headers sets this from X-Forwarded-For
    # (see FORWARDED_ALLOW_IPS in docker-compose.yml).
    return request.client.host if request.client else "unknown"


def _cookie_path(settings: Settings) -> str:
    return f"{settings.api_prefix}/auth"


def _set_refresh_cookie(
    response: Response, tokens: service.IssuedTokens, settings: Settings
) -> None:
    response.set_cookie(
        key=settings.refresh_cookie_name,
        value=tokens.refresh_token,
        max_age=settings.refresh_token_days * 24 * 3600,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
        path=_cookie_path(settings),
    )


def _clear_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        key=settings.refresh_cookie_name,
        path=_cookie_path(settings),
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
    )


def _token_response(tokens: service.IssuedTokens) -> TokenResponse:
    return TokenResponse(access_token=tokens.access_token, expires_in=tokens.expires_in)


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest,
    request: Request,
    response: Response,
    session: Session,
    settings: SettingsDep,
    limiter: Limiter,
    mailer: MailerDep,
) -> TokenResponse:
    """Create a new organization with the caller as its first org admin, and sign in."""
    if not settings.allow_public_signup:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Public sign-up is disabled")
    decision = await limiter.hit(_limits(settings)["register_ip"], _client_ip(request))
    if not decision.allowed:
        raise _too_many(decision)
    try:
        user = await service.register_organization(
            session,
            organization_name=body.organization_name,
            full_name=body.full_name,
            email=body.email,
            password=body.password,
            request=request,
        )
    except service.ConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    tokens = await service.issue_tokens(session, user, settings)
    await session.commit()
    await account.send_verification(session, user, settings=settings, mailer=mailer)
    _set_refresh_cookie(response, tokens, settings)
    return _token_response(tokens)


@router.post("/login", response_model=LoginResponse)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    session: Session,
    settings: SettingsDep,
    limiter: Limiter,
) -> LoginResponse:
    limits = _limits(settings)
    # Per IP: slows down one client trying many accounts.
    decision = await limiter.hit(limits["login_ip"], _client_ip(request))
    if not decision.allowed:
        raise _too_many(decision)
    # Per account: slows down many clients guessing one account's password.
    # Checked before the password, so a locked account can't be probed further.
    decision = await limiter.peek(limits["login_account"], body.email)
    if not decision.allowed:
        raise _too_many(decision)
    try:
        user = await service.authenticate(
            session, email=body.email, password=body.password, request=request
        )
    except service.AuthError as exc:
        await session.commit()  # keep the failed-login audit record
        await limiter.hit(limits["login_account"], body.email)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from None
    # These checks run only after the password was right, so they reveal nothing to a guesser.
    if await sso.sso_required(session, user):
        await session.rollback()
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Your organization signs in with single sign-on. Use 'Sign in with SSO'.",
        )
    if settings.require_email_verification and user.email_verified_at is None:
        await session.rollback()
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Please verify your email address first. Check your inbox for the link.",
        )
    if user.mfa_enabled_at is not None:
        await session.commit()  # keep the audit record of the correct password
        return LoginResponse(mfa_required=True, mfa_token=create_mfa_challenge(user.id, settings))
    tokens = await service.issue_tokens(session, user, settings)
    await session.commit()
    _set_refresh_cookie(response, tokens, settings)
    return LoginResponse(access_token=tokens.access_token, expires_in=tokens.expires_in)


@router.post("/login/mfa", response_model=TokenResponse)
async def login_mfa(
    body: MfaLoginRequest,
    request: Request,
    response: Response,
    session: Session,
    settings: SettingsDep,
    limiter: Limiter,
) -> TokenResponse:
    """Second step of a password sign-in: a code from the authenticator app (or a recovery code)."""
    try:
        user_id = decode_mfa_challenge(body.mfa_token, settings)
    except InvalidTokenError:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "The sign-in expired. Please start again."
        ) from None
    limit = _limits(settings)["mfa"]
    decision = await limiter.peek(limit, str(user_id))
    if not decision.allowed:
        raise _too_many(decision)
    user = await session.get(User, user_id)
    if user is None or not user.is_active or user.mfa_enabled_at is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "The sign-in expired. Please start again."
        )
    try:
        await account.check_second_factor(
            session,
            user,
            code=body.code,
            recovery_code=body.recovery_code,
            settings=settings,
            request=request,
        )
    except account.MfaError as exc:
        await session.commit()  # keep the failure audit record
        await limiter.hit(limit, str(user_id))
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from None
    tokens = await service.issue_tokens(session, user, settings)
    await session.commit()
    _set_refresh_cookie(response, tokens, settings)
    return _token_response(tokens)


@router.post(
    "/refresh",
    response_model=TokenResponse,
    responses={401: {"description": "Refresh token missing, expired, revoked or reused"}},
)
async def refresh(
    request: Request,
    response: Response,
    session: Session,
    settings: SettingsDep,
) -> TokenResponse | JSONResponse:
    raw = request.cookies.get(settings.refresh_cookie_name)
    if not raw:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in")
    try:
        _, tokens = await service.rotate_refresh_token(
            session, raw_token=raw, settings=settings, request=request
        )
    except service.AuthError as exc:
        await session.commit()  # keep reuse-detection revocations and audit records
        # Return (not raise) so the cookie-clearing header is actually sent.
        failure = JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED, content={"detail": str(exc)}
        )
        _clear_refresh_cookie(failure, settings)
        return failure
    await session.commit()
    _set_refresh_cookie(response, tokens, settings)
    return _token_response(tokens)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    response: Response,
    session: Session,
    settings: SettingsDep,
) -> Response:
    await service.logout(
        session, raw_token=request.cookies.get(settings.refresh_cookie_name), request=request
    )
    await session.commit()
    _clear_refresh_cookie(response, settings)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get("/me", response_model=MeResponse)
async def me(user: SetupUser, session: Session) -> MeResponse:
    org = await session.get(Organization, user.organization_id) if user.organization_id else None
    return MeResponse(
        user=UserOut.model_validate(user),
        organization=OrganizationOut.model_validate(org) if org else None,
        account=AccountState(
            email_verified=user.email_verified_at is not None,
            mfa_enabled=user.mfa_enabled_at is not None,
            mfa_setup_required=mfa_setup_required(user, org),
            sso_only=user.password_hash is None,
        ),
    )


# --- email verification and passwords ------------------------------------------------------


@router.post("/verify-email", status_code=status.HTTP_204_NO_CONTENT)
async def verify_email(body: TokenRequest, request: Request, session: Session) -> Response:
    try:
        await account.verify_email(session, body.token, request=request)
    except account.TokenError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/verify-email/resend", status_code=status.HTTP_202_ACCEPTED)
async def resend_verification(
    user: SetupUser, session: Session, settings: SettingsDep, limiter: Limiter, mailer: MailerDep
) -> dict[str, str]:
    if user.email_verified_at is not None:
        return {"status": "already_verified"}
    decision = await limiter.hit(_limits(settings)["verify_resend"], str(user.id))
    if not decision.allowed:
        raise _too_many(decision)
    await account.send_verification(session, user, settings=settings, mailer=mailer)
    return {"status": "sent"}


@router.post("/password/forgot", status_code=status.HTTP_202_ACCEPTED)
async def forgot_password(
    body: ForgotPasswordRequest,
    request: Request,
    session: Session,
    settings: SettingsDep,
    limiter: Limiter,
    mailer: MailerDep,
) -> dict[str, str]:
    """Always the same answer, whether or not the email has an account."""
    limit = _limits(settings)["reset"]
    for subject in (_client_ip(request), body.email):
        decision = await limiter.hit(limit, subject)
        if not decision.allowed:
            raise _too_many(decision)
    await account.request_password_reset(
        session, body.email, settings=settings, mailer=mailer, request=request
    )
    return {"status": "If an account exists for this email, a reset link is on its way."}


@router.post("/password/reset", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(
    body: ResetPasswordRequest, request: Request, session: Session, mailer: MailerDep
) -> Response:
    try:
        await account.reset_password(
            session, body.token, body.password, mailer=mailer, request=request
        )
    except (account.TokenError, service.AuthError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/password/change", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    body: ChangePasswordRequest,
    request: Request,
    response: Response,
    user: SetupUser,
    session: Session,
    settings: SettingsDep,
    mailer: MailerDep,
) -> Response:
    if user.password_hash is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Your account signs in with SSO")
    try:
        await account.change_password(
            session, user, body.current_password, body.new_password, mailer=mailer, request=request
        )
    except service.AuthError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    # Other sessions were signed out; this one continues with a fresh refresh token.
    tokens = await service.issue_tokens(session, user, settings)
    await session.commit()
    _set_refresh_cookie(response, tokens, settings)
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


# --- MFA ------------------------------------------------------------------------------------


@router.get("/mfa", response_model=MfaStatus)
async def mfa_status(user: SetupUser, session: Session) -> MfaStatus:
    org = await session.get(Organization, user.organization_id) if user.organization_id else None
    return MfaStatus(
        enabled=user.mfa_enabled_at is not None,
        required_by_organization=bool(org and org.require_mfa),
        recovery_codes_remaining=await account.remaining_recovery_codes(session, user.id),
    )


def _password_user(user: User) -> None:
    if user.password_hash is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Your account signs in with SSO; two-factor is handled by your identity provider.",
        )


@router.post("/mfa/setup", response_model=MfaSetupResponse)
async def mfa_setup(user: SetupUser, session: Session, settings: SettingsDep) -> MfaSetupResponse:
    _password_user(user)
    try:
        secret, uri = await account.begin_mfa_setup(session, user, settings=settings)
    except account.MfaError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    return MfaSetupResponse(secret=secret, otpauth_uri=uri)


@router.post("/mfa/enable", response_model=RecoveryCodesResponse)
async def mfa_enable(
    body: MfaCodeRequest,
    request: Request,
    user: SetupUser,
    session: Session,
    settings: SettingsDep,
    mailer: MailerDep,
) -> RecoveryCodesResponse:
    _password_user(user)
    try:
        codes = await account.enable_mfa(
            session, user, body.code, settings=settings, mailer=mailer, request=request
        )
    except account.MfaError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return RecoveryCodesResponse(recovery_codes=codes)


@router.post("/mfa/recovery-codes", response_model=RecoveryCodesResponse)
async def mfa_recovery_codes(
    body: PasswordConfirm, request: Request, user: SetupUser, session: Session
) -> RecoveryCodesResponse:
    try:
        codes = await account.regenerate_recovery_codes(
            session, user, password=body.password, request=request
        )
    except (account.MfaError, service.AuthError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return RecoveryCodesResponse(recovery_codes=codes)


@router.post("/mfa/disable", status_code=status.HTTP_204_NO_CONTENT)
async def mfa_disable(
    body: MfaDisableRequest,
    request: Request,
    user: SetupUser,
    session: Session,
    settings: SettingsDep,
    mailer: MailerDep,
) -> Response:
    org = await session.get(Organization, user.organization_id) if user.organization_id else None
    if org is not None and org.require_mfa:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Your organization requires two-factor authentication"
        )
    try:
        await account.disable_mfa(
            session,
            user,
            password=body.password,
            code=body.code,
            settings=settings,
            mailer=mailer,
            request=request,
        )
    except (account.MfaError, service.AuthError) as exc:
        await session.commit()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- single sign-on ---------------------------------------------------------------------------


@router.get("/sso/lookup")
async def sso_lookup(email: Annotated[str, Query(max_length=320)], session: Session) -> dict:
    """Does this email's domain sign in with SSO? Used by the login page."""
    org = await sso.lookup(session, email) if "@" in email else None
    return {"sso": org is not None, "organization": org.slug if org else None}


def _sso_failed(settings: Settings, message: str) -> RedirectResponse:
    return RedirectResponse(
        f"{settings.public_app_url.rstrip('/')}/login?sso_error={quote(message)}",
        status.HTTP_303_SEE_OTHER,
    )


@router.get("/sso/{organization_slug}/start", response_model=None)
async def sso_start(
    organization_slug: str,
    request: Request,
    session: Session,
    settings: SettingsDep,
    login_hint: Annotated[str | None, Query(max_length=320)] = None,
) -> RedirectResponse:
    try:
        url = await sso.start(
            session,
            request.app.state.event_redis,
            organization_slug=organization_slug,
            login_hint=login_hint,
            settings=settings,
            transport=request.app.state.sso_transport,
        )
    except sso.SsoError as exc:
        return _sso_failed(settings, str(exc))
    return RedirectResponse(url, status.HTTP_302_FOUND)


@router.get("/sso/callback", response_model=None)
async def sso_callback(
    request: Request,
    session: Session,
    settings: SettingsDep,
    code: Annotated[str | None, Query(max_length=2000)] = None,
    state: Annotated[str | None, Query(max_length=200)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> RedirectResponse:
    if error or not code or not state:
        return _sso_failed(settings, "Sign-in was cancelled or refused by your identity provider")
    try:
        user = await sso.complete(
            session,
            request.app.state.event_redis,
            code=code,
            state=state,
            settings=settings,
            request=request,
            transport=request.app.state.sso_transport,
        )
    except sso.SsoError as exc:
        await session.rollback()
        return _sso_failed(settings, str(exc))
    tokens = await service.issue_tokens(session, user, settings)
    await session.commit()
    # The app picks up the session through /auth/refresh (the token never appears in a URL).
    redirect = RedirectResponse(
        f"{settings.public_app_url.rstrip('/')}/sso/complete", status.HTTP_303_SEE_OTHER
    )
    _set_refresh_cookie(redirect, tokens, settings)
    return redirect
