import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.modules.auth.roles import Role

PASSWORD_MIN = 12
PASSWORD_MAX = 128


def _normalise_email(value: str) -> str:
    return value.strip().lower()


class _PasswordMixin(BaseModel):
    email: EmailStr
    password: str = Field(min_length=PASSWORD_MIN, max_length=PASSWORD_MAX)

    @field_validator("email")
    @classmethod
    def lower_email(cls, value: str) -> str:
        return _normalise_email(value)

    @model_validator(mode="after")
    def password_not_email(self):
        local_part = self.email.split("@")[0]
        lowered = self.password.lower()
        # Only meaningful for real names: a 1-3 letter local part would match almost anything.
        if lowered == self.email or (len(local_part) >= 4 and local_part in lowered):
            raise ValueError("Password must not contain your email address")
        return self


class RegisterRequest(_PasswordMixin):
    organization_name: str = Field(min_length=2, max_length=120)
    full_name: str = Field(min_length=1, max_length=120)


class LoginRequest(BaseModel):
    email: EmailStr
    # No length rules here: a login must never reveal password policy details.
    password: str = Field(max_length=PASSWORD_MAX)

    @field_validator("email")
    @classmethod
    def lower_email(cls, value: str) -> str:
        return _normalise_email(value)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class LoginResponse(BaseModel):
    """Either tokens, or (when MFA is on) a short-lived challenge for /auth/login/mfa."""

    access_token: str | None = None
    token_type: str = "bearer"
    expires_in: int | None = None
    mfa_required: bool = False
    mfa_token: str | None = None


class MfaLoginRequest(BaseModel):
    mfa_token: str = Field(max_length=2000)
    code: str | None = Field(default=None, max_length=10)
    recovery_code: str | None = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def one_factor(self):
        if bool(self.code) == bool(self.recovery_code):
            raise ValueError("Send either a code or a recovery code")
        return self


class TokenRequest(BaseModel):
    token: str = Field(min_length=10, max_length=200)


class ForgotPasswordRequest(BaseModel):
    email: EmailStr

    @field_validator("email")
    @classmethod
    def lower_email(cls, value: str) -> str:
        return _normalise_email(value)


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    password: str = Field(min_length=PASSWORD_MIN, max_length=PASSWORD_MAX)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(max_length=PASSWORD_MAX)
    new_password: str = Field(min_length=PASSWORD_MIN, max_length=PASSWORD_MAX)


class MfaSetupResponse(BaseModel):
    secret: str
    otpauth_uri: str


class MfaCodeRequest(BaseModel):
    code: str = Field(min_length=6, max_length=10)


class MfaDisableRequest(BaseModel):
    password: str = Field(max_length=PASSWORD_MAX)
    code: str = Field(min_length=6, max_length=10)


class PasswordConfirm(BaseModel):
    password: str = Field(max_length=PASSWORD_MAX)


class RecoveryCodesResponse(BaseModel):
    recovery_codes: list[str]


class MfaStatus(BaseModel):
    enabled: bool
    required_by_organization: bool
    recovery_codes_remaining: int


class OrganizationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    slug: str
    is_active: bool
    require_mfa: bool = False
    created_at: datetime


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID | None
    email: str
    full_name: str
    role: Role
    is_active: bool
    last_login_at: datetime | None
    created_at: datetime


class AccountState(BaseModel):
    email_verified: bool
    mfa_enabled: bool
    mfa_setup_required: bool
    # Signed up through SSO: no NexusAI password, so password and MFA settings don't apply.
    sso_only: bool


class MeResponse(BaseModel):
    user: UserOut
    organization: OrganizationOut | None
    account: AccountState


class UserCreate(_PasswordMixin):
    full_name: str = Field(min_length=1, max_length=120)
    role: Role = Role.EMPLOYEE

    @field_validator("role")
    @classmethod
    def org_role_only(cls, value: Role) -> Role:
        if value == Role.SUPER_ADMIN:
            raise ValueError("super_admin cannot be assigned through the API")
        return value


class UserUpdate(BaseModel):
    full_name: str | None = Field(default=None, min_length=1, max_length=120)
    role: Role | None = None
    is_active: bool | None = None

    @field_validator("role")
    @classmethod
    def org_role_only(cls, value: Role | None) -> Role | None:
        if value == Role.SUPER_ADMIN:
            raise ValueError("super_admin cannot be assigned through the API")
        return value
