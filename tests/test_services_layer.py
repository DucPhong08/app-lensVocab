from __future__ import annotations

import unittest
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.flashcard import FlashcardStatus, GlobalFlashcard, UserFlashcard
from app.models.review import ReviewLog
from app.models.user import AccountTier, User, UserPreferences
from app.schemas.flashcard import ConfirmFlashcardRequest
from app.schemas.user import UpdatePreferencesRequest
from app.services.flashcard_service import confirm_card
from app.services.review_service import FlashcardNotFoundError, submit_review
from app.services.user_service import read_preferences, update_preferences
from tests.preference_writes import mock_preference_writes


class TestServicesLayer(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        session = MagicMock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        async def transaction(callback):
            return await callback(session)

        session.with_transaction = transaction
        client = MagicMock()
        client.start_session = AsyncMock(return_value=session)
        patcher = patch("app.services.review_service.get_motor_client", return_value=client)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user_id = uuid.uuid4()
        self.mock_user = User.model_construct(
            id=self.user_id,
            email="service_test@example.com",
            hashed_password="pw",
            display_name="Service Tester",
            account_tier=AccountTier.FREE,
            daily_quota_left=10,
            is_active=True,
            preferences=UserPreferences(),
        )

    # ── 1. User Service Tests ────────────────────────────────────────────────
    async def test_get_preferences_returns_tier_policy(self):
        res = await read_preferences(self.mock_user)
        self.assertEqual(res.account_tier, AccountTier.FREE)
        self.assertEqual(res.allowed_voices, ["Joanna"])
        self.assertFalse(res.allow_neural_voice)

    async def test_update_preferences_saves_to_user(self):
        with mock_preference_writes() as mock_save:
            req = UpdatePreferencesRequest(daily_review_goal=18, max_detected_objects=4)
            res = await update_preferences(self.mock_user, req)
            mock_save.assert_called_once_with(
                self.mock_user,
                {"preferences.daily_review_goal": 18, "preferences.max_detected_objects": 4},
            )
            self.assertEqual(res.preferences.daily_review_goal, 18)
            self.assertEqual(res.preferences.max_detected_objects, 4)

    # ── 2. Flashcard Service Tests ───────────────────────────────────────────
    @patch.object(GlobalFlashcard, "find_one", new_callable=AsyncMock)
    @patch.object(UserFlashcard, "find_one", new_callable=AsyncMock)
    @patch.object(UserFlashcard, "insert", new_callable=AsyncMock)
    async def test_confirm_card_creates_user_card(
        self, mock_insert, mock_user_find_one, mock_global_find_one
    ):
        mock_user_find_one.return_value = None
        global_card = GlobalFlashcard.model_construct(
            id=uuid.uuid4(),
            keyword="keyboard",
            pronunciation="/ˈkiːbɔːrd/",
            meaning_vi="bàn phím",
            example_1="Type on keyboard.",
            example_2="Wireless keyboard.",
            related_words=["mouse"],
            audio_base64="YXVkaW8=",
        )
        mock_global_find_one.return_value = global_card

        mock_redis = AsyncMock()
        req = ConfirmFlashcardRequest(keyword="keyboard")

        res = await confirm_card(self.user_id, req, mock_redis)
        self.assertEqual(res.keyword, "keyboard")
        self.assertEqual(res.meaning_vi, "bàn phím")
        self.assertEqual(res.audio_base64, global_card.audio_base64)
        self.assertEqual(res.status, FlashcardStatus.CONFIRMED)
        mock_insert.assert_called_once()

    async def test_confirm_card_persists_redis_draft_and_handles_race(self):
        from pymongo.errors import DuplicateKeyError

        from app.services import cache_service
        from app.services.cache_service import FlashcardPayload

        draft = FlashcardPayload(
            keyword="lamp",
            pronunciation="/læmp/",
            meaning_vi="cái đèn",
            example_1="Turn on the lamp.",
            example_2="A desk lamp.",
            related_words=["light"],
            audio_base64="YXVkaW8=",
            source="bedrock",
            is_draft=True,
        )
        winner = GlobalFlashcard.model_construct(
            id=uuid.uuid4(),
            keyword="lamp",
            pronunciation="/læmp/",
            meaning_vi="cái đèn",
            example_1="Turn on the lamp.",
            example_2="A desk lamp.",
            related_words=["light"],
            audio_base64="YXVkaW8=",
        )
        redis = AsyncMock()
        with (
            patch.object(GlobalFlashcard, "find_one", AsyncMock(side_effect=[None, None, winner])),
            patch.object(
                GlobalFlashcard, "insert", AsyncMock(side_effect=DuplicateKeyError("race"))
            ),
            patch.object(cache_service, "_save_to_redis", AsyncMock()) as sync_redis,
            patch("app.services.flashcard_service._get_from_redis", AsyncMock(return_value=draft)),
            patch.object(UserFlashcard, "find_one", AsyncMock(return_value=None)),
            patch.object(UserFlashcard, "insert", AsyncMock()),
        ):
            res = await confirm_card(self.user_id, ConfirmFlashcardRequest(keyword="Lamp"), redis)
        self.assertEqual(res.global_flashcard_id, winner.id)
        self.assertEqual(res.keyword, "lamp")
        sync_redis.assert_awaited_once()

    # ── 3. Review Service Tests ──────────────────────────────────────────────
    @patch.object(UserFlashcard, "get", new_callable=AsyncMock)
    async def test_submit_review_not_found(self, mock_get):
        mock_get.return_value = None
        with self.assertRaises(FlashcardNotFoundError):
            await submit_review(self.user_id, uuid.uuid4(), quality=4)

    @patch.object(UserFlashcard, "get", new_callable=AsyncMock)
    @patch.object(UserFlashcard, "save", new_callable=AsyncMock)
    @patch.object(ReviewLog, "insert", new_callable=AsyncMock)
    async def test_submit_review_success(self, mock_log_insert, mock_card_save, mock_card_get):
        card = UserFlashcard.model_construct(
            id=uuid.uuid4(),
            user_id=self.user_id,
            global_flashcard_id=uuid.uuid4(),
            status=FlashcardStatus.CONFIRMED,
            interval=1,
            repetitions=0,
            efactor=2.5,
            total_reviews=0,
        )
        mock_card_get.return_value = card

        res = await submit_review(self.user_id, card.id, quality=4)
        mock_card_save.assert_called_once()
        mock_log_insert.assert_called_once()
        self.assertEqual(res.user_flashcard_id, card.id)
        self.assertEqual(res.repetitions_after, 1)
        self.assertIn("Ôn tập thành công", res.message)


if __name__ == "__main__":
    unittest.main()
