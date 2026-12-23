from __future__ import annotations

import os
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "local-google-flow-test-secret-not-for-production")

from pymongo.errors import DuplicateKeyError  # noqa: E402

from app.config import Settings  # noqa: E402
from app.schemas.auth import GoogleTokenResponse  # noqa: E402
from app.services import google_auth_service as service  # noqa: E402
from app.services.auth_service import UserInactiveError  # noqa: E402


class GoogleSettingsTests(unittest.TestCase):
    def test_default_matches_mobile_web_client(self):
        with patch.dict(os.environ, {}, clear=True):
            settings = Settings(_env_file=None, SECRET_KEY="test-only-secret")
        self.assertEqual(
            settings.GOOGLE_WEB_CLIENT_ID,
            "501763924557-7urbitjif7lbs63evnutcqbcilo98qhr.apps.googleusercontent.com",
        )

    def test_environment_can_override_public_client(self):
        with patch.dict(os.environ, {"GOOGLE_WEB_CLIENT_ID": "another-web-client"}, clear=True):
            settings = Settings(_env_file=None, SECRET_KEY="test-only-secret")
        self.assertEqual(settings.GOOGLE_WEB_CLIENT_ID, "another-web-client")

    def test_explicit_empty_environment_still_disables_google(self):
        with patch.dict(os.environ, {"GOOGLE_WEB_CLIENT_ID": ""}, clear=True):
            settings = Settings(_env_file=None, SECRET_KEY="test-only-secret")
        self.assertEqual(settings.GOOGLE_WEB_CLIENT_ID, "")


class GoogleSignupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.identity = service.GoogleIdentity("google-test-sub", "duy@example.com", "Duy")
        self.verifier = patch.object(
            service, "verify_google_token", AsyncMock(return_value=self.identity)
        )
        self.verifier.start()
        self.addCleanup(self.verifier.stop)
        self.user_patch = patch.object(service, "User")
        self.users = self.user_patch.start()
        self.addCleanup(self.user_patch.stop)
        self.users.find_one = AsyncMock(return_value=None)
        self.new_user = SimpleNamespace(id=uuid.uuid4(), insert=AsyncMock(), is_active=True)
        self.users.return_value = self.new_user

    async def test_new_identity_creates_passwordless_account(self):
        user, is_new = await service.authenticate_google_with_status("test-token")
        self.assertIs(user, self.new_user)
        self.assertTrue(is_new)
        self.new_user.insert.assert_awaited_once()
        fields = self.users.call_args.kwargs
        self.assertEqual(fields["google_sub"], self.identity.subject)
        self.assertEqual(fields["email"], self.identity.email)
        self.assertIsNone(fields["hashed_password"])
        self.assertNotIn("is_admin", fields)

    async def test_existing_identity_signs_in_without_inserting(self):
        existing = SimpleNamespace(is_active=True)
        self.users.find_one.return_value = existing
        user, is_new = await service.authenticate_google_with_status("test-token")
        self.assertIs(user, existing)
        self.assertFalse(is_new)
        self.users.assert_not_called()

    async def test_matching_email_requires_explicit_link(self):
        self.users.find_one.side_effect = [None, SimpleNamespace()]
        with self.assertRaises(service.GoogleAuthError) as raised:
            await service.authenticate_google_with_status("test-token")
        self.assertEqual(str(raised.exception), "GOOGLE_ACCOUNT_LINK_REQUIRED")
        self.assertEqual(raised.exception.status, 409)
        self.users.assert_not_called()

    async def test_inactive_identity_cannot_sign_in(self):
        self.users.find_one.return_value = SimpleNamespace(is_active=False)
        with self.assertRaises(UserInactiveError):
            await service.authenticate_google_with_status("test-token")
        self.users.assert_not_called()

    async def test_concurrent_signup_reports_existing_account(self):
        existing = SimpleNamespace(is_active=True)
        self.users.find_one.side_effect = [None, None, existing]
        self.new_user.insert.side_effect = DuplicateKeyError("concurrent insert")
        user, is_new = await service.authenticate_google_with_status("test-token")
        self.assertIs(user, existing)
        self.assertFalse(is_new)

    async def test_unresolved_duplicate_is_a_conflict(self):
        self.new_user.insert.side_effect = DuplicateKeyError("duplicate username")
        with self.assertRaises(service.GoogleAuthError) as raised:
            await service.authenticate_google_with_status("test-token")
        self.assertEqual(str(raised.exception), "GOOGLE_ACCOUNT_CONFLICT")

    async def test_invalid_token_never_queries_accounts(self):
        with patch.object(
            service,
            "verify_google_token",
            AsyncMock(side_effect=service.GoogleAuthError("GOOGLE_TOKEN_INVALID")),
        ):
            with self.assertRaises(service.GoogleAuthError):
                await service.authenticate_google_with_status("invalid-test-token")
        self.users.find_one.assert_not_called()
        self.users.assert_not_called()

    async def test_legacy_helper_still_returns_user(self):
        user = await service.authenticate_google("test-token")
        self.assertIs(user, self.new_user)

    def test_response_includes_registration_status(self):
        response = GoogleTokenResponse(access_token="fake-app-token", is_new_user=True)
        self.assertEqual(
            response.model_dump(),
            {"access_token": "fake-app-token", "token_type": "bearer", "is_new_user": True},
        )


class GoogleRouterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.routers import auth

        cls.auth = auth
        app = FastAPI()
        app.include_router(auth.router)
        cls.app = app
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.client.close()

    def test_new_and_existing_accounts_have_compatible_sessions(self):
        user = SimpleNamespace(id=uuid.uuid4())
        for is_new in (True, False):
            with self.subTest(is_new_user=is_new):
                with (
                    patch.object(self.auth, "_enforce_auth_limit", AsyncMock()) as limit,
                    patch.object(
                        self.auth,
                        "authenticate_google_with_status",
                        AsyncMock(return_value=(user, is_new)),
                    ),
                    patch.object(self.auth, "create_access_token", return_value="app-session"),
                ):
                    response = self.client.post("/auth/google", json={"id_token": "test-token"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["is_new_user"], is_new)
                self.assertEqual(response.json()["access_token"], "app-session")
                self.assertEqual(limit.await_args.args[1], "google")

    def test_auth_errors_do_not_issue_sessions(self):
        cases = [
            (service.GoogleAuthError("GOOGLE_ACCOUNT_LINK_REQUIRED", 409), 409),
            (service.GoogleAuthError("GOOGLE_TOKEN_INVALID"), 401),
            (service.GoogleAuthError("GOOGLE_AUTH_NOT_CONFIGURED", 503), 503),
            (UserInactiveError("USER_INACTIVE"), 403),
        ]
        for error, status in cases:
            with self.subTest(error=str(error)):
                with (
                    patch.object(self.auth, "_enforce_auth_limit", AsyncMock()),
                    patch.object(
                        self.auth,
                        "authenticate_google_with_status",
                        AsyncMock(side_effect=error),
                    ),
                    patch.object(self.auth, "create_access_token") as sign,
                ):
                    response = self.client.post("/auth/google", json={"id_token": "test-token"})
                self.assertEqual(response.status_code, status)
                self.assertNotIn("access_token", response.json())
                sign.assert_not_called()

    def test_openapi_documents_google_registration_status(self):
        schemas = self.app.openapi()["components"]["schemas"]
        self.assertIn("is_new_user", schemas["GoogleTokenResponse"]["required"])


if __name__ == "__main__":
    unittest.main()
