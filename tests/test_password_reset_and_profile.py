from __future__ import annotations

import os
import unittest
import uuid
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", "local-password-reset-test-secret-not-for-production")

from app.config import settings  # noqa: E402
from app.models.user import User  # noqa: E402
from app.schemas.user import UpdateProfileRequest  # noqa: E402
from app.services import password_reset_service as service  # noqa: E402
from app.services import user_service  # noqa: E402
from app.services.auth_service import (  # noqa: E402
    EmailAlreadyRegisteredError,
    UserInactiveError,
    hash_password,
    verify_password,
)


class FakeRedis:
    """In-memory Redis whose eval() mirrors the documented outcomes of the OTP Lua script."""

    def __init__(self) -> None:
        self.data: dict[str, object] = {}

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def delete(self, *keys):
        for key in keys:
            self.data.pop(key, None)

    async def eval(self, script, numkeys, code_key, tries_key, max_tries, digest):
        stored = self.data.get(code_key)
        if stored is None:
            return 0
        tries = int(self.data.get(tries_key, 0)) + 1
        self.data[tries_key] = tries
        if tries > max_tries:
            await self.delete(code_key, tries_key)
            return 2
        if stored == digest:
            await self.delete(code_key, tries_key)
            return 1
        if tries >= max_tries:
            await self.delete(code_key, tries_key)
            return 2
        return 3


class FakeUser:
    def __init__(self, email: str, *, active: bool = True) -> None:
        self.id = uuid.uuid4()
        self.email = email
        self.is_active = active
        self.display_name: str | None = None
        self.hashed_password = hash_password("old-password")

    async def set(self, changes):
        self.__dict__.update(changes)


class PasswordResetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.redis = FakeRedis()
        self.users = {
            "a@example.com": FakeUser("a@example.com"),
            "off@example.com": FakeUser("off@example.com", active=False),
        }
        self.sent: list[tuple[str, str]] = []

        async def find_one(query):
            if "_id" in query:
                excluded = query["_id"]["$ne"]
                return next(
                    (
                        u
                        for u in self.users.values()
                        if u.email == query["email"] and u.id != excluded
                    ),
                    None,
                )
            return self.users.get(query.get("email"))

        for patcher in (
            patch.object(User, "find_one", find_one),
            patch.object(settings, "SMTP_HOST", ""),
            patch.object(settings, "PASSWORD_RESET_DEMO_OTP", True),
            patch.object(
                service, "_send_otp_email", lambda to, otp, minutes: self.sent.append((to, otp))
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_demo_mode_returns_code_and_stores_only_a_digest(self):
        result = await service.request_password_reset(" A@Example.com ", self.redis)
        self.assertEqual(len(result.demo_otp), 6)
        self.assertTrue(result.demo_otp.isdigit())
        stored = self.redis.data["auth:pwd_reset:a@example.com"]
        self.assertEqual(stored, service._otp_digest("a@example.com", result.demo_otp))
        self.assertNotIn(result.demo_otp, self.redis.data.values())

    async def test_demo_mode_rejects_unknown_and_inactive_accounts(self):
        with self.assertRaises(service.EmailNotRegisteredError):
            await service.request_password_reset("none@example.com", self.redis)
        with self.assertRaises(UserInactiveError):
            await service.request_password_reset("off@example.com", self.redis)

    async def test_demo_mode_disabled_without_smtp_is_not_configured(self):
        with patch.object(settings, "PASSWORD_RESET_DEMO_OTP", False):
            with self.assertRaises(service.PasswordResetNotConfiguredError):
                await service.request_password_reset("a@example.com", self.redis)

    async def test_smtp_mode_does_not_reveal_unknown_emails(self):
        with patch.object(settings, "SMTP_HOST", "smtp.example.com"):
            unknown = await service.request_password_reset("none@example.com", self.redis)
            self.assertIsNone(unknown.demo_otp)
            self.assertEqual(self.sent, [])
            known = await service.request_password_reset("a@example.com", self.redis)
        self.assertIsNone(known.demo_otp)
        self.assertEqual([to for to, _ in self.sent], ["a@example.com"])

    async def test_valid_code_changes_password_once(self):
        otp = (await service.request_password_reset("a@example.com", self.redis)).demo_otp
        for _ in range(4):
            with self.assertRaises(service.InvalidOrExpiredOtpError):
                await service.confirm_password_reset(
                    "a@example.com",
                    "000000" if otp != "000000" else "111111",
                    "x-pass-1",
                    self.redis,
                )
        await service.confirm_password_reset("a@example.com", otp, "new-password", self.redis)
        user = self.users["a@example.com"]
        self.assertTrue(verify_password("new-password", user.hashed_password))
        self.assertFalse(verify_password("old-password", user.hashed_password))
        with self.assertRaises(service.InvalidOrExpiredOtpError):
            await service.confirm_password_reset("a@example.com", otp, "again-password", self.redis)

    async def test_fifth_wrong_code_locks_out_even_the_right_code(self):
        otp = (await service.request_password_reset("a@example.com", self.redis)).demo_otp
        wrong = "000000" if otp != "000000" else "111111"
        for _ in range(4):
            with self.assertRaises(service.InvalidOrExpiredOtpError):
                await service.confirm_password_reset("a@example.com", wrong, "x-pass-1", self.redis)
        with self.assertRaises(service.OtpTooManyAttemptsError):
            await service.confirm_password_reset("a@example.com", wrong, "x-pass-1", self.redis)
        with self.assertRaises(service.InvalidOrExpiredOtpError):
            await service.confirm_password_reset("a@example.com", otp, "x-pass-1", self.redis)
        self.assertTrue(
            verify_password("old-password", self.users["a@example.com"].hashed_password)
        )


class UpdateProfileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.me = FakeUser("me@example.com")
        self.other = FakeUser("other@example.com")

        async def find_one(query):
            return next(
                (
                    u
                    for u in (self.me, self.other)
                    if u.email == query["email"] and u.id != query["_id"]["$ne"]
                ),
                None,
            )

        async def read_profile(user):
            return {"display_name": user.display_name, "email": user.email}

        for patcher in (
            patch.object(User, "find_one", find_one),
            patch.object(user_service, "read_profile", read_profile),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_values_are_trimmed_and_normalized(self):
        result = await user_service.update_profile(
            self.me, UpdateProfileRequest(display_name="  Phong  ", email=" NEW@Example.com ")
        )
        self.assertEqual(result, {"display_name": "Phong", "email": "new@example.com"})

    async def test_email_owned_by_another_user_is_rejected(self):
        with self.assertRaises(EmailAlreadyRegisteredError):
            await user_service.update_profile(
                self.me, UpdateProfileRequest(email="other@example.com")
            )
        self.assertEqual(self.me.email, "me@example.com")

    async def test_blank_values_clear_the_fields(self):
        result = await user_service.update_profile(
            self.me, UpdateProfileRequest(display_name="", email="")
        )
        self.assertEqual(result, {"display_name": None, "email": None})


if __name__ == "__main__":
    unittest.main()
