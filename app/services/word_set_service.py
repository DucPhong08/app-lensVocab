from __future__ import annotations

import uuid

from app.models.flashcard import UserFlashcard
from app.models.word_set import WordSet
from app.schemas.flashcard import FlashcardIdOnly
from app.schemas.word_set import CreateWordSetRequest, UpdateWordSetRequest, WordSetResponse

MAX_SETS_PER_USER = 50


class WordSetNotFoundError(Exception):
    pass


class WordSetLimitError(Exception):
    pass


def _response(word_set: WordSet) -> WordSetResponse:
    return WordSetResponse(id=word_set.id, name=word_set.name, card_ids=word_set.card_ids)


async def _owned_card_ids(user_id: uuid.UUID, card_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    """Drop duplicates and cards the user does not own, e.g. deleted on another device."""
    if not card_ids:
        return []
    cards = (
        await UserFlashcard.find({"_id": {"$in": card_ids}, "user_id": user_id})
        .project(FlashcardIdOnly)
        .to_list()
    )
    owned = {card.id for card in cards}
    return [card_id for card_id in dict.fromkeys(card_ids) if card_id in owned]


async def find_word_set(user_id: uuid.UUID, word_set_id: uuid.UUID) -> WordSet:
    word_set = await WordSet.find_one({"_id": word_set_id, "user_id": user_id})
    if word_set is None:
        raise WordSetNotFoundError("WORD_SET_NOT_FOUND")
    return word_set


async def list_word_sets(user_id: uuid.UUID) -> list[WordSetResponse]:
    word_sets = await WordSet.find({"user_id": user_id}).sort([("created_at", 1)]).to_list()
    return [_response(word_set) for word_set in word_sets]


async def create_word_set(user_id: uuid.UUID, data: CreateWordSetRequest) -> WordSetResponse:
    if await WordSet.find({"user_id": user_id}).count() >= MAX_SETS_PER_USER:
        raise WordSetLimitError("WORD_SET_LIMIT_REACHED")
    word_set = WordSet(
        user_id=user_id, name=data.name, card_ids=await _owned_card_ids(user_id, data.card_ids)
    )
    await word_set.insert()
    return _response(word_set)


async def update_word_set(
    user_id: uuid.UUID, word_set_id: uuid.UUID, data: UpdateWordSetRequest
) -> WordSetResponse:
    word_set = await find_word_set(user_id, word_set_id)
    changes = data.model_dump(exclude_none=True)
    if data.card_ids is not None:
        changes["card_ids"] = await _owned_card_ids(user_id, data.card_ids)
    if changes:
        await word_set.set(changes)
    return _response(word_set)


async def delete_word_set(user_id: uuid.UUID, word_set_id: uuid.UUID) -> None:
    """Delete only the grouping; the cards and their review progress stay."""
    await (await find_word_set(user_id, word_set_id)).delete()


async def remove_card_from_sets(user_id: uuid.UUID, card_id: uuid.UUID) -> None:
    await WordSet.find({"user_id": user_id, "card_ids": card_id}).update_many(
        {"$pull": {"card_ids": card_id}}
    )
