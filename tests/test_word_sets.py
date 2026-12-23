from __future__ import annotations

import os
import unittest
import uuid
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "local-word-set-test-secret-not-for-production")

from pydantic import ValidationError  # noqa: E402

from app.models.flashcard import FlashcardStatus, GlobalFlashcard, UserFlashcard  # noqa: E402
from app.models.review import ReviewLog  # noqa: E402
from app.models.word_set import WordSet  # noqa: E402
from app.schemas.word_set import CreateWordSetRequest, UpdateWordSetRequest  # noqa: E402
from app.services import flashcard_service, word_set_service  # noqa: E402


class WordSetRequestTests(unittest.TestCase):
    def test_name_is_trimmed_and_must_not_be_blank(self):
        self.assertEqual(CreateWordSetRequest(name="  Kitchen ").name, "Kitchen")
        for name in ("   ", "x" * 41):
            with self.assertRaises(ValidationError):
                CreateWordSetRequest(name=name)

    def test_a_set_holds_at_most_100_cards(self):
        with self.assertRaises(ValidationError):
            UpdateWordSetRequest(card_ids=[uuid.uuid4() for _ in range(101)])


@unittest.skipUnless(os.getenv("PLUS_TEST_MONGO_URL"), "Requires isolated local test MongoDB")
class WordSetDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from beanie import init_beanie
        from motor.motor_asyncio import AsyncIOMotorClient

        self.client = AsyncIOMotorClient(
            os.environ["PLUS_TEST_MONGO_URL"], uuidRepresentation="standard"
        )
        self.db = self.client[f"word_set_test_{uuid.uuid4().hex}"]
        await init_beanie(
            database=self.db,
            document_models=[GlobalFlashcard, UserFlashcard, ReviewLog, WordSet],
        )
        for name in ("card_image_urls", "cleanup_card_image"):
            patcher = patch.object(flashcard_service, name, AsyncMock(return_value={}))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.user_id = uuid.uuid4()
        self.cards = [await self.save_card(self.user_id, word) for word in ("cup", "fork", "cat")]

    async def asyncTearDown(self):
        await self.client.drop_database(self.db.name)
        self.client.close()

    async def save_card(self, user_id, keyword):
        content = GlobalFlashcard(keyword=keyword, meaning_vi="x", example_1="x", example_2="x")
        await content.insert()
        card = UserFlashcard(
            user_id=user_id, global_flashcard_id=content.id, status=FlashcardStatus.CONFIRMED
        )
        await card.insert()
        return card.id

    async def create(self, card_ids, name="Kitchen"):
        return await word_set_service.create_word_set(
            self.user_id, CreateWordSetRequest(name=name, card_ids=card_ids)
        )

    async def words(self, word_set_id):
        page = await flashcard_service.list_card_page(self.user_id, word_set_id=word_set_id)
        return {item.keyword for item in page.items}

    async def test_create_keeps_only_unique_cards_of_the_user(self):
        cup, fork, _ = self.cards
        foreign = await self.save_card(uuid.uuid4(), "dog")
        created = await self.create([cup, fork, cup, foreign])
        self.assertEqual(created.card_ids, [cup, fork])
        self.assertEqual(await word_set_service.list_word_sets(self.user_id), [created])
        self.assertEqual(await self.words(created.id), {"cup", "fork"})

    async def test_update_changes_only_the_given_fields(self):
        cup, fork, cat = self.cards
        created = await self.create([cup])
        renamed = await word_set_service.update_word_set(
            self.user_id, created.id, UpdateWordSetRequest(name="Home")
        )
        self.assertEqual((renamed.name, renamed.card_ids), ("Home", [cup]))
        await word_set_service.update_word_set(
            self.user_id, created.id, UpdateWordSetRequest(card_ids=[fork, cat])
        )
        self.assertEqual(await self.words(created.id), {"fork", "cat"})

    async def test_deleting_a_card_removes_it_from_every_set(self):
        cup, fork, _ = self.cards
        await self.create([cup, fork])
        await self.create([cup], name="Morning")
        await flashcard_service.delete_card(self.user_id, cup)
        sets = await word_set_service.list_word_sets(self.user_id)
        self.assertEqual([word_set.card_ids for word_set in sets], [[fork], []])

    async def test_deleting_a_set_keeps_its_cards(self):
        created = await self.create(self.cards)
        await word_set_service.delete_word_set(self.user_id, created.id)
        self.assertEqual(await word_set_service.list_word_sets(self.user_id), [])
        self.assertEqual(await UserFlashcard.count(), 3)

    async def test_other_users_cannot_reach_a_set(self):
        created = await self.create(self.cards)
        stranger = uuid.uuid4()
        for call in (
            word_set_service.update_word_set(stranger, created.id, UpdateWordSetRequest(name="x")),
            word_set_service.delete_word_set(stranger, created.id),
            flashcard_service.list_card_page(stranger, word_set_id=created.id),
        ):
            with self.assertRaises(word_set_service.WordSetNotFoundError):
                await call

    async def test_number_of_sets_is_limited(self):
        with patch.object(word_set_service, "MAX_SETS_PER_USER", 1):
            await self.create([])
            with self.assertRaises(word_set_service.WordSetLimitError):
                await self.create([])


if __name__ == "__main__":
    unittest.main()
