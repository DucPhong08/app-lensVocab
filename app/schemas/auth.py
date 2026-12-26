from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import AliasChoices, BaseModel, Field, StringConstraints, field_validator

from app.models.user import AccountTier, UserPreferences
from app.schemas.user import EMAIL_PATTERN, PreferenceLimits
from app.schemas.vision import ScanSettings

_EMAIL_PATTERN = EMAIL_PATTERN
Username = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        to_lower=True,
        min_length=3,
        max_length=30,
        pattern=r"^[a-z0-9][a-z0-9_.]{2,29}$",
    ),
]
LoginIdentity = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=1, max_length=254)
]


class RegisterRequest(BaseModel):
    username: Username
    password: str = Field(min_length=6, max_length=72, repr=False)
    email: str | None = Field(None, max_length=254, pattern=_EMAIL_PATTERN)
    display_name: str | None = Field(None, max_length=100)

    @field_validator("username", mode="before")
    @classmethod
    def normalize_username(cls, value):
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value):
        return (value.strip().lower() or None) if isinstance(value, str) else value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Mật khẩu không được vượt quá 72 byte UTF-8")
        return value


class LoginRequest(BaseModel):
    username: LoginIdentity = Field(validation_alias=AliasChoices("username", "email"))
    password: str = Field(max_length=256, repr=False)


class GoogleLoginRequest(BaseModel):
    id_token: str = Field(min_length=1, max_length=8192, repr=False)


class ForgotPasswordRequest(BaseModel):
    email: str = Field(max_length=254, pattern=_EMAIL_PATTERN)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value):
        return value.strip().lower() if isinstance(value, str) else value


class ForgotPasswordResponse(BaseModel):
    message: str = "PASSWORD_RESET_OTP_SENT"
    expires_in: int
    demo_otp: str | None = Field(None, repr=False)


class ResetPasswordRequest(BaseModel):
    email: str = Field(max_length=254, pattern=_EMAIL_PATTERN)
    otp: str = Field(pattern=r"^\d{6}$", repr=False)
    new_password: str = Field(min_length=6, max_length=72, repr=False)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value):
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("otp", mode="before")
    @classmethod
    def normalize_otp(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must not exceed 72 UTF-8 bytes")
        return value


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class GoogleTokenResponse(TokenResponse):
    is_new_user: bool


class UserMeResponse(BaseModel):
    id: uuid.UUID
    username: str | None = None
    email: str | None = None
    display_name: str | None
    avatar_url: str | None = None
    google_linked: bool = False
    account_tier: AccountTier
    plus_trial_started_at: datetime | None = None
    plus_trial_expires_at: datetime | None = None
    plus_trial_eligible: bool = False
    daily_quota_left: int
    is_active: bool
    is_admin: bool = False
    preferences: UserPreferences = Field(default_factory=UserPreferences)
    scan_settings: ScanSettings | None = None
    preference_limits: PreferenceLimits | None = None
