from __future__ import annotations

import asyncio
import io
import logging
import math
import re
import time
import uuid
import warnings
from collections import OrderedDict
from collections.abc import Coroutine
from threading import BoundedSemaphore, Lock
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from PIL import Image, ImageOps, UnidentifiedImageError
from pymongo.errors import PyMongoError

from app.config import settings
from app.memory import trim_botocore_session, trim_memory
from app.models.flashcard import UserFlashcard
from app.schemas.flashcard import CardImageResponse, CropBox, card_image_style
from app.services.sticker_service import StickerError, sticker

logger = logging.getLogger(__name__)
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_URL_CACHE_SIZE = 512
CLEANUP_RETRY_DELAY = 0.1

_client = None
_client_lock = Lock()
_url_cache: OrderedDict[tuple[int, str, str, str], tuple[str, float]] = OrderedDict()
_url_cache_lock = Lock()
_sticker_gate = BoundedSemaphore(1)
_photo_gate = BoundedSemaphore(2)
_STYLE_LIMITS: dict[str, dict[str, Any]] = {
    "photo": {
        "gate": _photo_gate,
        "semaphores": {},
        "concurrency": 2,
        "max_waiters": 4,
        "timeout": 3.0,
        "error_code": "IMAGE_PROCESSING_BUSY",
    },
    "sticker": {
        "gate": _sticker_gate,
        "semaphores": {},
        "concurrency": 1,
        "max_waiters": 2,
        "timeout": 2.0,
        "error_code": "STICKER_BUSY",
    },
}
_image_operations: set[asyncio.Task] = set()


class CardImageError(Exception):
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.status = status


def _s3_client():
    global _client
    endpoint = settings.S3_IMAGE_ENDPOINT_URL
    if not settings.S3_IMAGE_BUCKET or (
        endpoint and not (settings.S3_IMAGE_ACCESS_KEY_ID and settings.S3_IMAGE_SECRET_ACCESS_KEY)
    ):
        raise CardImageError("IMAGE_STORAGE_NOT_CONFIGURED", 503)
    with _client_lock:
        if _client is None:
            access_key = (
                settings.S3_IMAGE_ACCESS_KEY_ID if endpoint else settings.AWS_ACCESS_KEY_ID
            ) or None
            secret_key = (
                settings.S3_IMAGE_SECRET_ACCESS_KEY if endpoint else settings.AWS_SECRET_ACCESS_KEY
            ) or None
            region = (
                endpoint.split(".")[1]
                if endpoint
                else settings.S3_IMAGE_REGION or settings.AWS_REGION
            )
            checksum_mode = "when_required" if endpoint else "when_supported"
            _client = boto3.client(
                "s3",
                endpoint_url=endpoint or None,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name=region,
                config=Config(
                    signature_version="s3v4",
                    connect_timeout=3,
                    read_timeout=10,
                    max_pool_connections=4,
                    retries={"max_attempts": 2},
                    s3={"addressing_style": "path" if endpoint else "virtual"},
                    request_checksum_calculation=checksum_mode,
                    response_checksum_validation=checksum_mode,
                ),
            )
            trim_botocore_session(boto3.DEFAULT_SESSION)
    return _client


def close_storage_client() -> None:
    global _client
    with _client_lock:
        if _client is not None:
            _client.close()
            _client = None
    with _url_cache_lock:
        _url_cache.clear()


def _url_key(client: Any, image_key: str) -> tuple[int, str, str, str]:
    return (id(client), settings.S3_IMAGE_BUCKET, settings.S3_IMAGE_ENDPOINT_URL, image_key)


def _lookup_cached_url(client: Any, image_key: str, now: float) -> str | None:
    key = _url_key(client, image_key)
    cached = _url_cache.get(key)
    if cached is not None and cached[1] > now:
        _url_cache.move_to_end(key)
        return cached[0]
    if cached is not None:
        _url_cache.pop(key, None)
    return None


def _evict_cached_url(image_key: str | None) -> None:
    if not image_key:
        return
    with _url_cache_lock:
        for key in [k for k in _url_cache if k[3] == image_key]:
            _url_cache.pop(key, None)


def owned_image_key(card: UserFlashcard) -> bool:
    if not card.image_key:
        return False
    prefix = f"user-images/{card.user_id.hex}/{card.id.hex}/"
    return bool(re.fullmatch(re.escape(prefix) + r"[0-9a-f]{32}\.(jpg|png)", card.image_key))


