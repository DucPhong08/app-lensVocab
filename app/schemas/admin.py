from __future__ import annotations

from pydantic import BaseModel, Field

from app.schemas.review import DailyCount
from app.schemas.user import NonNullPatchModel


class UpdateSystemSettingRequest(NonNullPatchModel):
    free_daily_quota: int | None = Field(None, ge=1, le=1000)
    premium_daily_quota: int | None = Field(None, ge=1, le=10000)
    free_daily_review_cap: int | None = Field(None, ge=1, le=500)
    premium_daily_review_cap: int | None = Field(None, ge=1, le=10000)
    vision_confidence_threshold: float | None = Field(None, ge=0.1, le=1.0)
    semantic_similarity_threshold: float | None = Field(None, ge=0.5, le=1.0)
    maintenance_mode: bool | None = None
    max_detected_objects: int | None = Field(None, ge=1, le=10)


class AdminStatsResponse(BaseModel):
    total_users: int
    plus_users: int
    new_users: int = Field(description="Accounts created in the last 7 days, today included.")
    saved_cards: int
    reviews_by_day: list[DailyCount] = Field(
        description="Reviews of the last 7 UTC days, oldest first."
    )
