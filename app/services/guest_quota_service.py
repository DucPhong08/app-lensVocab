from __future__ import annotations

import hashlib
import ipaddress
import logging
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any, Literal, cast

from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import settings
from app.models.setting import SystemSetting
from app.services.system_setting_service import fetch_system_settings

logger = logging.getLogger(__name__)


class GuestScanLimitError(Exception):
    pass


class AuthRateLimitError(Exception):
    pass


_GUEST_BUDGET_SCRIPT = """
local per_ip = tonumber(redis.call('GET', KEYS[1]) or '0')
local global_count = tonumber(redis.call('GET', KEYS[2]) or '0')
if per_ip >= tonumber(ARGV[1]) then return 1 end
if global_count >= tonumber(ARGV[2]) then return 2 end
if redis.call('EXISTS', KEYS[3]) == 1 then return 3 end
if redis.call('INCR', KEYS[1]) == 1 then redis.call('EXPIREAT', KEYS[1], ARGV[3]) end
if redis.call('INCR', KEYS[2]) == 1 then redis.call('EXPIREAT', KEYS[2], ARGV[3]) end
redis.call('SET', KEYS[3], '1', 'EX', ARGV[4])
return 0
"""
_WINDOW_LIMIT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[2]) end
if count > tonumber(ARGV[1]) then return 1 end
return 0
"""
_GUEST_ERRORS = {1: "GUEST_QUOTA_EXCEEDED", 2: "GUEST_CAP_REACHED", 3: "GUEST_SLOW_DOWN"}
GUEST_SELECTION_PER_MINUTE = 30
GUEST_SELECTION_WINDOW_SECONDS = 60

_AUTH_LIMITS: dict[str, tuple[int, int]] = {
    "login": (15, 60),
    "google": (15, 60),
    "register": (10, 300),
}
_MAX_FALLBACK_IPS = 2048
_REDIS_BACKOFF_SECONDS = 5.0
_auth_fallback_lock = Lock()
_auth_fallback_windows: OrderedDict[str, list[float]] = OrderedDict()
_redis_down_until: float = 0.0


def is_trusted_proxy(peer_host: str) -> bool:
    if not settings.TRUST_PROXY_HEADERS or not peer_host:
        return False
    try:
        peer = ipaddress.ip_address(peer_host)
    except ValueError:
        return False
    for entry in settings.TRUSTED_PROXIES.split(","):
        try:
            if peer in ipaddress.ip_network(entry.strip(), strict=False):
                return True
        except ValueError:
            continue
    return False


def client_ip(request: Request) -> str:
    try:
        peer = str(ipaddress.ip_address(request.client.host if request.client else ""))
    except ValueError as exc:
        raise GuestScanLimitError("CLIENT_IP_UNAVAILABLE") from exc
    raw = request.headers.get(settings.PROXY_CLIENT_IP_HEADER, "") if is_trusted_proxy(peer) else ""
    if not raw:
        return peer
    parts = raw.split(",")
    if len(raw) > 4096 or len(parts) > 20:
        raise GuestScanLimitError("CLIENT_IP_UNAVAILABLE")
    if settings.PROXY_CLIENT_IP_HEADER != "x-forwarded-for" and len(parts) != 1:
        raise GuestScanLimitError("CLIENT_IP_UNAVAILABLE")
    try:
        chain = [str(ipaddress.ip_address(item.strip())) for item in parts]
    except ValueError as exc:
        raise GuestScanLimitError("CLIENT_IP_UNAVAILABLE") from exc
    # Walk right-to-left only across verified proxies so spoofed left entries are ignored.
    for candidate in reversed(chain):
        if not is_trusted_proxy(peer):
            break
        peer = candidate
    return peer


def _ip_hash(request: Request) -> str:
    return hashlib.sha256(client_ip(request).encode("ascii")).hexdigest()


async def consume_guest_quota(
    request: Request, redis: Redis, *, system_settings: SystemSetting | None = None
) -> None:
    sys_cfg = system_settings or await fetch_system_settings()
    if sys_cfg.maintenance_mode:
        raise GuestScanLimitError("MAINTENANCE_MODE")
    addr = _ip_hash(request)
    now = datetime.now(UTC)
    day = now.strftime("%Y-%m-%d")
    expires_at = int(
        (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    )
    outcome = await cast(Any, redis).eval(
        _GUEST_BUDGET_SCRIPT,
        3,
        f"guest:scan:{day}:{addr}",
        f"guest:scan:global:{day}",
        f"guest:scan:burst:{addr}",
        settings.GUEST_DAILY_QUOTA,
        settings.GUEST_GLOBAL_DAILY_QUOTA,
        expires_at,
        settings.GUEST_SCAN_INTERVAL_SECONDS,
    )
    if outcome:
        raise GuestScanLimitError(_GUEST_ERRORS.get(outcome, "GUEST_SCAN_UNAVAILABLE"))


async def consume_guest_selection_quota(request: Request, redis: Redis) -> None:
    outcome = await cast(Any, redis).eval(
        _WINDOW_LIMIT_SCRIPT,
        1,
        f"guest:select:burst:{_ip_hash(request)}",
        GUEST_SELECTION_PER_MINUTE,
        GUEST_SELECTION_WINDOW_SECONDS,
    )
    if outcome:
        raise GuestScanLimitError("GUEST_SLOW_DOWN")


def reset_auth_rate_limits() -> None:
    global _redis_down_until
    with _auth_fallback_lock:
        _auth_fallback_windows.clear()
        _redis_down_until = 0.0


def _consume_fallback_window(key: str, limit: int, window_seconds: int) -> None:
    now = time.monotonic()
    cutoff = now - window_seconds
    with _auth_fallback_lock:
        timestamps = [ts for ts in _auth_fallback_windows.get(key, []) if ts > cutoff]
        over = len(timestamps) >= limit
        if not over:
            timestamps.append(now)
        _auth_fallback_windows[key] = timestamps
        _auth_fallback_windows.move_to_end(key)
        while len(_auth_fallback_windows) > _MAX_FALLBACK_IPS:
            _auth_fallback_windows.popitem(last=False)
        if over:
            raise AuthRateLimitError("TOO_MANY_AUTH_ATTEMPTS")


async def consume_auth_quota(
    request: Request, action: Literal["login", "register", "google"], redis: Redis
) -> None:
    global _redis_down_until
    try:
        identity = client_ip(request)
    except GuestScanLimitError:
        identity = f"local:{request.client.host if request.client else 'unknown'}"
    addr = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    limit, window_seconds = _AUTH_LIMITS[action]
    key = f"auth:rate:{action}:{addr}"
    if time.monotonic() < _redis_down_until:
        _consume_fallback_window(key, limit, window_seconds)
        return
    try:
        outcome = await cast(Any, redis).eval(_WINDOW_LIMIT_SCRIPT, 1, key, limit, window_seconds)
    except RedisError as exc:
        _redis_down_until = time.monotonic() + _REDIS_BACKOFF_SECONDS
        logger.debug("auth_rate_limit_redis_fallback type=%s", type(exc).__name__)
        _consume_fallback_window(key, limit, window_seconds)
        return
    if outcome:
        raise AuthRateLimitError("TOO_MANY_AUTH_ATTEMPTS")