def _style_limit(style: str) -> dict[str, Any]:
    return _STYLE_LIMITS["sticker" if style == "sticker" else "photo"]


def prepare_image(data: bytes, crop: CropBox | None = None, *, style: str = "photo") -> bytes:
    limit = _style_limit(style)
    if not limit["gate"].acquire(blocking=False):
        raise CardImageError(limit["error_code"], 429)
    try:
        return _prepare_image(data, crop, style=style)
    finally:
        limit["gate"].release()


def _prepare_image(data: bytes, crop: CropBox | None = None, *, style: str = "photo") -> bytes:
    if not data:
        raise CardImageError("FILE_EMPTY")
    if len(data) > MAX_IMAGE_BYTES:
        raise CardImageError("IMAGE_TOO_LARGE", 413)
    raw_pixels = 0
    source: Image.Image | None = None
    image: Image.Image | None = None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            source = Image.open(io.BytesIO(data), formats=("JPEG", "PNG"))
            raw_format = source.format
            raw_pixels = source.width * source.height
            if raw_pixels > MAX_IMAGE_PIXELS:
                raise CardImageError("IMAGE_PIXEL_LIMIT_EXCEEDED", 413)
            target_max = 768 if style == "sticker" else 1600
            if raw_format == "JPEG":
                if crop is None:
                    cw, ch = float(source.width), float(source.height)
                else:
                    transposed = source.getexif().get(274) in {5, 6, 7, 8}
                    cw = source.width * (crop.height if transposed else crop.width)
                    ch = source.height * (crop.width if transposed else crop.height)
                # Subsample JPEG DCT blocks during decode so 12-20 MP photos avoid full RGBX bitmaps.
                if (scale := max(cw, ch) / target_max) >= 2.0:
                    source.draft(
                        "RGB",
                        (max(1, int(source.width / scale)), max(1, int(source.height / scale))),
                    )
            source.load()
            # Rekognition rotates JPEG EXIF coordinates but leaves PNG coordinates raw.
            if raw_format == "JPEG":
                ImageOps.exif_transpose(source, in_place=True)
            if crop is not None:
                w, h = source.size
                left, top = math.floor(crop.left * w), math.floor(crop.top * h)
                right = min(w, max(left + 1, math.ceil((crop.left + crop.width) * w)))
                bottom = min(h, max(top + 1, math.ceil((crop.top + crop.height) * h)))
                image = source.crop((left, top, right, bottom))
                source.close()
                source = None
            else:
                image = source
                source = None
            if raw_format == "PNG":
                ImageOps.exif_transpose(image, in_place=True)
            image.thumbnail((target_max, target_max), Image.Resampling.LANCZOS)
            has_alpha = image.mode in ("RGBA", "LA") or "transparency" in image.info
            image.info.clear()
            setattr(image, "_exif", None)
            output = io.BytesIO()
            if style == "sticker":
                if raw_pixels >= 1_000_000:
                    trim_memory()
                try:
                    cutout = sticker(image)
                except StickerError as exc:
                    raise CardImageError(str(exc), 503 if "MODEL" in str(exc) else 422) from exc
                try:
                    cutout.save(output, format="PNG", compress_level=6)
                finally:
                    if cutout is not image:
                        cutout.close()
                return output.getvalue()
            if has_alpha:
                rgba = image.convert("RGBA")
                clean = Image.new("RGB", rgba.size, "white")
                clean.paste(rgba, mask=rgba.getchannel("A"))
                rgba.close()
            else:
                clean = image if image.mode == "RGB" else image.convert("RGB")
            try:
                clean.save(output, format="JPEG", quality=85, optimize=True)
            finally:
                if clean is not image:
                    clean.close()
            return output.getvalue()
    except CardImageError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise CardImageError("IMAGE_PIXEL_LIMIT_EXCEEDED", 413) from exc
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        raise CardImageError("INVALID_IMAGE_DATA") from exc
    finally:
        if source is not None:
            source.close()
        if image is not None:
            image.close()
        if style != "sticker" and raw_pixels >= 1_000_000:
            trim_memory()


