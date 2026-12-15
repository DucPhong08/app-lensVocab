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
    pass


class MaintenanceModeError(Exception):
    pass


def _tier_daily_quota(user: User, sys_settings: SystemSetting) -> int:
    return (
        sys_settings.premium_daily_quota
        if user.account_tier == AccountTier.PREMIUM
        else sys_settings.free_daily_quota
    )


def effective_daily_quota(
    user: User, sys_settings: SystemSetting, today: date | None = None
) -> int:
    current_day = today if today is not None else datetime.now(UTC).date()
    tier_quota = _tier_daily_quota(user, sys_settings)
    if user.quota_reset_date is None:
        return tier_quota if user.account_tier == AccountTier.PREMIUM else user.daily_quota_left
    return tier_quota if user.quota_reset_date != current_day else user.daily_quota_left


async def check_and_consume_quota(
    user: User, redis: aioredis.Redis, *, system_settings: SystemSetting | None = None
) -> None:
    sys_settings = system_settings or await fetch_system_settings()
    if sys_settings.maintenance_mode:
        raise MaintenanceModeError("MAINTENANCE_MODE")

    # Fail closed if the scan cache is unreachable before charging durable Mongo quota.
    await redis.ping()
    now = datetime.now(UTC)
    today = now.date()
    remaining = {
        "$cond": [
            {"$eq": ["$quota_reset_date", today]},
            "$daily_quota_left",
            _tier_daily_quota(user, sys_settings),
        ]
    }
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
    doc = await User.get_motor_collection().find_one_and_update(
        _ENCODER.encode(query), _ENCODER.encode(update), return_document=ReturnDocument.AFTER
    )
    if doc is None:
        raise QuotaExceededError("QUOTA_EXCEEDED")
    user.daily_quota_left = doc["daily_quota_left"]
    user.quota_reset_date = today
    user.updated_at = now


async def refund_quota(user: User, *, system_settings: SystemSetting | None = None) -> None:
    try:
        sys_settings = system_settings or await fetch_system_settings()
        now = datetime.now(UTC)
        query = {
            "_id": user.id,
            "quota_reset_date": now.date(),
            "daily_quota_left": {"$lt": _tier_daily_quota(user, sys_settings)},
        }
        doc = await User.get_motor_collection().find_one_and_update(
            _ENCODER.encode(query),
            {"$inc": {"daily_quota_left": 1}, "$set": {"updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        if doc is not None:
            user.daily_quota_left = doc["daily_quota_left"]
    except Exception as exc:
        logger.warning("quota_refund_skipped type=%s", type(exc).__name__)
