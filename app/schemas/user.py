from __future__ import annotations

from pydantic import BaseModel, Field, StrictBool, field_validator

from app.models.user import AccountTier, UserPreferences
from app.schemas.vision import ScanSettings

EMAIL_PATTERN = r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$"


class NonNullPatchModel(BaseModel):
    @field_validator("*", mode="before")
    @classmethod
    def reject_null(cls, value):
        if value is None:
            raise ValueError("Field cannot be null")
        return value


class UpdatePreferencesRequest(NonNullPatchModel):
    preferred_voice_id: str | None = None
    voice_speed: float | None = None
    daily_review_goal: int | None = Field(None, ge=1, le=100)
    animations_enabled: StrictBool | None = None
    sound_effects_enabled: StrictBool | None = None
    target_language: str | None = None
    max_detected_objects: int | None = Field(None, ge=1, le=10)


class AvatarResponse(BaseModel):
    avatar_url: str | None = None


class PreferenceLimits(BaseModel):
    allowed_voices: list[str]
    allowed_speeds: list[float]
    allow_neural_voice: bool
    max_daily_review_goal: int
    effective_daily_review_goal: int


class UserPreferencesResponse(PreferenceLimits):
    preferences: UserPreferences
    account_tier: AccountTier
    scan_settings: ScanSettings | None = None


class UpdateProfileRequest(BaseModel):
    # Null is allowed here: sending null clears the display name or the recovery email.
    display_name: str | None = Field(None, max_length=100)
    email: str | None = Field(None, max_length=254, pattern=EMAIL_PATTERN)

    @field_validator("display_name", mode="before")
    @classmethod
    def normalize_display_name(cls, value):
        return (value.strip() or None) if isinstance(value, str) else value

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value):
        return (value.strip().lower() or None) if isinstance(value, str) else value
