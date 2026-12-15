from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pymongo.errors import DuplicateKeyError

from app.database import get_motor_client
from app.models.flashcard import FlashcardStatus, GlobalFlashcard, UserFlashcard
from app.models.review import ReviewLog
from app.models.user import User
from app.schemas.flashcard import FlashcardText, card_fields
from app.schemas.review import ReviewCardResponse, SubmitReviewResponse
from app.services.card_image_service import card_image_urls
from app.services.sm2_service import compute_sm2
from app.services.system_setting_service import fetch_system_settings
from app.services.tier_service import review_goal


class FlashcardNotFoundError(Exception):
    pass


class ReviewConflictError(Exception):
    pass


async def fetch_today_queue(current_user: User) -> list[ReviewCardResponse]:
    effective_cap = review_goal(current_user, await fetch_system_settings())
    if effective_cap <= 0:
        return []
    due_cards = (
        await UserFlashcard.find(
            {
                "user_id": current_user.id,
                "status": FlashcardStatus.CONFIRMED,
                "next_review_date": {"$lte": datetime.now(UTC).date()},
            }
        )
        .sort([("next_review_date", 1), ("_id", 1)])
        .limit(effective_cap)
        .to_list()
    )
    if not due_cards:
        return []
    global_ids = [card.global_flashcard_id for card in due_cards]
    global_cards = (
        await GlobalFlashcard.find({"_id": {"$in": global_ids}}).project(FlashcardText).to_list()
    )
    global_map = {gc.id: gc for gc in global_cards}
    image_urls = await card_image_urls(due_cards)
    return [
        ReviewCardResponse(**card_fields(uc, gc, image_urls.get(uc.id)), audio_base64=None)
        for uc in due_cards
        if (gc := global_map.get(uc.global_flashcard_id)) is not None
    ]


async def submit_review(
    user_id: uuid.UUID,
    user_flashcard_id: uuid.UUID,
    quality: int,
    review_id: uuid.UUID | None = None,
) -> SubmitReviewResponse:
    """Commit card and review log atomically; idempotently replay matching review_id."""
    query = {"user_id": user_id, "review_id": review_id}

    def replay(log: ReviewLog) -> SubmitReviewResponse:
        if (
            log.user_flashcard_id != user_flashcard_id
            or log.quality != quality
            or log.result is None
        ):
            raise ReviewConflictError("REVIEW_ID_CONFLICT")
        return SubmitReviewResponse.model_validate(log.result)

    async def grade(session) -> SubmitReviewResponse:
        if review_id is not None and (prev := await ReviewLog.find_one(query, session=session)):
            return replay(prev)
        card = await UserFlashcard.get(user_flashcard_id, session=session)
        if not card or card.user_id != user_id:
            raise FlashcardNotFoundError("FLASHCARD_NOT_FOUND")

        res = compute_sm2(quality, card.interval, card.repetitions, card.efactor)
        response = SubmitReviewResponse(
            user_flashcard_id=card.id,
            interval_after=res.interval,
            repetitions_after=res.repetitions,
            efactor_after=res.efactor,
            next_review_date=res.next_review_date.isoformat(),
            message=(
                "Ôn tập thành công!"
                if quality >= 3
                else "Đã ghi nhận, từ này sẽ xuất hiện lại vào ngày mai!"
            ),
        )
        now = datetime.now(UTC)
        log = ReviewLog.model_construct(
            id=uuid.uuid4(),
            user_id=user_id,
            user_flashcard_id=card.id,
            review_id=review_id,
            result=response.model_dump(mode="json"),
            quality=quality,
            interval_before=card.interval,
            interval_after=res.interval,
            efactor_before=card.efactor,
            efactor_after=res.efactor,
            reviewed_at=now,
        )
        card.interval, card.repetitions, card.efactor = res.interval, res.repetitions, res.efactor
        card.next_review_date, card.last_reviewed_at = res.next_review_date, now
        card.total_reviews += 1
        await card.save(session=session)
        await log.insert(session=session)
        return response

    async with await get_motor_client().start_session() as session:
        try:
            return await session.with_transaction(grade)
        except DuplicateKeyError:
            if review_id is not None and (prev := await ReviewLog.find_one(query)):
                return replay(prev)
            raise
