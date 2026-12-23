from __future__ import annotations

import calendar
from datetime import UTC, datetime

from beanie.odm.utils.encoder import Encoder
from pymongo import ReturnDocument

from app.models.user import AccountTier, User
from app.services.system_setting_service import fetch_system_settings
from app.services.tier_service import resolve_tier_policy

_encoder = Encoder()


class PlusTrialUnavailableError(ValueError):
    pass


def utc_time(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def next_month(value: datetime) -> datetime:
    value = utc_time(value)
    year, month = value.year + value.month // 12, value.month % 12 + 1
    return value.replace(
        year=year, month=month, day=min(value.day, calendar.monthrange(year, month)[1])
    )


def trial_eligible(user: User) -> bool:
    return (
        user.is_active
        and user.account_tier == AccountTier.FREE
        and user.plus_trial_started_at is None
        and user.plus_trial_expires_at is None
    )


def trial_active(user: User, now: datetime | None = None) -> bool:
    return bool(
        user.account_tier == AccountTier.PREMIUM
        and user.plus_trial_started_at
        and user.plus_trial_expires_at
        and utc_time(user.plus_trial_expires_at) > (now or datetime.now(UTC))
    )


async def activate_trial(user: User, *, now: datetime | None = None) -> User:
    current_time = utc_time(now) if now else datetime.now(UTC)
    if trial_active(user, current_time):
        return user
    if not trial_eligible(user):
        raise PlusTrialUnavailableError("PLUS_TRIAL_ALREADY_USED_OR_UNAVAILABLE")
    settings = await fetch_system_settings()
    today = current_time.date()
    bonus = max(0, settings.premium_daily_quota - settings.free_daily_quota)
    query = {
        "_id": user.id,
        "is_active": True,
        "account_tier": AccountTier.FREE,
        "plus_trial_started_at": None,
        "plus_trial_expires_at": None,
    }
    update = [
        {
            "$set": {
                "account_tier": AccountTier.PREMIUM,
                "plus_trial_started_at": current_time,
                "plus_trial_expires_at": next_month(current_time),
                "updated_at": current_time,
                "quota_reset_date": today,
                "daily_quota_left": {
                    "$cond": [
                        {"$eq": ["$quota_reset_date", today]},
                        {
                            "$min": [
                                settings.premium_daily_quota,
                                {"$add": ["$daily_quota_left", bonus]},
                            ]
                        },
                        settings.premium_daily_quota,
                    ]
                },
            }
        }
    ]
    document = await User.get_motor_collection().find_one_and_update(
        _encoder.encode(query), _encoder.encode(update), return_document=ReturnDocument.AFTER
    )
    latest = await User.get(user.id)
    if latest is None or not latest.is_active:
        raise PlusTrialUnavailableError("PLUS_TRIAL_ALREADY_USED_OR_UNAVAILABLE")
    if document is None and not trial_active(latest, current_time):
        raise PlusTrialUnavailableError("PLUS_TRIAL_ALREADY_USED_OR_UNAVAILABLE")
    return latest


async def expire_trial(user: User, *, now: datetime | None = None) -> User:
    current_time = utc_time(now) if now else datetime.now(UTC)
    if (
        user.account_tier != AccountTier.PREMIUM
        or user.plus_trial_started_at is None
        or user.plus_trial_expires_at is None
        or utc_time(user.plus_trial_expires_at) > current_time
    ):
        return user
    settings = await fetch_system_settings()
    today = current_time.date()
    bonus = max(0, settings.premium_daily_quota - settings.free_daily_quota)
    update = [
        {
            "$set": {
                "account_tier": AccountTier.FREE,
                "updated_at": current_time,
                "quota_reset_date": today,
                "daily_quota_left": {
                    "$cond": [
                        {"$eq": ["$quota_reset_date", today]},
                        {
                            "$max": [
                                0,
                                {
                                    "$min": [
                                        settings.free_daily_quota,
                                        {"$subtract": ["$daily_quota_left", bonus]},
                                    ]
                                },
                            ]
                        },
                        settings.free_daily_quota,
                    ]
                },
                "preferences.daily_review_goal": {
                    "$min": [
                        "$preferences.daily_review_goal",
                        resolve_tier_policy(AccountTier.FREE)["max_daily_review_goal"],
                    ]
                },
            }
        }
    ]
    await User.get_motor_collection().find_one_and_update(
        _encoder.encode(
            {
                "_id": user.id,
                "account_tier": AccountTier.PREMIUM,
                "plus_trial_expires_at": {"$lte": current_time},
                "plus_trial_started_at": {"$ne": None},
            }
        ),
        _encoder.encode(update),
        return_document=ReturnDocument.AFTER,
    )
    return await User.get(user.id) or user