def _signed_url(card: UserFlashcard) -> str:
    if not owned_image_key(card):
        raise CardImageError("IMAGE_NOT_AVAILABLE", 404)
    assert card.image_key is not None
    client = _s3_client()
    now = time.monotonic()
    with _url_cache_lock:
        if cached := _lookup_cached_url(client, card.image_key, now):
            return cached
    try:
        url = client.generate_presigned_url(
            "get_object",
            Params={"Bucket": settings.S3_IMAGE_BUCKET, "Key": card.image_key},
            ExpiresIn=settings.S3_IMAGE_URL_TTL_SECONDS,
        )
    except (BotoCoreError, ClientError) as exc:
        raise CardImageError("IMAGE_STORAGE_UNAVAILABLE", 503) from exc
    key = _url_key(client, card.image_key)
    with _url_cache_lock:
        _url_cache[key] = (url, now + max(30.0, settings.S3_IMAGE_URL_TTL_SECONDS * 0.75))
        _url_cache.move_to_end(key)
        while len(_url_cache) > MAX_URL_CACHE_SIZE:
            _url_cache.popitem(last=False)
    return url


async def card_image_urls(cards: list[UserFlashcard]) -> dict[uuid.UUID, str]:
    if not settings.S3_IMAGE_BUCKET or not (owned := [c for c in cards if owned_image_key(c)]):
        return {}
    if _client is not None:
        now = time.monotonic()
        with _url_cache_lock:
            cached_urls = {
                card.id: hit
                for card in owned
                if card.image_key and (hit := _lookup_cached_url(_client, card.image_key, now))
            }
        if len(cached_urls) == len(owned):
            return cached_urls

    def sign() -> dict[uuid.UUID, str]:
        urls: dict[uuid.UUID, str] = {}
        for card in owned:
            try:
                urls[card.id] = _signed_url(card)
            except CardImageError:
                logger.warning("card_image_sign_failed")
        return urls

    return await asyncio.to_thread(sign)


async def _owned_card(user_id: uuid.UUID, card_id: uuid.UUID) -> UserFlashcard:
    card = await UserFlashcard.find_one({"_id": card_id, "user_id": user_id})
    if card is None:
        raise CardImageError("FLASHCARD_NOT_FOUND", 404)
    return card


async def get_card_image(user_id: uuid.UUID, card_id: uuid.UUID) -> CardImageResponse:
    card = await _owned_card(user_id, card_id)
    return CardImageResponse(
        image_url=await asyncio.to_thread(_signed_url, card),
        has_image=True,
        image_style=card_image_style(card.image_key),
    )


def _put_object(key: str, data: bytes) -> None:
    try:
        _s3_client().put_object(
            Bucket=settings.S3_IMAGE_BUCKET,
            Key=key,
            Body=data,
            ContentType="image/png" if key.endswith(".png") else "image/jpeg",
            CacheControl="private, max-age=300",
            ServerSideEncryption="AES256",
        )
    except (BotoCoreError, ClientError) as exc:
        raise CardImageError("IMAGE_STORAGE_UNAVAILABLE", 503) from exc


def _delete_object(card: UserFlashcard) -> None:
    if not owned_image_key(card):
        return
    try:
        client = _s3_client()
        if not settings.S3_IMAGE_ENDPOINT_URL:
            client.delete_object(Bucket=settings.S3_IMAGE_BUCKET, Key=card.image_key)
            return
        # Collect every page before issuing deletes so paginated listing finishes cleanly.
        pages = client.get_paginator("list_object_versions").paginate(
            Bucket=settings.S3_IMAGE_BUCKET, Prefix=card.image_key
        )
        versions = [
            item
            for page in pages
            for field in ("Versions", "DeleteMarkers")
            for item in page.get(field, [])
            if item["Key"] == card.image_key
        ]
        for item in versions:
            client.delete_object(
                Bucket=settings.S3_IMAGE_BUCKET, Key=card.image_key, VersionId=item["VersionId"]
            )
    except (BotoCoreError, ClientError) as exc:
        raise CardImageError("IMAGE_STORAGE_UNAVAILABLE", 503) from exc


async def _cleanup(card: UserFlashcard) -> None:
    if not owned_image_key(card):
        return
    _evict_cached_url(card.image_key)
    for attempt in range(3):
        try:
            await asyncio.to_thread(_delete_object, card)
            return
        except CardImageError:
            if attempt < 2:
                await asyncio.sleep(CLEANUP_RETRY_DELAY * (attempt + 1))
    logger.warning("card_image_cleanup_failed attempts=3 card_id=%s", card.id)


