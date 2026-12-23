from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from pymongo.errors import DuplicateKeyError

from app.database import get_motor_client
from app.models.flashcard import FlashcardStatus, UserFlashcard
from app.models.review import ReviewLog
from app.models.user import User
from app.schemas.flashcard import card_fields
from app.schemas.review import (
    DailyCount,
    MemoryLevels,
    ReviewCardResponse,
    ReviewSummaryResponse,
    SubmitReviewResponse,
)
from app.services.flashcard_service import hydrate_user_cards
from app.services.sm2_service import compute_sm2
from app.services.system_setting_service import fetch_system_settings
from app.services.tier_service import review_goal

_UPCOMING_CARDS = 3
_SCHEDULE_DAYS = 7
_MASTERED_REPETITIONS = 3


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
    return await _review_cards(due_cards)


async def _review_cards(cards: list[UserFlashcard]) -> list[ReviewCardResponse]:
    if not cards:
        return []
    return [
        ReviewCardResponse(**card_fields(uc, gc, image_url), audio_base64=None)
        for uc, gc, image_url in await hydrate_user_cards(cards)
    ]


async def fetch_review_summary(user_id: uuid.UUID) -> ReviewSummaryResponse:
    saved = {"user_id": user_id, "status": FlashcardStatus.CONFIRMED}
    level = {
        "$switch": {
            "branches": [
                {"case": {"$lte": ["$repetitions", 0]}, "then": "new"},
                {"case": {"$lt": ["$repetitions", _MASTERED_REPETITIONS]}, "then": "learning"},
            ],
            "default": "mastered",
        }
    }
    today = datetime.now(UTC).date()
    days = [today + timedelta(days=i) for i in range(1, _SCHEDULE_DAYS + 1)]
    upcoming, scheduled, rows = await asyncio.gather(
        UserFlashcard.find({**saved, "next_review_date": {"$gt": today}})
        .sort([("next_review_date", 1), ("_id", 1)])
        .limit(_UPCOMING_CARDS)
        .to_list(),
        UserFlashcard.find({**saved, "next_review_date": {"$gte": days[0], "$lte": days[-1]}})
        .aggregate([{"$group": {"_id": "$next_review_date", "count": {"$sum": 1}}}])
        .to_list(),
        UserFlashcard.find(saved)
        .aggregate([{"$group": {"_id": level, "count": {"$sum": 1}}}])
        .to_list(),
    )
    due_counts = {row["_id"].date(): row["count"] for row in scheduled}
    return ReviewSummaryResponse(
        schedule=[DailyCount(date=day, count=due_counts.get(day, 0)) for day in days],
        upcoming=await _review_cards(upcoming),
        memory=MemoryLevels(**{row["_id"]: row["count"] for row in rows}),
    )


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
