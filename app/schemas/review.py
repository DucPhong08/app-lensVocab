from __future__ import annotations

import uuid

from pydantic import BaseModel, Field

from app.schemas.flashcard import CardItemBase


class ReviewCardResponse(CardItemBase):
    pass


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
