from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import smtplib
import ssl
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any, cast

from redis.asyncio import Redis

from app.config import settings
from app.models.user import User
from app.schemas.auth import ForgotPasswordResponse
from app.services.auth_service import UserInactiveError, hash_password


class EmailNotRegisteredError(Exception):
    pass


class PasswordResetNotConfiguredError(Exception):
    pass


class PasswordResetDeliveryError(Exception):
    pass


class InvalidOrExpiredOtpError(Exception):
    pass


class OtpTooManyAttemptsError(Exception):
    pass


MAX_OTP_ATTEMPTS = 5

# Returns 0 = no code, 1 = match (code consumed), 2 = locked out, 3 = wrong code.
_CONSUME_OTP_SCRIPT = """
local stored = redis.call('GET', KEYS[1])
if not stored then return 0 end
local tries = redis.call('INCR', KEYS[2])
if tries == 1 then
  local ttl = redis.call('TTL', KEYS[1])
  if ttl > 0 then redis.call('EXPIRE', KEYS[2], ttl) else redis.call('EXPIRE', KEYS[2], 600) end
end
if tries > tonumber(ARGV[1]) then
  redis.call('DEL', KEYS[1], KEYS[2])
  return 2
end
if stored == ARGV[2] then
  redis.call('DEL', KEYS[1], KEYS[2])
  return 1
end
if tries >= tonumber(ARGV[1]) then
  redis.call('DEL', KEYS[1], KEYS[2])
  return 2
end
return 3
"""


def _keys(email: str) -> tuple[str, str]:
    return f"auth:pwd_reset:{email}", f"auth:pwd_reset_tries:{email}"


def _otp_digest(email: str, otp: str) -> str:
    # Only a keyed digest is stored, so a Redis leak does not reveal usable codes.
    key = settings.SECRET_KEY.encode("utf-8")
    return hmac.new(key, f"{email}:{otp}".encode(), hashlib.sha256).hexdigest()


def _smtp_configured() -> bool:
    return bool(settings.SMTP_HOST.strip())


def _send_otp_email(to_email: str, otp: str, ttl_minutes: int) -> None:
    message = EmailMessage()
    message["Subject"] = "LensVocab password reset code"
    message["From"] = (
        settings.SMTP_FROM_EMAIL.strip() or settings.SMTP_USER.strip() or "noreply@lensvocab.app"
    )
    message["To"] = to_email
    message.set_content(
        f"Your LensVocab password reset code is {otp}.\n"
        f"It expires in {ttl_minutes} minutes. If you did not request it, ignore this email."
    )
    host = settings.SMTP_HOST.strip()
    if settings.SMTP_PORT == 465:
        client: smtplib.SMTP = smtplib.SMTP_SSL(
            host, settings.SMTP_PORT, timeout=15, context=ssl.create_default_context()
        )
    else:
        client = smtplib.SMTP(host, settings.SMTP_PORT, timeout=15)
    with client:
        if settings.SMTP_PORT != 465:
            client.starttls(context=ssl.create_default_context())
        if settings.SMTP_USER.strip():
            client.login(settings.SMTP_USER.strip(), settings.SMTP_PASSWORD)
        client.send_message(message)


async def _store_otp(redis: Redis, email: str) -> str:
    otp = f"{secrets.randbelow(1_000_000):06d}"
    code_key, tries_key = _keys(email)
    await redis.set(code_key, _otp_digest(email, otp), ex=settings.PASSWORD_RESET_OTP_TTL_SECONDS)
    await redis.delete(tries_key)
    return otp


async def request_password_reset(email: str, redis: Redis) -> ForgotPasswordResponse:
    email = email.strip().lower()
    smtp_ready = _smtp_configured()
    ttl = settings.PASSWORD_RESET_OTP_TTL_SECONDS
    if not smtp_ready and not settings.PASSWORD_RESET_DEMO_OTP:
        raise PasswordResetNotConfiguredError("PASSWORD_RESET_NOT_CONFIGURED")
    user = await User.find_one({"email": email})

    if not smtp_ready:
        # Demo mode: the code is returned to the caller, so unknown emails are reported openly.
        if user is None:
            raise EmailNotRegisteredError("EMAIL_NOT_REGISTERED")
        if not user.is_active:
            raise UserInactiveError("USER_INACTIVE")
        otp = await _store_otp(redis, email)
        return ForgotPasswordResponse(expires_in=ttl, demo_otp=otp)

    # Real email: always answer the same way so the endpoint cannot be used to find accounts.
    if user is not None and user.is_active:
        otp = await _store_otp(redis, email)
        try:
            await asyncio.to_thread(_send_otp_email, email, otp, max(1, ttl // 60))
        except (OSError, smtplib.SMTPException) as exc:
            await redis.delete(*_keys(email))
            raise PasswordResetDeliveryError("PASSWORD_RESET_DELIVERY_FAILED") from exc
    return ForgotPasswordResponse(expires_in=ttl)


async def confirm_password_reset(email: str, otp: str, new_password: str, redis: Redis) -> None:
    email = email.strip().lower()
    outcome = await cast(Any, redis).eval(
        _CONSUME_OTP_SCRIPT,
        2,
        *_keys(email),
        MAX_OTP_ATTEMPTS,
        _otp_digest(email, otp.strip()),
    )
    if outcome == 2:
        raise OtpTooManyAttemptsError("OTP_TOO_MANY_ATTEMPTS")
    if outcome != 1:
        raise InvalidOrExpiredOtpError("INVALID_OR_EXPIRED_OTP")
    user = await User.find_one({"email": email})
    if user is None:
        raise InvalidOrExpiredOtpError("INVALID_OR_EXPIRED_OTP")
    if not user.is_active:
        raise UserInactiveError("USER_INACTIVE")
    hashed = await asyncio.to_thread(hash_password, new_password)
    await user.set({"hashed_password": hashed, "updated_at": datetime.now(UTC)})
