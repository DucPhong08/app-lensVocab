from __future__ import annotations

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile

from app.dependencies.auth import get_current_user
from app.models.user import User
from app.routers.vision import image_http_error, read_validated_image
from app.schemas.auth import UserMeResponse
from app.schemas.user import (
    AvatarResponse,
    UpdatePreferencesRequest,
    UpdateProfileRequest,
    UserPreferencesResponse,
)
from app.services.auth_service import EmailAlreadyRegisteredError
from app.services.avatar_service import delete_avatar, set_avatar
from app.services.image_codec import CardImageError
from app.services.plus_trial_service import PlusTrialUnavailableError, activate_trial
from app.services.tier_service import TierPolicyViolation
from app.services.user_service import (
    delete_account,
    read_preferences,
    read_profile,
    update_preferences,
    update_profile,
)

router = APIRouter()


@router.post(
    "/users/me/plus-trial",
    response_model=UserMeResponse,
    summary="Activate a one-month Plus trial without payment or automatic renewal",
)
async def activate_my_plus_trial(current_user: User = Depends(get_current_user)) -> UserMeResponse:
    try:
        user = await activate_trial(current_user)
    except PlusTrialUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await read_profile(user)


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


@router.put(
    "/users/me/avatar",
    response_model=AvatarResponse,
    summary="Upload or replace the profile photo",
)
async def upload_my_avatar(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
) -> AvatarResponse:
    try:
        return await set_avatar(current_user, await read_validated_image(file))
    except CardImageError as exc:
        raise image_http_error(exc) from exc


@router.delete(
    "/users/me/avatar", response_model=AvatarResponse, summary="Remove the profile photo"
)
async def remove_my_avatar(current_user: User = Depends(get_current_user)) -> AvatarResponse:
    try:
        return await delete_avatar(current_user)
    except CardImageError as exc:
        raise image_http_error(exc) from exc


@router.patch(
    "/users/me",
    response_model=UserMeResponse,
    summary="Update display name and recovery email",
)
async def update_my_profile(
    body: UpdateProfileRequest, current_user: User = Depends(get_current_user)
) -> UserMeResponse:
    try:
        return await update_profile(current_user, body)
    except EmailAlreadyRegisteredError as exc:
        raise HTTPException(status_code=400, detail="EMAIL_ALREADY_REGISTERED") from exc


@router.delete("/users/me", summary="Delete current account and all owned study data")
async def delete_my_account(current_user: User = Depends(get_current_user)) -> dict[str, str]:
    return await delete_account(current_user)
