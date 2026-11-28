from __future__ import annotations

import logging
from datetime import UTC, date, datetime

import redis.asyncio as aioredis
from beanie.odm.utils.encoder import Encoder
from pymongo import ReturnDocument

from app.models.setting import SystemSetting
from app.models.user import AccountTier, User
from app.services.system_setting_service import fetch_system_settings

logger = logging.getLogger(__name__)
_ENCODER = Encoder()


class QuotaExceededError(Exception):
    """Raise ở service layer, router tự convert sang HTTP 403."""

    pass


class MaintenanceModeError(Exception):
    """Raise khi hệ thống đang ở chế độ bảo trì."""

    pass


def effective_daily_quota(
    user: User, sys_settings: SystemSetting, today: date | None = None
) -> int:
    current_day = today if today is not None else datetime.now(UTC).date()
    tier_quota = (
        sys_settings.premium_daily_quota
        if user.account_tier == AccountTier.PREMIUM
        else sys_settings.free_daily_quota
    )
    if user.quota_reset_date is None:
        return tier_quota if user.account_tier == AccountTier.PREMIUM else user.daily_quota_left
    if user.quota_reset_date != current_day:
        return tier_quota
    return user.daily_quota_left


async def check_and_consume_quota(
    user: User, redis: aioredis.Redis, *, system_settings: SystemSetting | None = None
) -> None:
    """
    Kiểm tra bảo trì và khấu trừ hạn mức scan theo gói cước (Free & Premium).
    Lấy quota động từ SystemSetting (Admin có thể tăng giảm mà không cần restart).
    """
    sys_settings = system_settings if system_settings is not None else await fetch_system_settings()
    if sys_settings.maintenance_mode:
        raise MaintenanceModeError("MAINTENANCE_MODE")

    tier_daily_quota = (
        sys_settings.premium_daily_quota
        if user.account_tier == AccountTier.PREMIUM
        else sys_settings.free_daily_quota
    )

    # Keep the existing fail-closed policy when the scan cache is unavailable.
    await redis.ping()
    now = datetime.now(UTC)
    today = now.date()
    same_day = {"$eq": ["$quota_reset_date", today]}
    # Mongo is the single durable quota counter; stale User snapshots and Redis
    # eviction cannot reset a budget that another request has already consumed.
    remaining = {"$cond": [same_day, "$daily_quota_left", tier_daily_quota]}
    query = {"_id": user.id, "is_active": True, "$expr": {"$gt": [remaining, 0]}}
    update = [
        {
            "$set": {
                "daily_quota_left": {"$subtract": [remaining, 1]},
                "quota_reset_date": today,
                "updated_at": now,
            }
        }
    ]
    document = await User.get_motor_collection().find_one_and_update(
        _ENCODER.encode(query), _ENCODER.encode(update), return_document=ReturnDocument.AFTER
    )
    if document is None:
        raise QuotaExceededError("QUOTA_EXCEEDED")
    user.daily_quota_left = document["daily_quota_left"]
    user.quota_reset_date = today
    user.updated_at = now


async def refund_quota(user: User, *, system_settings: SystemSetting | None = None) -> None:
    """Hoàn lại 1 lượt quét trong ngày khi dịch vụ AI thượng nguồn gặp sự cố 502."""
    try:
        sys_settings = (
            system_settings if system_settings is not None else await fetch_system_settings()
        )
        cap = (
            sys_settings.premium_daily_quota
            if user.account_tier == AccountTier.PREMIUM
            else sys_settings.free_daily_quota
        )
        now = datetime.now(UTC)
        today = now.date()
        query = {
            "_id": user.id,
            "quota_reset_date": today,
            "daily_quota_left": {"$lt": cap},
        }
        update = {"$inc": {"daily_quota_left": 1}, "$set": {"updated_at": now}}
        document = await User.get_motor_collection().find_one_and_update(
            _ENCODER.encode(query), update, return_document=ReturnDocument.AFTER
        )
        if document is not None:
            user.daily_quota_left = document["daily_quota_left"]
    except Exception as exc:
        logger.warning("quota_refund_skipped type=%s", type(exc).__name__)
