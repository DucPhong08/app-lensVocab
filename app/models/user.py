from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from enum import StrEnum

from beanie import Document
from pydantic import BaseModel, Field
from pymongo import IndexModel


class AccountTier(StrEnum):
    FREE = "FREE"
    PREMIUM = "PREMIUM"


class UserPreferences(BaseModel):
    preferred_voice_id: str = "Joanna"
    voice_speed: float = 1.0
    daily_review_goal: int = 15
    animations_enabled: bool = True
    sound_effects_enabled: bool = True
    target_language: str = "vi"
    max_detected_objects: int = Field(default=5, ge=1, le=10)


class User(Document):
    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    username: str | None = None
    email: str | None = None
    hashed_password: str | None = Field(default=None, repr=False)
    google_sub: str | None = Field(default=None, repr=False)
    display_name: str | None = None
    avatar_key: str | None = Field(default=None, repr=False)
    account_tier: AccountTier = AccountTier.FREE
    plus_trial_started_at: datetime | None = None
    plus_trial_expires_at: datetime | None = None
    preferences: UserPreferences = Field(default_factory=UserPreferences)
    daily_quota_left: int = 10
    quota_reset_date: date | None = None
    is_admin: bool = False
    is_active: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    class Settings:
        name = "users"
        indexes = [
            IndexModel(
                field,
                unique=True,
                name=f"{field}_unique_present",
                partialFilterExpression={field: {"$type": "string"}},
            )
            for field in ("email", "username", "google_sub")
        ]
