from __future__ import annotations

import asyncio

from app.models.flashcard import UserFlashcard
from app.models.review import ReviewLog
from app.models.setting import SystemSetting
from app.models.user import User
from app.models.word_set import WordSet
from app.schemas.auth import UserMeResponse
from app.schemas.user import PreferenceLimits, UpdatePreferencesRequest, UserPreferencesResponse
from app.services.avatar_service import avatar_url, owned_avatar_key
from app.services.card_image_service import cleanup_card_image, cleanup_image
from app.services.plus_trial_service import trial_eligible
from app.services.quota_service import effective_daily_quota
from app.services.system_setting_service import fetch_system_settings
from app.services.tier_service import (
    effective_preferences,
    resolve_tier_policy,
    review_goal,
    scan_settings,
    validate_user_preferences,
)


def _build_preferences_response(
    current_user: User, system_settings: SystemSetting
) -> UserPreferencesResponse:
    tier = current_user.account_tier
    policy = resolve_tier_policy(tier)
    return UserPreferencesResponse(
        preferences=effective_preferences(tier, current_user.preferences),
        account_tier=tier,
        **policy,
        effective_daily_review_goal=review_goal(current_user, system_settings),
        scan_settings=scan_settings(current_user, system_settings),
    )


async def read_preferences(current_user: User) -> UserPreferencesResponse:
    return _build_preferences_response(current_user, await fetch_system_settings())


async def read_preferences_and_quota(
    current_user: User,
) -> tuple[UserPreferencesResponse, int]:
    sys_settings = await fetch_system_settings()
    return (
        _build_preferences_response(current_user, sys_settings),
        effective_daily_quota(current_user, sys_settings),
    )


async def read_profile(current_user: User) -> UserMeResponse:
    preferences, quota_left = await read_preferences_and_quota(current_user)
    response = UserMeResponse.model_validate(current_user, from_attributes=True)
    return response.model_copy(
        update={
            "avatar_url": await avatar_url(current_user),
            "google_linked": bool(current_user.google_sub),
            "plus_trial_eligible": trial_eligible(current_user),
            "daily_quota_left": quota_left,
            "preferences": preferences.preferences,
            "scan_settings": preferences.scan_settings,
            "preference_limits": PreferenceLimits.model_validate(preferences.model_dump()),
        }
    )


async def update_preferences(
    current_user: User, body: UpdatePreferencesRequest
) -> UserPreferencesResponse:
    changes = body.model_dump(exclude_unset=True)
    if changes:
        tier = current_user.account_tier
        current = effective_preferences(tier, current_user.preferences)
        validate_user_preferences(tier, current.model_copy(update=changes))
        await current_user.set({f"preferences.{key}": value for key, value in changes.items()})
    return await read_preferences(current_user)


async def delete_account(current_user: User) -> dict[str, str]:
    cards_with_images = await UserFlashcard.find(
        {"user_id": current_user.id, "image_key": {"$ne": None}}
    ).to_list()
    await ReviewLog.find({"user_id": current_user.id}).delete()
    await WordSet.find({"user_id": current_user.id}).delete()
    await UserFlashcard.find({"user_id": current_user.id}).delete()
    await current_user.delete()
    await asyncio.gather(
        cleanup_image(owned_avatar_key(current_user)),
        *(cleanup_card_image(card) for card in cards_with_images),
        return_exceptions=True,
    )
    return {"message": "ACCOUNT_DELETED"}
