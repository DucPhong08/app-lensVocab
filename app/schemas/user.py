from __future__ import annotations

from pydantic import BaseModel, Field, StrictBool, field_validator

from app.models.user import AccountTier, UserPreferences
from app.schemas.vision import ScanSettings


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
