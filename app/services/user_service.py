from __future__ import annotations

import asyncio

from app.config import settings
from app.models.flashcard import UserFlashcard
from app.models.review import ReviewLog
from app.models.setting import SystemSetting
from app.models.user import User
from app.schemas.user import UpdatePreferencesRequest, UserPreferencesResponse
from app.services.card_image_service import cleanup_card_image
from app.services.quota_service import effective_daily_quota
from app.services.scan_settings_service import scan_settings
from app.services.system_setting_service import fetch_system_settings
from app.services.tier_service import resolve_tier_policy, review_goal, validate_user_preferences


def _build_preferences_response(
    current_user: User, system_settings: SystemSetting
) -> UserPreferencesResponse:
    policy = resolve_tier_policy(current_user.account_tier)
    return UserPreferencesResponse(
        preferences=current_user.preferences.model_copy(
            update={"preferred_voice_id": settings.POLLY_VOICE_ID}
        ),
        account_tier=current_user.account_tier,
        allowed_voices=policy["allowed_voices"],
        allowed_speeds=policy["allowed_speeds"],
        allow_neural_voice=policy["allow_neural_voice"],
        max_daily_review_goal=policy["max_daily_review_goal"],
        effective_daily_review_goal=review_goal(current_user, system_settings),
        scan_settings=scan_settings(current_user, system_settings),
    )


async def read_preferences(current_user: User) -> UserPreferencesResponse:
    """Lấy thiết lập học tập cá nhân và danh sách quyền lợi theo gói cước."""
    system_settings = await fetch_system_settings()
    return _build_preferences_response(current_user, system_settings)


async def read_preferences_and_quota(
    current_user: User,
) -> tuple[UserPreferencesResponse, int]:
    system_settings = await fetch_system_settings()
    return (
        _build_preferences_response(current_user, system_settings),
        effective_daily_quota(current_user, system_settings),
    )


async def update_preferences(
    current_user: User, body: UpdatePreferencesRequest
) -> UserPreferencesResponse:
    """Cập nhật thiết lập học tập cá nhân và kiểm tra quyền lợi gói cước."""
    changes = body.model_dump(exclude_unset=True)
    if changes:
        proposed = current_user.preferences.model_copy(
            update={"preferred_voice_id": settings.POLLY_VOICE_ID, **changes}
        )
        validate_user_preferences(current_user.account_tier, proposed)
        # Beanie refreshes current_user with the document returned by this atomic update.
        await current_user.set({f"preferences.{key}": value for key, value in changes.items()})
    return await read_preferences(current_user)


async def delete_account(current_user: User) -> dict[str, str]:
    """Xóa vĩnh viễn tài khoản người dùng, lịch sử ôn tập, thẻ cá nhân và ảnh S3/B2."""
    cards_with_images = await UserFlashcard.find(
        {"user_id": current_user.id, "image_key": {"$ne": None}}
    ).to_list()
    await ReviewLog.find({"user_id": current_user.id}).delete()
    await UserFlashcard.find({"user_id": current_user.id}).delete()
    await current_user.delete()
    if cards_with_images:
        await asyncio.gather(
            *(cleanup_card_image(card) for card in cards_with_images),
            return_exceptions=True,
        )
    return {"message": "ACCOUNT_DELETED"}
