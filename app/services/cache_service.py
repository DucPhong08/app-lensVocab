from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from dataclasses import asdict, dataclass, replace
from typing import Any

import redis.asyncio as aioredis
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.models.flashcard import GlobalFlashcard
from app.schemas.flashcard import FlashcardContent
from app.services.ai_service import generate_flashcard_content, synthesize_speech

logger = logging.getLogger(__name__)
_inflight: dict[tuple[asyncio.AbstractEventLoop, int, str], asyncio.Task[FlashcardPayload]] = {}


@dataclass
class FlashcardPayload:
    keyword: str
    pronunciation: str | None
    meaning_vi: str
    example_1: str
    example_2: str
    related_words: list[str]
    audio_base64: str | None
    source: str
    is_draft: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _payload_from_document(
    doc: GlobalFlashcard | FlashcardContent, *, source: str, is_draft: bool
) -> FlashcardPayload:
    return FlashcardPayload(
        doc.keyword,
        doc.pronunciation,
        doc.meaning_vi,
        doc.example_1,
        doc.example_2,
        doc.related_words,
        doc.audio_base64,
        source,
        is_draft,
    )


def _redis_key(keyword: str) -> str:
    return f"vocab:{keyword.lower().strip()}"


async def _get_from_redis(redis: aioredis.Redis, keyword: str) -> FlashcardPayload | None:
    raw = await redis.get(_redis_key(keyword))
    if raw is None:
        return None
    return FlashcardPayload(**{**json.loads(raw), "source": "redis"})


async def _save_to_redis(redis: aioredis.Redis, payload: FlashcardPayload) -> None:
    await redis.set(
        _redis_key(payload.keyword), json.dumps(payload.to_dict()), ex=settings.REDIS_CACHE_TTL
    )


async def _find_exact_mongodb(keyword: str) -> FlashcardContent | None:
    return await GlobalFlashcard.find_one({"keyword": keyword}).project(FlashcardContent)


async def safe_synthesize(text: str, voice_id: str | None = None) -> str | None:
    try:
        return await synthesize_speech(text, voice_id)
    except Exception as exc:
        logger.error("polly_tts_failed: %s", exc)
        return None


async def fill_card_audio(query: dict[str, Any], field: str, text: str) -> str | None:
    """Synthesize missing audio and store it on the shared card without replacing existing audio."""
    audio = await safe_synthesize(text)
    if audio is not None:
        await GlobalFlashcard.find_one({**query, field: None}).update({"$set": {field: audio}})
    return audio


async def _with_word_audio(payload: FlashcardPayload) -> FlashcardPayload:
    """Backfill word audio for imported cards; unsaved drafts have no stored card to update."""
    if payload.audio_base64:
        return payload
    audio = await fill_card_audio({"keyword": payload.keyword}, "audio_base64", payload.keyword)
    return payload if audio is None else replace(payload, audio_base64=audio)


async def _lookup(normalized: str, redis: aioredis.Redis) -> FlashcardPayload | None:
    if (cached := await _get_from_redis(redis, normalized)) is not None:
        logger.info("cache_hit=redis keyword=%s", normalized)
        payload = await _with_word_audio(cached)
        if payload is not cached:
            await _save_to_redis(redis, payload)
        return payload
    if (exact := await _find_exact_mongodb(normalized)) is not None:
        logger.info("cache_hit=mongodb_exact keyword=%s", normalized)
        payload = await _with_word_audio(
            _payload_from_document(exact, source="mongodb", is_draft=False)
        )
        await _save_to_redis(redis, payload)
        return payload
    return None


async def _generate(keyword: str, redis: aioredis.Redis) -> FlashcardPayload:
    if (cached := await _get_from_redis(redis, keyword)) is not None:
        return cached
    logger.info("cache_miss=all generating vocabulary and speech")
    generated, audio_b64 = await asyncio.gather(
        generate_flashcard_content(keyword), safe_synthesize(keyword)
    )
    payload = FlashcardPayload(
        keyword,
        generated.pronunciation,
        generated.meaning_vi,
        generated.example_1,
        generated.example_2,
        generated.related_words,
        audio_b64,
        "bedrock",
        True,
    )
    await _save_to_redis(redis, payload)
    return payload


async def _generate_once(keyword: str, redis: aioredis.Redis) -> FlashcardPayload:
    pool = getattr(redis, "connection_pool", redis)
    key = (asyncio.get_running_loop(), id(pool), keyword)
    task = _inflight.get(key)
    if task is None:
        task = asyncio.create_task(_generate(keyword, redis))
        _inflight[key] = task

        def finished(job: asyncio.Task) -> None:
            if _inflight.get(key) is job:
                del _inflight[key]
            if not job.cancelled():
                job.exception()

        task.add_done_callback(finished)
    payload = await asyncio.shield(task)
    return replace(payload, related_words=list(payload.related_words))


async def finish_generation() -> None:
    while _inflight:
        await asyncio.gather(*list(_inflight.values()), return_exceptions=True)


async def get_flashcard(keyword: str, redis: aioredis.Redis) -> FlashcardPayload:
    normalized = keyword.lower().strip()
    return await _lookup(normalized, redis) or await _generate_once(normalized, redis)


async def stream_flashcard(
    keyword: str,
    redis: aioredis.Redis,
) -> AsyncGenerator[dict[str, Any], None]:
    normalized = keyword.lower().strip()
    yield {
        "event": "status",
        "data": {"step": "LOOKUP_CACHE", "message": "Đang tra cứu từ điển và bộ nhớ đệm..."},
    }
    payload = await _lookup(normalized, redis)
    if payload is None:
        yield {
            "event": "status",
            "data": {
                "step": "AI_GENERATING",
                "message": "Đang sinh nội dung và giọng phát âm song song...",
            },
        }
        payload = await _generate_once(normalized, redis)
    content = {k: v for k, v in payload.to_dict().items() if k != "audio_base64"}
    yield {"event": "vocab_content", "data": {"step": "VOCAB_CONTENT", **content}}
    if payload.audio_base64:
        yield {
            "event": "audio_ready",
            "data": {"step": "AUDIO_READY", "audio_base64": payload.audio_base64},
        }
    yield {
        "event": "done",
        "data": {
            "step": "DONE",
            "status": "SUCCESS",
            "source": payload.source,
            "keyword": normalized,
        },
    }


async def save_global_flashcard(
    payload: FlashcardPayload, redis: aioredis.Redis
) -> GlobalFlashcard:
    async def sync_card(doc: GlobalFlashcard) -> GlobalFlashcard:
        await _save_to_redis(redis, _payload_from_document(doc, source="mongodb", is_draft=False))
        return doc

    if (existing := await GlobalFlashcard.find_one({"keyword": payload.keyword})) is not None:
        return await sync_card(existing)
    card = GlobalFlashcard(
        keyword=payload.keyword,
        pronunciation=payload.pronunciation,
        meaning_vi=payload.meaning_vi,
        example_1=payload.example_1,
        example_2=payload.example_2,
        related_words=payload.related_words,
        audio_base64=payload.audio_base64,
        embedding=None,
    )
    try:
        await card.insert()
    except DuplicateKeyError:
        winner = await GlobalFlashcard.find_one({"keyword": payload.keyword})
        if winner is None:
            raise
        return await sync_card(winner)
    return await sync_card(card)
