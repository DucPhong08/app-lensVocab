from __future__ import annotations

import datetime as dt
import uuid

from pydantic import BaseModel, Field

from app.schemas.flashcard import CardItemBase


class ReviewCardResponse(CardItemBase):
    pass


class DailyCount(BaseModel):
    date: dt.date
    count: int


class MemoryLevels(BaseModel):
    new: int = Field(0, description="Never recalled, or forgotten at the last review.")
    learning: int = Field(0, description="Recalled 1 or 2 times in a row.")
    mastered: int = Field(0, description="Recalled at least 3 times in a row.")


class ReviewSummaryResponse(BaseModel):
    schedule: list[DailyCount] = Field(
        description="Cards due on each of the next 7 UTC days, starting tomorrow."
    )
    upcoming: list[ReviewCardResponse]
    memory: MemoryLevels


class SubmitReviewRequest(BaseModel):
    model_config = {"json_schema_extra": {"example": {"quality": 4}}}

    review_id: uuid.UUID | None = None
    quality: int = Field(
        ...,
        ge=0,
        le=5,
        description="SM-2 recall rating from 0 (complete blackout) to 5 (instant recall).",
        examples=[4],
    )


class SubmitReviewResponse(BaseModel):
    user_flashcard_id: uuid.UUID
    interval_after: int
    repetitions_after: int
    efactor_after: float
    next_review_date: str
    message: str
