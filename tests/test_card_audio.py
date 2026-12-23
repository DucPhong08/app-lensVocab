from __future__ import annotations

import json
import os
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("SECRET_KEY", "local-card-audio-test-secret-not-for-production")

from app.config import settings  # noqa: E402
from app.models.user import AccountTier, UserPreferences  # noqa: E402
from app.schemas.flashcard import CardAudioSource, FlashcardContent  # noqa: E402
from app.services import cache_service, flashcard_service  # noqa: E402
from app.services.cache_service import FlashcardPayload  # noqa: E402
from app.services.tier_service import (  # noqa: E402
    TierPolicyViolation,
    effective_preferences,
    validate_voice,
)


def source(text="cat", audio=None) -> CardAudioSource:
    return CardAudioSource(text=text, audio=audio)


class CardAudioTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.global_id = uuid.uuid4()
        self.project = AsyncMock()
        self.update = AsyncMock()
        self.find_one = Mock(return_value=SimpleNamespace(project=self.project, update=self.update))
        self.speech = AsyncMock(return_value="new-audio")
        owned = SimpleNamespace(global_flashcard_id=self.global_id)
        self.user_cards = SimpleNamespace(find_one=AsyncMock(return_value=owned))
        global_cards = SimpleNamespace(find_one=self.find_one)
        for target, name, value in (
            (flashcard_service, "UserFlashcard", self.user_cards),
            (flashcard_service, "GlobalFlashcard", global_cards),
            (cache_service, "GlobalFlashcard", global_cards),
            (cache_service, "synthesize_speech", self.speech),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def fetch(self, *part):
        return await flashcard_service.get_card_audio(uuid.uuid4(), uuid.uuid4(), *part)

    async def test_stored_audio_is_reused(self):
        self.project.return_value = source(audio="stored")
        self.assertEqual((await self.fetch()).audio_base64, "stored")
        self.speech.assert_not_awaited()
        self.update.assert_not_awaited()

    async def test_missing_word_audio_is_generated_and_stored(self):
        self.project.return_value = source()
        self.assertEqual((await self.fetch()).audio_base64, "new-audio")
        self.speech.assert_awaited_once_with("cat", None)
        self.find_one.assert_called_with({"_id": self.global_id, "audio_base64": None})
        self.update.assert_awaited_once_with({"$set": {"audio_base64": "new-audio"}})

    async def test_example_audio_uses_its_own_text_and_field(self):
        self.project.return_value = source("Cats see well.")
        response = await self.fetch("example_2")
        self.assertEqual((response.part, response.audio_base64), ("example_2", "new-audio"))
        projection = self.project.call_args.args[0].Settings.projection
        self.assertEqual(projection, {"text": "$example_2", "audio": "$example_2_audio_base64"})
        self.speech.assert_awaited_once_with("Cats see well.", None)
        self.find_one.assert_called_with({"_id": self.global_id, "example_2_audio_base64": None})
        self.update.assert_awaited_once_with({"$set": {"example_2_audio_base64": "new-audio"}})

    async def test_other_voice_is_generated_without_touching_stored_audio(self):
        self.project.return_value = source(audio="stored")
        self.assertEqual((await self.fetch("word", "Matthew")).audio_base64, "new-audio")
        self.speech.assert_awaited_once_with("cat", "Matthew")
        self.update.assert_not_awaited()

    def test_voices_follow_the_plan(self):
        chosen = UserPreferences(preferred_voice_id="Matthew")
        for tier, voice in (
            (AccountTier.PREMIUM, "Matthew"),
            (AccountTier.FREE, settings.POLLY_VOICE_ID),
        ):
            self.assertEqual(effective_preferences(tier, chosen).preferred_voice_id, voice)
        validate_voice(AccountTier.PREMIUM, "Olivia")
        for tier, voice in ((AccountTier.FREE, "Matthew"), (AccountTier.PREMIUM, "Unknown")):
            with self.assertRaises(TierPolicyViolation):
                validate_voice(tier, voice)

    async def test_polly_failure_is_reported_and_not_stored(self):
        self.project.return_value = source()
        self.speech.side_effect = RuntimeError("polly down")
        with (
            self.assertLogs(cache_service.logger, "ERROR"),
            self.assertRaises(flashcard_service.CardAudioUnavailableError),
        ):
            await self.fetch()
        self.update.assert_not_awaited()

    async def test_unowned_or_empty_card_generates_nothing(self):
        for owned, card in ((None, None), (self.user_cards.find_one.return_value, None)):
            self.user_cards.find_one.return_value = owned
            self.project.return_value = card
            with self.assertRaises(flashcard_service.CardAudioNotFoundError):
                await self.fetch("example_1")
        self.speech.assert_not_awaited()

    async def test_scan_lookup_backfills_audio_but_survives_polly_failure(self):
        self.project.return_value = FlashcardContent(
            _id=uuid.uuid4(), keyword="cat", meaning_vi="con mèo", example_1="a", example_2="b"
        )
        redis = SimpleNamespace(get=AsyncMock(return_value=None), set=AsyncMock())
        filled = await cache_service._lookup("cat", redis)
        self.assertEqual(filled.audio_base64, "new-audio")
        redis.set.assert_awaited_once()
        self.speech.side_effect = RuntimeError("polly down")
        payload = FlashcardPayload("cat", None, "con mèo", "a", "b", [], None, "redis", False)
        redis.get.return_value = json.dumps(payload.to_dict())
        redis.set.reset_mock()
        with self.assertLogs(cache_service.logger, "ERROR"):
            self.assertEqual(await cache_service._lookup("cat", redis), payload)
        redis.set.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
