from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException

from app.dependencies.auth import get_current_user
from app.models.user import User
from app.schemas.word_set import (
    CreateWordSetRequest,
    DeleteWordSetResponse,
    UpdateWordSetRequest,
    WordSetResponse,
)
from app.services.word_set_service import (
    WordSetLimitError,
    WordSetNotFoundError,
    create_word_set,
    delete_word_set,
    list_word_sets,
    update_word_set,
)

router = APIRouter()


@router.get("/word-sets", response_model=list[WordSetResponse], summary="List the user's word sets")
async def get_word_sets(current_user: User = Depends(get_current_user)) -> list[WordSetResponse]:
    return await list_word_sets(current_user.id)


@router.post(
    "/word-sets",
    response_model=WordSetResponse,
    status_code=201,
    summary="Create a word set from saved flashcards",
)
async def post_word_set(
    body: CreateWordSetRequest, current_user: User = Depends(get_current_user)
) -> WordSetResponse:
    try:
        return await create_word_set(current_user.id, body)
    except WordSetLimitError as exc:
        raise HTTPException(status_code=409, detail="WORD_SET_LIMIT_REACHED") from exc


@router.patch(
    "/word-sets/{word_set_id}",
    response_model=WordSetResponse,
    summary="Rename a word set or replace its flashcards",
)
async def patch_word_set(
    word_set_id: uuid.UUID,
    body: UpdateWordSetRequest,
    current_user: User = Depends(get_current_user),
) -> WordSetResponse:
    try:
        return await update_word_set(current_user.id, word_set_id, body)
    except WordSetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="WORD_SET_NOT_FOUND") from exc


@router.delete(
    "/word-sets/{word_set_id}",
    response_model=DeleteWordSetResponse,
    summary="Delete a word set and keep its flashcards",
)
async def remove_word_set(
    word_set_id: uuid.UUID, current_user: User = Depends(get_current_user)
) -> DeleteWordSetResponse:
    try:
        await delete_word_set(current_user.id, word_set_id)
    except WordSetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="WORD_SET_NOT_FOUND") from exc
    return DeleteWordSetResponse(deleted=True)
