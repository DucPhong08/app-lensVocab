from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException

from app.dependencies.auth import get_current_user
from app.models.user import User
from app.schemas.review import ReviewCardResponse, SubmitReviewRequest, SubmitReviewResponse
from app.services.review_service import (
    FlashcardNotFoundError,
    ReviewConflictError,
    fetch_today_queue,
    submit_review,
)

router = APIRouter()


@router.get(
    "/review/today",
    response_model=list[ReviewCardResponse],
    summary="Get today's due review queue capped by goal and tier",
)
async def get_today_review_queue(
    current_user: User = Depends(get_current_user),
) -> list[ReviewCardResponse]:
    return await fetch_today_queue(current_user)


@router.post(
    "/review/{user_flashcard_id}",
    response_model=SubmitReviewResponse,
    summary="Submit an SM-2 review rating for a flashcard",
)
async def submit_card_review(
    user_flashcard_id: uuid.UUID,
    body: SubmitReviewRequest,
    current_user: User = Depends(get_current_user),
) -> SubmitReviewResponse:
    try:
        return await submit_review(current_user.id, user_flashcard_id, body.quality, body.review_id)
    except ReviewConflictError as exc:
        raise HTTPException(status_code=409, detail="REVIEW_ID_CONFLICT") from exc
    except FlashcardNotFoundError as exc:
        raise HTTPException(status_code=404, detail="FLASHCARD_NOT_FOUND") from exc
