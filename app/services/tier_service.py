from __future__ import annotations

from typing import Any

from app.config import settings
from app.models.setting import SystemSetting
from app.models.user import AccountTier, User, UserPreferences
from app.schemas.vision import ScanSettings

# The first voice is the default one, whose audio is stored on the shared cards.
_PREMIUM_VOICES = list(
    dict.fromkeys([settings.POLLY_VOICE_ID, "Joanna", "Matthew", "Amy", "Brian", "Olivia"])
)
_BASE_POLICY: dict[str, Any] = {
    "allowed_voices": [settings.POLLY_VOICE_ID],
    "allowed_speeds": [0.75, 1.0, 1.25],
    "allow_neural_voice": settings.POLLY_ENGINE == "neural",
}
TIER_POLICIES: dict[AccountTier, dict[str, Any]] = {
    AccountTier.FREE: {**_BASE_POLICY, "max_daily_review_goal": 20},
    AccountTier.PREMIUM: {
        **_BASE_POLICY,
        "allowed_voices": _PREMIUM_VOICES,
        "max_daily_review_goal": 100,
    },
}


class TierPolicyViolation(ValueError):
    pass


def resolve_tier_policy(tier: AccountTier) -> dict[str, Any]:
    return TIER_POLICIES.get(tier, TIER_POLICIES[AccountTier.FREE])


def validate_voice(tier: AccountTier, voice_id: str) -> None:
    voices = resolve_tier_policy(tier)["allowed_voices"]
    if voice_id not in voices:
        raise TierPolicyViolation(
            f"Giọng đọc {voice_id} không thuộc gói {tier.value}. "
            f"Các giọng được phép: {', '.join(voices)}."
        )


def effective_preferences(tier: AccountTier, preferences: UserPreferences) -> UserPreferences:
    """Fall back to the default voice when the plan does not include the chosen one."""
    if preferences.preferred_voice_id in resolve_tier_policy(tier)["allowed_voices"]:
        return preferences
    return preferences.model_copy(update={"preferred_voice_id": settings.POLLY_VOICE_ID})


def validate_user_preferences(tier: AccountTier, preferences: UserPreferences) -> None:
    policy = resolve_tier_policy(tier)
    validate_voice(tier, preferences.preferred_voice_id)
    if preferences.voice_speed not in policy["allowed_speeds"]:
        speeds = ", ".join(f"{s}x" for s in policy["allowed_speeds"])
        raise TierPolicyViolation(
            f"Tốc độ phát âm {preferences.voice_speed}x không thuộc gói {tier.value}. "
            f"Các tốc độ được phép: {speeds}."
        )
    if preferences.daily_review_goal > policy["max_daily_review_goal"]:
        raise TierPolicyViolation(
            f"Mục tiêu ôn tập hàng ngày tối đa cho gói {tier.value} là "
            f"{policy['max_daily_review_goal']} từ."
        )


def review_goal(user: User, system_settings: SystemSetting) -> int:
    goal = (user.preferences or UserPreferences()).daily_review_goal
    cap = (
        system_settings.premium_daily_review_cap
        if user.account_tier == AccountTier.PREMIUM
        else system_settings.free_daily_review_cap
    )
    return min(goal, cap)


def scan_settings(user: User | None, system_settings: SystemSetting) -> ScanSettings:
    preferences = user.preferences if user and user.preferences else UserPreferences()
    raw = system_settings.vision_confidence_threshold
    # Legacy settings may store percentages (> 1); normalize to a 0..1 fraction.
    threshold = raw / 100 if raw > 1 else raw
    return ScanSettings(
        max_detected_objects=min(
            preferences.max_detected_objects, system_settings.max_detected_objects
        ),
        max_allowed_objects=system_settings.max_detected_objects,
        confidence_threshold=max(0, min(1, threshold)),
    )
