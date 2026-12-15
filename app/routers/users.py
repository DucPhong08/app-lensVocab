from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from app.dependencies.auth import get_current_user
from app.models.user import User
from app.schemas.user import UpdatePreferencesRequest, UserPreferencesResponse
from app.services.tier_service import TierPolicyViolation
from app.services.user_service import delete_account, read_preferences, update_preferences

router = APIRouter()


@router.get(
    "/users/me/preferences",
    response_model=UserPreferencesResponse,
    summary="Get personal learning preferences and tier limits",
)
async def get_my_preferences(
    current_user: User = Depends(get_current_user),
) -> UserPreferencesResponse:
    return await read_preferences(current_user)


@router.patch(
    "/users/me/preferences",
    response_model=UserPreferencesResponse,
    summary="Update personal learning preferences",
)
async def update_my_preferences(
    body: UpdatePreferencesRequest,
    current_user: User = Depends(get_current_user),
) -> UserPreferencesResponse:
    try:
        return await update_preferences(current_user, body)
    except TierPolicyViolation as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.delete("/users/me", summary="Delete current account and all owned study data")
async def delete_my_account(current_user: User = Depends(get_current_user)) -> dict[str, str]:
    return await delete_account(current_user)
