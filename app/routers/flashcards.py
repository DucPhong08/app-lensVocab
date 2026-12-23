from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import ValidationError
from redis.exceptions import RedisError

from app.dependencies.auth import get_current_user
from app.models.user import User
from app.redis_client import get_redis
from app.routers.vision import image_http_error, read_validated_image
from app.schemas.flashcard import (
    AudioPart,
    CardImageResponse,
    ConfirmFlashcardRequest,
    CropBox,
    DeleteFlashcardResponse,
    FlashcardAudioResponse,
    FlashcardItemResponse,
    FlashcardPageResponse,
)
from app.services.card_image_service import (
    CardImageError,
    delete_card_image,
    get_card_image,
    set_card_image,
)
from app.services.flashcard_service import (
    CardAudioNotFoundError,
    CardAudioUnavailableError,
    DraftExpiredError,
    FlashcardDeleteNotFoundError,
    confirm_card,
    delete_card,
    get_card_audio,
    list_card_page,
    list_cards,
)
from app.services.tier_service import TierPolicyViolation, validate_voice
from app.services.word_set_service import WordSetNotFoundError

router = APIRouter()


@router.post(
    "/flashcards/confirm",
    response_model=FlashcardItemResponse,
    summary="Confirm and save a scanned vocabulary draft",
)
async def confirm_flashcard(
    body: ConfirmFlashcardRequest,
    current_user: User = Depends(get_current_user),
) -> FlashcardItemResponse:
    try:
        return await confirm_card(current_user.id, body, get_redis())
    except DraftExpiredError as exc:
        raise HTTPException(status_code=409, detail="DRAFT_EXPIRED") from exc
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="REDIS_CONNECTION_FAILED") from exc


@router.get(
    "/flashcards",
    response_model=list[FlashcardItemResponse],
    summary="List flashcards (bounded legacy array)",
)
async def list_user_flashcards(
    current_user: User = Depends(get_current_user),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> list[FlashcardItemResponse]:
    return await list_cards(current_user.id, limit=limit, offset=offset)


@router.get(
    "/flashcards/page",
    response_model=FlashcardPageResponse,
    summary="List paginated flashcards with optional search, review and word set filters",
)
async def get_flashcard_page(
    current_user: User = Depends(get_current_user),
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    q: str | None = Query(None, max_length=100),
    review_filter: Literal["all", "new", "reviewed"] = Query("all", alias="filter"),
    word_set_id: uuid.UUID | None = Query(None),
) -> FlashcardPageResponse:
    try:
        return await list_card_page(
            current_user.id,
            limit=limit,
            offset=offset,
            q=q,
            review_filter=review_filter,
            word_set_id=word_set_id,
        )
    except WordSetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="WORD_SET_NOT_FOUND") from exc


@router.delete(
    "/flashcards/{user_flashcard_id}",
    response_model=DeleteFlashcardResponse,
    summary="Delete a saved flashcard and its personal image",
)
async def delete_user_flashcard(
    user_flashcard_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
) -> DeleteFlashcardResponse:
    try:
        return await delete_card(current_user.id, user_flashcard_id)
    except FlashcardDeleteNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get(
    "/flashcards/{user_flashcard_id}/audio",
    response_model=FlashcardAudioResponse,
    summary="Fetch word or example audio for an owned flashcard, generating it when missing",
)
async def get_flashcard_audio(
    user_flashcard_id: uuid.UUID,
    part: AudioPart = Query("word"),
    voice: str | None = Query(None, max_length=32),
    current_user: User = Depends(get_current_user),
) -> FlashcardAudioResponse:
    try:
        if voice:
            validate_voice(current_user.account_tier, voice)
        return await get_card_audio(current_user.id, user_flashcard_id, part, voice)
    except TierPolicyViolation as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except CardAudioNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CardAudioUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.put(
    "/flashcards/{user_flashcard_id}/image",
    response_model=CardImageResponse,
    summary="Upload or replace a personal photo or sticker on a flashcard",
)
async def upload_flashcard_image(
    user_flashcard_id: uuid.UUID,
    file: UploadFile = File(...),
    crop: str | None = Form(None, max_length=512),
    style: Literal["photo", "sticker"] = Form("photo"),
    current_user: User = Depends(get_current_user),
) -> CardImageResponse:
    try:
        box = CropBox.model_validate_json(crop) if crop else None
    except ValidationError as exc:
        await file.close()
        raise HTTPException(status_code=400, detail="INVALID_CROP_BOX") from exc
    try:
        return await set_card_image(
            current_user.id,
            user_flashcard_id,
            await read_validated_image(file),
            box,
            style=style,
        )
    except CardImageError as exc:
        raise image_http_error(exc) from exc


@router.get(
    "/flashcards/{user_flashcard_id}/image",
    response_model=CardImageResponse,
    summary="Get a fresh signed URL for a flashcard image",
)
async def flashcard_image(
    user_flashcard_id: uuid.UUID, current_user: User = Depends(get_current_user)
) -> CardImageResponse:
    try:
        return await get_card_image(current_user.id, user_flashcard_id)
    except CardImageError as exc:
        raise image_http_error(exc) from exc


@router.delete(
    "/flashcards/{user_flashcard_id}/image",
    response_model=CardImageResponse,
    summary="Remove a personal image from a flashcard",
)
async def remove_flashcard_image(
    user_flashcard_id: uuid.UUID, current_user: User = Depends(get_current_user)
) -> CardImageResponse:
    try:
        return await delete_card_image(current_user.id, user_flashcard_id)
    except CardImageError as exc:
        raise image_http_error(exc) from exc
