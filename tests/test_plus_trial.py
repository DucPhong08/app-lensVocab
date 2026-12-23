from __future__ import annotations

import os
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "local-plus-test-secret-not-for-production")

from app.models.setting import SystemSetting  # noqa: E402
from app.models.user import AccountTier, User  # noqa: E402
from app.services import plus_trial_service as service  # noqa: E402


class TrialCalendarTests(unittest.TestCase):
    def test_calendar_month_clamps_month_end(self):
        for start, expected in [
            (datetime(2026, 1, 31, 9, tzinfo=UTC), datetime(2026, 2, 28, 9, tzinfo=UTC)),
            (datetime(2028, 1, 31, tzinfo=UTC), datetime(2028, 2, 29, tzinfo=UTC)),
            (datetime(2026, 12, 23, tzinfo=UTC), datetime(2027, 1, 23, tzinfo=UTC)),
        ]:
            with self.subTest(start=start):
                self.assertEqual(service.next_month(start), expected)

    def test_legacy_free_user_is_eligible_but_inactive_is_not(self):
        user = User.model_construct()
        self.assertTrue(service.trial_eligible(user))
        user.is_active = False
        self.assertFalse(service.trial_eligible(user))


class TrialServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_active_trial_retry_does_not_write_or_extend(self):
        user = User.model_construct(
            account_tier=AccountTier.PREMIUM,
            plus_trial_started_at=datetime(2026, 12, 1, tzinfo=UTC),
            plus_trial_expires_at=datetime(2027, 1, 1, tzinfo=UTC),
        )
        with patch.object(service, "fetch_system_settings", AsyncMock()) as settings:
            result = await service.activate_trial(user, now=datetime(2026, 12, 23, tzinfo=UTC))
        self.assertIs(result, user)
        settings.assert_not_awaited()

    async def test_expired_trial_cannot_be_claimed_again(self):
        user = User.model_construct(
            plus_trial_started_at=datetime(2026, 10, 1, tzinfo=UTC),
            plus_trial_expires_at=datetime(2026, 11, 1, tzinfo=UTC),
        )
        with self.assertRaises(service.PlusTrialUnavailableError):
            await service.activate_trial(user)

    async def test_permanent_premium_is_not_expired_or_eligible(self):
        user = User.model_construct(account_tier=AccountTier.PREMIUM)
        self.assertFalse(service.trial_eligible(user))
        self.assertIs(await service.expire_trial(user), user)


@unittest.skipUnless(os.getenv("PLUS_TEST_MONGO_URL"), "Requires isolated local test MongoDB")
class TrialMongoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import uuid

        from beanie import init_beanie
        from motor.motor_asyncio import AsyncIOMotorClient

        self.client = AsyncIOMotorClient(
            os.environ["PLUS_TEST_MONGO_URL"], uuidRepresentation="standard"
        )
        self.db = self.client[f"plus_trial_test_{uuid.uuid4().hex}"]
        await init_beanie(database=self.db, document_models=[User])
        self.system_settings = SystemSetting.model_construct()
        self.settings = patch.object(
            service, "fetch_system_settings", AsyncMock(return_value=self.system_settings)
        )
        self.settings.start()
        self.now = datetime(2026, 12, 23, 9, tzinfo=UTC)

    async def asyncTearDown(self):
        self.settings.stop()
        await self.client.drop_database(self.db.name)
        self.client.close()

    async def test_activation_race_preserves_usage_and_expiry_restores_free(self):
        import asyncio

        user = await User(daily_quota_left=7, quota_reset_date=self.now.date()).insert()
        first, second = await asyncio.gather(
            service.activate_trial(user, now=self.now),
            service.activate_trial(user, now=self.now),
        )
        self.assertEqual(first.plus_trial_expires_at, second.plus_trial_expires_at)
        self.assertEqual(first.daily_quota_left, 47)
        self.assertEqual(first.account_tier, AccountTier.PREMIUM)
        retry = await service.activate_trial(first, now=self.now)
        self.assertEqual(retry.daily_quota_left, 47)
        await first.set({"preferences.daily_review_goal": 80, "daily_quota_left": 42})
        # The expiration boundary is exclusive: at this instant access is Free.
        expired = await service.expire_trial(
            first, now=first.plus_trial_expires_at.replace(tzinfo=UTC)
        )
        self.assertEqual(expired.account_tier, AccountTier.FREE)
        self.assertEqual(expired.daily_quota_left, 10)
        self.assertEqual(expired.preferences.daily_review_goal, 20)
        self.assertFalse(service.trial_eligible(expired))
        with self.assertRaises(service.PlusTrialUnavailableError):
            await service.activate_trial(expired, now=self.now)

    async def test_same_day_expiry_does_not_refill_free_quota(self):
        user = await User(
            account_tier=AccountTier.PREMIUM,
            daily_quota_left=42,
            quota_reset_date=self.now.date(),
            plus_trial_started_at=datetime(2026, 11, 23, 9, tzinfo=UTC),
            plus_trial_expires_at=self.now,
        ).insert()
        expired = await service.expire_trial(user, now=self.now)
        self.assertEqual(expired.daily_quota_left, 2)

    async def test_new_day_activation_resets_quota(self):
        user = await User(daily_quota_left=0).insert()
        upgraded = await service.activate_trial(user, now=self.now)
        self.assertEqual(upgraded.daily_quota_left, 50)

    async def test_http_authentication_activation_and_expiration(self):
        from datetime import timedelta

        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient

        from app.routers import auth, users

        user = await User().insert()
        app = FastAPI()
        app.include_router(auth.router)
        app.include_router(users.router)
        with (
            patch("app.dependencies.auth.decode_access_token", return_value=str(user.id)),
            patch(
                "app.services.user_service.fetch_system_settings",
                AsyncMock(return_value=self.system_settings),
            ),
        ):
            async with AsyncClient(
                transport=ASGITransport(app), base_url="http://local-test"
            ) as client:
                self.assertEqual((await client.post("/users/me/plus-trial")).status_code, 401)
                headers = {"Authorization": "Bearer local-test"}
                first = await client.post("/users/me/plus-trial", headers=headers)
                self.assertEqual(first.status_code, 200, first.text)
                self.assertEqual(first.json()["account_tier"], "PREMIUM")
                self.assertEqual(first.json()["daily_quota_left"], 50)
                self.assertFalse(first.json()["plus_trial_eligible"])
                retry = await client.post("/users/me/plus-trial", headers=headers)
                self.assertEqual(
                    retry.json()["plus_trial_expires_at"], first.json()["plus_trial_expires_at"]
                )
                await user.set({"plus_trial_expires_at": datetime.now(UTC) - timedelta(seconds=1)})
                profile = await client.get("/auth/me", headers=headers)
                self.assertEqual(profile.status_code, 200, profile.text)
                self.assertEqual(profile.json()["account_tier"], "FREE")
                self.assertFalse(profile.json()["plus_trial_eligible"])
                self.assertEqual(
                    (await client.post("/users/me/plus-trial", headers=headers)).status_code, 409
                )


if __name__ == "__main__":
    unittest.main()
