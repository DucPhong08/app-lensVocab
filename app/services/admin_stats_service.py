from __future__ import annotations

import asyncio
from datetime import UTC, datetime, time, timedelta

from app.models.flashcard import FlashcardStatus, UserFlashcard
from app.models.review import ReviewLog
from app.models.user import AccountTier, User
from app.schemas.admin import AdminStatsResponse
from app.schemas.review import DailyCount

_STATS_DAYS = 7


async def fetch_admin_stats(now: datetime | None = None) -> AdminStatsResponse:
    """Count users, saved cards and reviews. Days are UTC, like the review schedule."""
    now = now or datetime.now(UTC)
    first_day = now.date() - timedelta(days=_STATS_DAYS - 1)
    since = datetime.combine(first_day, time.min, UTC)
    total_users, plus_users, new_users, saved_cards, rows = await asyncio.gather(
        User.find_all().count(),
        # An expired trial stays PREMIUM in the database until its owner opens the app again.
        User.find(
            {
                "account_tier": AccountTier.PREMIUM,
                "$or": [
                    {"plus_trial_expires_at": None},
                    {"plus_trial_expires_at": {"$gt": now}},
                ],
            }
        ).count(),
        User.find({"created_at": {"$gte": since}}).count(),
        UserFlashcard.find({"status": FlashcardStatus.CONFIRMED}).count(),
        ReviewLog.find({"reviewed_at": {"$gte": since}})
        .aggregate(
            [
                {
                    "$group": {
                        "_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$reviewed_at"}},
                        "count": {"$sum": 1},
                    }
                }
            ]
        )
        .to_list(),
    )
    counts = {row["_id"]: row["count"] for row in rows}
    days = [first_day + timedelta(days=i) for i in range(_STATS_DAYS)]
    return AdminStatsResponse(
        total_users=total_users,
        plus_users=plus_users,
        new_users=new_users,
        saved_cards=saved_cards,
        reviews_by_day=[DailyCount(date=day, count=counts.get(day.isoformat(), 0)) for day in days],
    )
