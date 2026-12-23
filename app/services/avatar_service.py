from __future__ import annotations

import asyncio
import logging
import re
import uuid

from app.config import settings
from app.models.user import User
from app.schemas.user import AvatarResponse
from app.services.card_image_service import (
    cleanup_image,
    prepare_image_bounded,
    protected,
    put_object,
    signed_url,
)
from app.services.image_codec import CardImageError

logger = logging.getLogger(__name__)


def owned_avatar_key(user: User) -> str | None:
    """Return the avatar key only when it points inside this user's own folder."""
    pattern = rf"user-avatars/{user.id.hex}/[0-9a-f]{{32}}\.jpg"
    return user.avatar_key if re.fullmatch(pattern, user.avatar_key or "") else None


async def avatar_url(user: User) -> str | None:
    key = owned_avatar_key(user)
    if key is None or not settings.S3_IMAGE_BUCKET:
        return None
    try:
        return await asyncio.to_thread(signed_url, key)
    except CardImageError:
        # A storage problem must not block the profile; the app shows the initial instead.
        logger.warning("avatar_sign_failed")
        return None


async def _swap_avatar(user: User, key: str | None) -> None:
    result = await User.find_one({"_id": user.id, "avatar_key": user.avatar_key}).update(
        {"$set": {"avatar_key": key}}
    )
    if result.matched_count != 1:
        raise CardImageError("IMAGE_UPDATE_CONFLICT", 409)


async def _replace_avatar(user: User, content: bytes) -> AvatarResponse:
    old_key = owned_avatar_key(user)
    key = f"user-avatars/{user.id.hex}/{uuid.uuid4().hex}.jpg"
    try:
        await asyncio.to_thread(put_object, key, content)
        await _swap_avatar(user, key)
    except CardImageError:
        # Only known failures: after an unclear database error the new key may be in use.
        await cleanup_image(key)
        raise
    await cleanup_image(old_key)
    return AvatarResponse(avatar_url=await avatar_url(user.model_copy(update={"avatar_key": key})))


async def set_avatar(user: User, data: bytes) -> AvatarResponse:
    if not settings.S3_IMAGE_BUCKET:
        raise CardImageError("IMAGE_STORAGE_NOT_CONFIGURED", 503)
    content = await prepare_image_bounded(data, style="avatar")
    return await protected(_replace_avatar(user, content))


async def _remove_avatar(user: User) -> AvatarResponse:
    await _swap_avatar(user, None)
    await cleanup_image(owned_avatar_key(user))
    return AvatarResponse()


async def delete_avatar(user: User) -> AvatarResponse:
    return await protected(_remove_avatar(user)) if user.avatar_key else AvatarResponse()
