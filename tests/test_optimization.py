import json
import unittest
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from pydantic import ValidationError
from pymongo.errors import AutoReconnect

from app.dependencies.auth import get_current_user
from app.main import app
from app.models.setting import SystemSetting
from app.models.user import AccountTier, User
from app.schemas.flashcard import ConfirmFlashcardRequest
from app.services import ai_service, cache_service, system_setting_service


class OptimizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_admin_cannot_read_or_update_settings(self):
        for tier in AccountTier:

            async def user():
                return User.model_construct(id=uuid.uuid4(), account_tier=tier)

            app.dependency_overrides[get_current_user] = user
            try:
                with patch(
                    "app.routers.admin.update_system_settings", new_callable=AsyncMock
                ) as update:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://test"
                    ) as client:
                        response = await client.get("/admin/settings")
                        self.assertEqual(response.status_code, 403)
                        response = await client.patch(
                            "/admin/settings", json={"maintenance_mode": True}
                        )
                        self.assertEqual(response.status_code, 403)
                        update.assert_not_awaited()
            finally:
                app.dependency_overrides.clear()

    async def test_failed_setting_write_preserves_cached_value(self):
        original = SystemSetting.model_construct(id="global_config", maintenance_mode=False)
        with (
            patch.object(system_setting_service, "_cached_setting", original),
            patch.object(
                system_setting_service, "fetch_system_settings", AsyncMock(return_value=original)
            ),
            patch.object(SystemSetting, "save", AsyncMock(side_effect=AutoReconnect("offline"))),
        ):
            with self.assertRaises(Exception):
                await system_setting_service.update_system_settings({"maintenance_mode": True})
            self.assertFalse(original.maintenance_mode)
            self.assertFalse(system_setting_service._cached_setting.maintenance_mode)

    async def test_parent_cache_never_replaces_exact_keyword(self):
        parent = cache_service.FlashcardPayload(
            "furniture", None, "đồ nội thất", "A.", "B.", [], None, "mongodb", False
        )

        async def lookup(redis, keyword):
            return parent if keyword == "furniture" else None

        exact = MagicMock(
            keyword="chair",
            pronunciation=None,
            meaning_vi="ghế",
            example_1="A.",
            example_2="B.",
            related_words=[],
            audio_base64=None,
        )
        with (
            patch.object(cache_service, "_get_from_redis", side_effect=lookup),
            patch.object(cache_service, "_find_exact_mongodb", AsyncMock(return_value=exact)),
            patch.object(cache_service, "_save_to_redis", AsyncMock()),
        ):
            result = await cache_service.get_flashcard("chair", AsyncMock(), ["furniture"])
            self.assertEqual(result.keyword, "chair")

    async def test_redis_hit_reports_current_source(self):
        payload = cache_service.FlashcardPayload(
            "chair", None, "ghế", "A.", "B.", [], None, "bedrock", True
        )
        redis = AsyncMock()
        redis.get.return_value = json.dumps(payload.to_dict())
        result = await cache_service.get_flashcard("chair", redis)
        self.assertEqual(result.source, "redis")

    def test_invalid_ai_json_shape_is_retryable(self):
        for output in ("{}", "[]", "null", '{"meaning_vi": 123}'):
            client = MagicMock()
            client.converse.return_value = {"output": {"message": {"content": [{"text": output}]}}}
            with (
                self.subTest(output=output),
                patch.object(ai_service, "_get_bedrock_client", return_value=client),
            ):
                with self.assertRaises(ai_service.BedrockOutputError):
                    ai_service._sync_generate_content.__wrapped__("chair")

    def test_confirm_keyword_normalization_and_only_keyword_required(self):
        self.assertEqual(ConfirmFlashcardRequest(keyword=" Chair ").keyword, "chair")
        for word in (" ", "x" * 101):
            with self.assertRaises(ValidationError):
                ConfirmFlashcardRequest(keyword=word)

    async def test_admin_save_failure_returns_503(self):
        async def admin():
            return User.model_construct(id=uuid.uuid4(), is_admin=True)

        app.dependency_overrides[get_current_user] = admin
        try:
            with patch(
                "app.routers.admin.update_system_settings",
                AsyncMock(side_effect=AutoReconnect("offline")),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    response = await client.patch(
                        "/admin/settings", json={"maintenance_mode": True}
                    )
                    self.assertEqual(response.status_code, 503)
        finally:
            app.dependency_overrides.clear()

    async def test_scan_ai_failure_is_502_and_stream_has_error_event(self):
        from app.services.ai_service import RekognitionLabel, VisionResult

        async def user():
            return User.model_construct(id=uuid.uuid4())

        app.dependency_overrides[get_current_user] = user
        detection = VisionResult(
            [RekognitionLabel("Chair", 99, [], [], [])], "Chair", 99, None, [], [], [], "Chair"
        )
        try:
            with (
                patch("app.routers.vision.check_and_consume_quota", AsyncMock()),
                patch(
                    "app.services.vision_service.detect_image_labels",
                    AsyncMock(return_value=detection),
                ),
                patch(
                    "app.services.vision_service.get_flashcard",
                    AsyncMock(side_effect=ai_service.BedrockOutputError("bad")),
                ),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    result = await client.post(
                        "/vision/scan", files={"file": ("photo.jpg", b"image", "image/jpeg")}
                    )
                    self.assertEqual(result.status_code, 502)
                    self.assertEqual(result.json()["detail"], "AI_CONTENT_INVALID")

            async def failed_stream(*args, **kwargs):
                raise ai_service.BedrockOutputError("bad")
                yield  # make it an async generator

            with (
                patch("app.routers.vision.check_and_consume_quota", AsyncMock()),
                patch("app.routers.vision.execute_vision_stream", failed_stream),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    result = await client.post(
                        "/vision/scan/stream", files={"file": ("photo.jpg", b"image", "image/jpeg")}
                    )
                    self.assertIn("event: error", result.text)
                    self.assertIn("AI_CONTENT_INVALID", result.text)
        finally:
            app.dependency_overrides.clear()

    async def test_live_vision_threshold_is_used(self):
        from app.services.degradation_service import DegradationResult, evaluate_vision_result
        from app.services.scan_settings_service import scan_settings

        settings = SystemSetting.model_construct(vision_confidence_threshold=0.9)
        with patch(
            "app.services.degradation_service.fallback_keyword_from_context",
            AsyncMock(return_value="desk"),
        ):
            result = await evaluate_vision_result(
                "chair", 85, "office", options=scan_settings(None, settings)
            )
            self.assertEqual(result.status, DegradationResult.FALLBACK_CONTEXT)

    def test_aws_clients_are_reused_and_nova_uses_configured_bedrock_region(self):
        main, embedding = MagicMock(), MagicMock()
        with (
            patch.object(ai_service, "_clients", {}),
            patch.object(ai_service, "_get_boto3_session", return_value=main),
            patch.object(ai_service, "_get_bedrock_session", return_value=embedding),
        ):
            first = ai_service._get_bedrock_client()
            self.assertIs(first, ai_service._get_bedrock_client())
            embedding.client.assert_called_once_with(
                "bedrock-runtime", config=ai_service._BOTO_CONFIG
            )
            main.client.assert_not_called()
            ai_service._get_rekognition_client()
            main.client.assert_called_once_with("rekognition", config=ai_service._BOTO_CONFIG)
            ai_service.close_aws_clients()
            first.close.assert_called_once()

    async def test_null_settings_and_preferences_are_422_not_serialization_errors(self):
        async def admin():
            return User.model_construct(id=uuid.uuid4(), is_admin=True)

        app.dependency_overrides[get_current_user] = admin
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                for path, field in [
                    ("/admin/settings", "free_daily_quota"),
                    ("/users/me/preferences", "daily_review_goal"),
                ]:
                    response = await client.patch(path, json={field: None})
                    self.assertEqual(response.status_code, 422)
                    self.assertEqual(response.json()["message"], "VALIDATION_ERROR")
        finally:
            app.dependency_overrides.clear()

    async def test_global_flashcard_unique_keyword_index_is_preserved_in_beanie(self):
        from beanie.odm.settings.document import DocumentSettings
        from beanie.odm.utils.init import Initializer

        from app.models.flashcard import GlobalFlashcard, UserFlashcard

        coll = MagicMock()
        coll.index_information = AsyncMock(return_value={})
        coll.create_indexes = AsyncMock(return_value=["keyword_1"])
        init = object.__new__(Initializer)
        init.inited_classes = []
        GlobalFlashcard._document_settings = DocumentSettings.model_validate(
            {"indexes": [], "merge_indexes": False}
        )
        with patch.object(GlobalFlashcard, "get_motor_collection", return_value=coll):
            await init.init_indexes(GlobalFlashcard)
        models = coll.create_indexes.call_args.args[0]
        self.assertEqual(len(models), 1)
        self.assertEqual(dict(models[0].document["key"]), {"keyword": 1})
        self.assertTrue(models[0].document.get("unique"))

        index_keys = [
            list(idx.document["key"].items())
            for idx in UserFlashcard.Settings.indexes
            if hasattr(idx, "document")
        ]
        self.assertIn([("user_id", 1), ("added_at", -1), ("_id", 1)], index_keys)
        self.assertIn(
            [("user_id", 1), ("status", 1), ("next_review_date", 1), ("_id", 1)], index_keys
        )

    async def test_presigned_url_is_cached_and_evicted_on_cleanup(self):
        from app.models.flashcard import UserFlashcard
        from app.services import card_image_service as images

        card = UserFlashcard.model_construct(user_id=uuid.uuid4())
        card.image_key = f"user-images/{card.user_id.hex}/{card.id.hex}/{uuid.uuid4().hex}.png"
        storage = MagicMock()
        calls = 0

        def sign(*args, **kwargs):
            nonlocal calls
            calls += 1
            return f"https://private.example/signed-{calls}"

        storage.generate_presigned_url.side_effect = sign
        images.close_storage_client()
        try:
            with (
                patch.object(images.settings, "S3_IMAGE_BUCKET", "fixture-bucket"),
                patch.object(images.settings, "S3_IMAGE_ENDPOINT_URL", ""),
                patch.object(images, "_client", storage),
                patch.object(images, "_s3_client", return_value=storage),
            ):
                first = await images.card_image_urls([card])
                second = await images.card_image_urls([card])
                self.assertEqual(first[card.id], second[card.id])
                self.assertEqual(calls, 1)
                await images._cleanup(card)
                third = await images.card_image_urls([card])
                self.assertEqual(calls, 2)
                self.assertNotEqual(first[card.id], third[card.id])
        finally:
            images.close_storage_client()

    async def test_concurrent_sticker_saves_queue_gracefully_instead_of_immediate_429(self):
        import asyncio
        import time
        from types import SimpleNamespace

        from app.models.flashcard import UserFlashcard
        from app.services import card_image_service as images

        card_a = UserFlashcard.model_construct(user_id=uuid.uuid4())
        card_b = UserFlashcard.model_construct(user_id=uuid.uuid4())
        storage = MagicMock()
        storage.generate_presigned_url.return_value = "https://private.example/sticker"
        query = MagicMock()
        query.update = AsyncMock(return_value=SimpleNamespace(matched_count=1))

        def slow_prepare(data, crop=None, *, style="photo"):
            self.assertTrue(images._sticker_gate.acquire(blocking=False))
            try:
                time.sleep(0.04)
                return b"png-bytes"
            finally:
                images._sticker_gate.release()

        with (
            patch.object(images.settings, "S3_IMAGE_BUCKET", "fixture-bucket"),
            patch.object(images.settings, "S3_IMAGE_ENDPOINT_URL", ""),
            patch.object(images, "_s3_client", return_value=storage),
            patch.object(images, "prepare_image", side_effect=slow_prepare),
            patch.object(
                images,
                "_owned_card",
                AsyncMock(side_effect=[card_a, card_b]),
            ),
            patch.object(UserFlashcard, "find_one", return_value=query),
        ):
            res_a, res_b = await asyncio.gather(
                images.set_card_image(card_a.user_id, card_a.id, b"img1", style="sticker"),
                images.set_card_image(card_b.user_id, card_b.id, b"img2", style="sticker"),
            )
        self.assertTrue(res_a.has_image)
        self.assertTrue(res_b.has_image)

    def test_google_jwks_response_is_cached_by_max_age_and_malformed_tokens_fail_fast(self):
        import json
        from types import SimpleNamespace

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from jose import jwt

        from app.services import google_auth_service as google

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        public = (
            key.public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode()
        )
        import time

        token = jwt.encode(
            {
                "iss": "https://accounts.google.com",
                "aud": "cached-client",
                "sub": "sub-123",
                "iat": int(time.time()),
                "exp": int(time.time()) + 300,
            },
            private,
            algorithm="RS256",
            headers={"kid": "k1"},
        )
        google.close_google_session()
        try:
            with (
                patch.object(google.settings, "GOOGLE_WEB_CLIENT_ID", "cached-client"),
                patch.object(google, "Request") as transport,
            ):
                with self.assertRaisesRegex(google.GoogleAuthError, "GOOGLE_TOKEN_INVALID"):
                    google._verify_google_token("not-a-jwt")
                transport.assert_not_called()

                transport.return_value.return_value = SimpleNamespace(
                    status=200,
                    headers={"Cache-Control": "public, max-age=3600"},
                    data=json.dumps({"k1": public}).encode(),
                )
                first = google._verify_google_token(token)
                second = google._verify_google_token(token)
                self.assertEqual(first.subject, "sub-123")
                self.assertEqual(second.subject, "sub-123")
                self.assertEqual(transport.return_value.call_count, 1)
        finally:
            google.close_google_session()

    async def test_me_displays_reset_daily_quota_on_new_utc_day_and_mongo_outage_returns_503(self):
        from datetime import UTC, datetime, timedelta

        today = datetime.now(UTC).date()
        stale_user = User.model_construct(
            id=uuid.uuid4(),
            account_tier=AccountTier.FREE,
            daily_quota_left=0,
            quota_reset_date=today - timedelta(days=1),
        )
        sys_cfg = SystemSetting.model_construct(free_daily_quota=12)
        app.dependency_overrides[get_current_user] = lambda: stale_user
        try:
            with patch(
                "app.services.user_service.fetch_system_settings", AsyncMock(return_value=sys_cfg)
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    me = await client.get("/auth/me")
                    self.assertEqual(me.status_code, 200)
                    self.assertEqual(me.json()["daily_quota_left"], 12)
        finally:
            app.dependency_overrides.clear()

        with (
            patch("app.dependencies.auth.decode_access_token", return_value=str(uuid.uuid4())),
            patch.object(User, "get", AsyncMock(side_effect=AutoReconnect("atlas-unreachable"))),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                outage = await client.get(
                    "/auth/me", headers={"Authorization": "Bearer valid-format"}
                )
                self.assertEqual(outage.status_code, 503)
                self.assertEqual(outage.json()["detail"], "DATABASE_UNAVAILABLE")
                self.assertNotIn("AutoReconnect", outage.text)