cleanup_card_image = _cleanup


async def _protected(operation: Coroutine[Any, Any, CardImageResponse]) -> CardImageResponse:
    task = asyncio.create_task(operation)
    _image_operations.add(task)

    def finished(job: asyncio.Task) -> None:
        _image_operations.discard(job)
        if not job.cancelled() and job.exception() is not None:
            logger.warning("card_image_operation_failed type=%s", type(job.exception()).__name__)

    task.add_done_callback(finished)
    return await asyncio.shield(task)


async def finish_image_operations() -> None:
    while _image_operations:
        await asyncio.gather(*list(_image_operations), return_exceptions=True)


async def _update_image_key(card: UserFlashcard, key: str | None) -> None:
    try:
        result = await UserFlashcard.find_one(
            {"_id": card.id, "user_id": card.user_id, "image_key": card.image_key}
        ).update({"$set": {"image_key": key}})
    except PyMongoError as exc:
        try:
            current = await _owned_card(card.user_id, card.id)
        except CardImageError as read_err:
            if read_err.status == 404:
                raise exc from read_err
            raise CardImageError("IMAGE_UPDATE_UNCERTAIN", 503) from exc
        except PyMongoError:
            raise CardImageError("IMAGE_UPDATE_UNCERTAIN", 503) from exc
        if current.image_key == key:
            return
        raise
    if result.matched_count != 1:
        raise CardImageError("IMAGE_UPDATE_CONFLICT", 409)


async def _replace_image(card: UserFlashcard, content: bytes, style: str) -> CardImageResponse:
    ext = "png" if style == "sticker" else "jpg"
    key = f"user-images/{card.user_id.hex}/{card.id.hex}/{uuid.uuid4().hex}.{ext}"
    updated = card.model_copy(update={"image_key": key})
    try:
        await asyncio.to_thread(_put_object, key, content)
        await _update_image_key(card, key)
    except Exception as exc:
        if not (isinstance(exc, CardImageError) and str(exc) == "IMAGE_UPDATE_UNCERTAIN"):
            await _cleanup(updated)
        raise
    await _cleanup(card)
    urls = await card_image_urls([updated])
    return CardImageResponse(image_url=urls.get(updated.id), has_image=True, image_style=style)


async def _prepare_image_bounded(
    data: bytes, crop: CropBox | None = None, *, style: str = "photo"
) -> bytes:
    loop = asyncio.get_running_loop()
    limit = _style_limit(style)
    semaphores = limit["semaphores"]
    for stale in [lp for lp in semaphores if lp.is_closed()]:
        semaphores.pop(stale, None)
    sem, waiters = semaphores.setdefault(loop, (asyncio.Semaphore(limit["concurrency"]), [0]))
    if sem.locked() and waiters[0] >= limit["max_waiters"]:
        raise CardImageError(limit["error_code"], 429)
    waiters[0] += 1
    try:
        await asyncio.wait_for(sem.acquire(), timeout=limit["timeout"])
    except TimeoutError as exc:
        raise CardImageError(limit["error_code"], 429) from exc
    finally:
        waiters[0] -= 1
    try:
        return await asyncio.to_thread(prepare_image, data, crop, style=style)
    finally:
        sem.release()


async def set_card_image(
    user_id: uuid.UUID,
    card_id: uuid.UUID,
    data: bytes,
    crop: CropBox | None = None,
    *,
    style: str = "photo",
) -> CardImageResponse:
    card = await _owned_card(user_id, card_id)
    if not settings.S3_IMAGE_BUCKET:
        raise CardImageError("IMAGE_STORAGE_NOT_CONFIGURED", 503)
    content = await _prepare_image_bounded(data, crop, style=style)
    del data
    return await _protected(_replace_image(card, content, style))


async def _remove_image(card: UserFlashcard) -> CardImageResponse:
    await _update_image_key(card, None)
    await _cleanup(card)
    return CardImageResponse()


async def delete_card_image(user_id: uuid.UUID, card_id: uuid.UUID) -> CardImageResponse:
    card = await _owned_card(user_id, card_id)
    return await _protected(_remove_image(card)) if card.image_key else CardImageResponse()
