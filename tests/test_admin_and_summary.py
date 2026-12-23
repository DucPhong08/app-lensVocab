from __future__ import annotations

import os
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "local-admin-test-secret-not-for-production")

from fastapi import HTTPException  # noqa: E402

from app.dependencies.auth import get_current_admin  # noqa: E402
from app.models.flashcard import FlashcardStatus, GlobalFlashcard, UserFlashcard  # noqa: E402
from app.models.review import ReviewLog  # noqa: E402
from app.models.user import AccountTier, User  # noqa: E402
from app.routers import admin  # noqa: E402
from app.services import flashcard_service  # noqa: E402
from app.services.admin_stats_service import fetch_admin_stats  # noqa: E402
from app.services.review_service import fetch_review_summary  # noqa: E402


class AdminAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_admins_pass(self):
        with self.assertRaises(HTTPException) as caught:
            await get_current_admin(User.model_construct(is_admin=False))
        self.assertEqual(caught.exception.status_code, 403)
        user = User.model_construct(is_admin=True)
        self.assertIs(await get_current_admin(user), user)

    def test_every_admin_route_requires_an_admin(self):
        for route in admin.router.routes:
            guards = [dependency.call for dependency in route.dependant.dependencies]
            self.assertIn(get_current_admin, guards, route.path)


@unittest.skipUnless(os.getenv("PLUS_TEST_MONGO_URL"), "Requires isolated local test MongoDB")
class StatsDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from beanie import init_beanie
        from motor.motor_asyncio import AsyncIOMotorClient

        self.client = AsyncIOMotorClient(
            os.environ["PLUS_TEST_MONGO_URL"], uuidRepresentation="standard"
        )
        self.db = self.client[f"admin_test_{uuid.uuid4().hex}"]
        await init_beanie(
            database=self.db, document_models=[User, GlobalFlashcard, UserFlashcard, ReviewLog]
        )
        patcher = patch.object(flashcard_service, "card_image_urls", AsyncMock(return_value={}))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await self.client.drop_database(self.db.name)
        self.client.close()

    async def save_card(self, user_id, *, repetitions=0, days=0, status=FlashcardStatus.CONFIRMED):
        content = GlobalFlashcard(
            keyword=uuid.uuid4().hex, meaning_vi="x", example_1="x", example_2="x"
        )
        await content.insert()
        card = UserFlashcard(
            user_id=user_id,
            global_flashcard_id=content.id,
            status=status,
            repetitions=repetitions,
            next_review_date=datetime.now(UTC).date() + timedelta(days=days),
        )
        await card.insert()
        return card

    async def test_stats_count_users_cards_and_reviews(self):
        now = datetime.now(UTC)
        premium = AccountTier.PREMIUM
        users = [
            User(created_at=now - timedelta(days=30)),
            User(account_tier=premium),
            User(account_tier=premium, plus_trial_expires_at=now + timedelta(days=1)),
            User(account_tier=premium, plus_trial_expires_at=now - timedelta(days=1)),
        ]
        for user in users:
            await user.insert()
        card = await self.save_card(users[0].id)
        await self.save_card(users[0].id, status=FlashcardStatus.DRAFT)
        for age in (0, 0, 6, 7):
            await ReviewLog(
                user_id=users[0].id,
                user_flashcard_id=card.id,
                quality=4,
                interval_before=1,
                interval_after=1,
                efactor_before=2.5,
                efactor_after=2.5,
                reviewed_at=now - timedelta(days=age),
            ).insert()

        stats = await fetch_admin_stats(now)
        self.assertEqual(
            (stats.total_users, stats.plus_users, stats.new_users, stats.saved_cards),
            (4, 2, 3, 1),
        )
        self.assertEqual([day.count for day in stats.reviews_by_day], [1, 0, 0, 0, 0, 0, 2])
        self.assertEqual(stats.reviews_by_day[-1].date, now.date())

    async def test_summary_lists_next_cards_and_memory_levels(self):
        user_id = uuid.uuid4()
        await self.save_card(user_id)
        later = [
            await self.save_card(user_id, repetitions=repetitions, days=days)
            for repetitions, days in ((3, 15), (1, 1), (2, 6), (5, 40))
        ]
        await self.save_card(uuid.uuid4(), days=1)

        summary = await fetch_review_summary(user_id)
        self.assertEqual(
            [card.user_flashcard_id for card in summary.upcoming],
            [later[1].id, later[2].id, later[0].id],
        )
        self.assertEqual([day.count for day in summary.schedule], [1, 0, 0, 0, 0, 1, 0])
        self.assertEqual(summary.schedule[0].date, datetime.now(UTC).date() + timedelta(days=1))
        self.assertEqual(summary.memory.model_dump(), {"new": 1, "learning": 2, "mastered": 2})

    async def test_summary_of_an_empty_library(self):
        summary = await fetch_review_summary(uuid.uuid4())
        self.assertEqual(summary.upcoming, [])
        self.assertEqual([day.count for day in summary.schedule], [0] * 7)
        self.assertEqual(sum(summary.memory.model_dump().values()), 0)
