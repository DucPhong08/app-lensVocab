from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.models.flashcard import FlashcardStatus, GlobalFlashcard, UserFlashcard
from app.models.review import ReviewLog
from app.schemas.flashcard import (
    AudioPart,
    CardAudioSource,
    ConfirmFlashcardRequest,
    DeleteFlashcardResponse,
    Example1AudioSource,
    Example2AudioSource,
    FlashcardAudioResponse,
    FlashcardContent,
    FlashcardIdOnly,
    FlashcardItemResponse,
    FlashcardPageResponse,
    FlashcardText,
    WordAudioSource,
    card_fields,
)
from app.services.cache_service import (
    _get_from_redis,
    fill_card_audio,
    safe_synthesize,
    save_global_flashcard,
)
from app.services.card_image_service import card_image_urls, cleanup_card_image
from app.services.word_set_service import find_word_set, remove_card_from_sets

if TYPE_CHECKING:
    from redis.asyncio import Redis


class DraftExpiredError(Exception):
    pass


class CardAudioNotFoundError(Exception):
    pass


class CardAudioUnavailableError(Exception):
    pass


# Maps each audio part to its stored audio field and the projection that loads only that part.
_AUDIO_SOURCES: dict[AudioPart, tuple[str, type[CardAudioSource]]] = {
    "word": ("audio_base64", WordAudioSource),
    "example_1": ("example_1_audio_base64", Example1AudioSource),
    "example_2": ("example_2_audio_base64", Example2AudioSource),
}


class FlashcardDeleteNotFoundError(Exception):
    pass


async def confirm_card(
    user_id: uuid.UUID, data: ConfirmFlashcardRequest, redis: Redis
) -> FlashcardItemResponse:
    global_card = await GlobalFlashcard.find_one({"keyword": data.keyword}).project(
        FlashcardContent
    )
    if global_card is None:
        payload = await _get_from_redis(redis, data.keyword)
        if payload is None or payload.keyword != data.keyword:
            raise DraftExpiredError("DRAFT_EXPIRED")
        global_card = await save_global_flashcard(payload, redis)

    query = {"user_id": user_id, "global_flashcard_id": global_card.id}
    user_card = await UserFlashcard.find_one(query)
    if user_card is None:
        now = datetime.now(UTC)
        user_card = UserFlashcard.model_construct(
            id=uuid.uuid4(),
            user_id=user_id,
            global_flashcard_id=global_card.id,
            status=FlashcardStatus.CONFIRMED,
            interval=1,
            repetitions=0,
            efactor=2.5,
            next_review_date=now.date(),
            total_reviews=0,
            added_at=now,
        )
        try:
            await user_card.insert()
        except DuplicateKeyError:
            user_card = await UserFlashcard.find_one(query)
            if user_card is None:
                raise
            await user_card.set({"status": FlashcardStatus.CONFIRMED})
    else:
        await user_card.set({"status": FlashcardStatus.CONFIRMED})

    image_urls = await card_image_urls([user_card])
    return FlashcardItemResponse(
        **card_fields(user_card, global_card, image_urls.get(user_card.id)),
        global_flashcard_id=global_card.id,
        audio_base64=global_card.audio_base64,
        status=user_card.status,
    )


async def delete_card(user_id: uuid.UUID, card_id: uuid.UUID) -> DeleteFlashcardResponse:
    owned = await UserFlashcard.find_one({"_id": card_id, "user_id": user_id})
    if owned is None:
        raise FlashcardDeleteNotFoundError("FLASHCARD_NOT_FOUND")
    await ReviewLog.find({"user_id": user_id, "user_flashcard_id": card_id}).delete()
    await remove_card_from_sets(user_id, card_id)
    await owned.delete()
    await cleanup_card_image(owned)
    return DeleteFlashcardResponse(deleted=True, user_flashcard_id=card_id)


async def get_card_audio(
    user_id: uuid.UUID,
    card_id: uuid.UUID,
    part: AudioPart = "word",
    voice_id: str | None = None,
) -> FlashcardAudioResponse:
    """Return stored default-voice audio; other voices are generated and cached by the app."""
    owned = await UserFlashcard.find_one({"_id": card_id, "user_id": user_id})
    if owned is None:
        raise CardAudioNotFoundError("FLASHCARD_NOT_FOUND")
    audio_field, source = _AUDIO_SOURCES[part]
    query = {"_id": owned.global_flashcard_id}
    card = await GlobalFlashcard.find_one(query).project(source)
    if card is None or not (text := card.text.strip()):
        raise CardAudioNotFoundError("AUDIO_NOT_AVAILABLE")
    if voice_id and voice_id != settings.POLLY_VOICE_ID:
        audio = await safe_synthesize(text, voice_id)
    else:
        audio = card.audio or await fill_card_audio(query, audio_field, text)
    if audio is None:
        raise CardAudioUnavailableError("AUDIO_GENERATION_FAILED")
    return FlashcardAudioResponse(part=part, audio_base64=audio)


async def hydrate_user_cards(
    cards: list[UserFlashcard],
) -> list[tuple[UserFlashcard, FlashcardText, str | None]]:
    if not cards:
        return []
    global_ids = [card.global_flashcard_id for card in cards]
    global_cards = (
        await GlobalFlashcard.find({"_id": {"$in": global_ids}}).project(FlashcardText).to_list()
    )
    global_map = {card.id: card for card in global_cards}
    image_urls = await card_image_urls(cards)
    return [
        (card, content, image_urls.get(card.id))
        for card in cards
        if (content := global_map.get(card.global_flashcard_id)) is not None
    ]


async def list_card_page(
    user_id: uuid.UUID,
    *,
    limit: int = 30,
    offset: int = 0,
    q: str | None = None,
    review_filter: Literal["all", "new", "reviewed"] = "all",
    word_set_id: uuid.UUID | None = None,
) -> FlashcardPageResponse:
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("Invalid pagination bounds")
    query: dict[str, object] = {"user_id": user_id}
    if review_filter != "all":
        query["repetitions"] = 0 if review_filter == "new" else {"$gt": 0}
    if word_set_id is not None:
        query["_id"] = {"$in": (await find_word_set(user_id, word_set_id)).card_ids}
    if search := (q.strip() if q else ""):
        pattern = {"$regex": re.escape(search), "$options": "i"}
        matched = (
            await GlobalFlashcard.find({"$or": [{"keyword": pattern}, {"meaning_vi": pattern}]})
            .project(FlashcardIdOnly)
            .to_list()
        )
        if not matched:
            return FlashcardPageResponse(items=[], total=0, next_offset=None)
        query["global_flashcard_id"] = {"$in": [item.id for item in matched]}
    total, user_cards = await asyncio.gather(
        UserFlashcard.find(query).count(),
        UserFlashcard.find(query)
        .sort([("added_at", -1), ("_id", 1)])
        .skip(offset)
        .limit(limit)
        .to_list(),
    )
    if not user_cards:
        return FlashcardPageResponse(items=[], total=total, next_offset=None)
    items = [
        FlashcardItemResponse(
            **card_fields(card, content, image_url),
            global_flashcard_id=content.id,
            audio_base64=None,
            status=card.status,
        )
        for card, content, image_url in await hydrate_user_cards(user_cards)
    ]
    next_offset = offset + len(user_cards)
    return FlashcardPageResponse(
        items=items, total=total, next_offset=next_offset if next_offset < total else None
    )


async def list_cards(
    user_id: uuid.UUID, *, limit: int = 50, offset: int = 0
) -> list[FlashcardItemResponse]:
    return (await list_card_page(user_id, limit=limit, offset=offset)).items
