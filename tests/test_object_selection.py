import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from jose import jwt

from app.config import settings
from app.models.setting import SystemSetting
from app.models.user import User
from app.schemas.scan_settings import ScanSettings
from app.services import vision_selection_service as selection
from app.services.ai_service import BoundingBox, RekognitionLabel, VisionResult
from app.services.auth_service import decode_access_token
from app.services.cache_service import FlashcardPayload


def detection(labels):
    return VisionResult(labels, labels[0].name, 99, labels[0].bounding_box, [], [], [], "objects")


def options(limit):
    return ScanSettings(
        max_detected_objects=limit, max_allowed_objects=10, confidence_threshold=0.5
    )


class ObjectSelectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = User.model_construct()
        self.a = BoundingBox(0.2, 0.3, 0.1, 0.2)
        self.b = BoundingBox(0.2, 0.3, 0.6, 0.2)
        self.cup = RekognitionLabel("Cup", 98, [], [], [], self.a, True, [self.a, self.b])
        self.payload = FlashcardPayload(
            "cup", "/kʌp/", "cái cốc", "A cup.", "My cup.", [], None, "mongodb", False
        )

    async def test_multiple_instances_have_distinct_ids_and_diverse_labels_get_priority(self):
        book = RekognitionLabel("Book", 97, [], [], [], BoundingBox(0.2, 0.2, 0.5, 0.7), True)
        items = selection.detected_objects(detection([self.cup, book]), options(3), self.user)
        self.assertEqual([item.keyword for item in items], ["Cup", "Book", "Cup"])
        self.assertEqual(len({item.object_id for item in items}), 3)
        self.assertEqual(items[2].bounding_box.left, 0.6)
        self.assertEqual(
            len(selection.detected_objects(detection([self.cup, book]), options(2), self.user)), 2
        )

    async def test_same_region_alias_is_not_exposed_twice(self):
        alias = RekognitionLabel("Mug", 95, [], [], [], self.a, True)
        items = selection.detected_objects(detection([self.cup, alias]), options(5), self.user)
        self.assertEqual(len(items), 2)
        self.assertEqual([x.keyword for x in items], ["Cup", "Cup"])

    async def test_selected_instance_keeps_its_box_and_generates_only_that_word(self):
        item = selection.detected_objects(detection([self.cup]), options(5), self.user)[1]
        with (
            patch.object(
                selection,
                "fetch_system_settings",
                AsyncMock(return_value=SystemSetting.model_construct()),
            ),
            patch.object(
                selection, "get_flashcard", AsyncMock(return_value=self.payload)
            ) as lookup,
        ):
            result = await selection.select_object(item.selection_token, self.user, "fixture-redis")
        self.assertEqual(result.keyword, "cup")
        self.assertEqual(result.bounding_box.left, 0.6)
        self.assertEqual(result.selected_object_id, item.object_id)
        lookup.assert_awaited_once_with("Cup", "fixture-redis")
        self.assertIsNone(decode_access_token(item.selection_token))

    async def test_wrong_owner_anonymous_and_tampered_tokens_are_rejected_before_lookup(self):
        token = selection.detected_objects(detection([self.cup]), options(5), self.user)[
            0
        ].selection_token
        body = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        body["exp"] = int((datetime.now(UTC) - timedelta(minutes=1)).timestamp())
        expired = jwt.encode(body, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
        for candidate, user in (
            (token, None),
            (token, User.model_construct()),
            (token + "bad", self.user),
            (expired, self.user),
        ):
            with (
                self.subTest(candidate=candidate[:5]),
                patch.object(selection, "get_flashcard", AsyncMock()) as lookup,
                self.assertRaises(selection.ObjectSelectionError),
            ):
                await selection.select_object(candidate, user, None)
            lookup.assert_not_awaited()

    async def test_guest_selection_survives_guest_to_login_transition(self):
        item = selection.detected_objects(detection([self.cup]), options(5), None)[0]
        with (
            patch.object(
                selection,
                "fetch_system_settings",
                AsyncMock(return_value=SystemSetting.model_construct()),
            ),
            patch.object(selection, "get_flashcard", AsyncMock(return_value=self.payload)),
        ):
            result = await selection.select_object(item.selection_token, self.user, None)
        self.assertEqual(result.keyword, "cup")

    async def test_maintenance_blocks_generation(self):
        token = selection.detected_objects(detection([self.cup]), options(5), self.user)[
            0
        ].selection_token
        with (
            patch.object(
                selection,
                "fetch_system_settings",
                AsyncMock(return_value=SystemSetting.model_construct(maintenance_mode=True)),
            ),
            patch.object(selection, "get_flashcard", AsyncMock()) as lookup,
            self.assertRaisesRegex(selection.ObjectSelectionError, "MAINTENANCE_MODE"),
        ):
            await selection.select_object(token, self.user, None)
        lookup.assert_not_awaited()

    async def test_invalid_and_weak_boxes_never_get_selection_tokens(self):
        invalid = RekognitionLabel("Bad", 99, [], [], [], BoundingBox(0.5, 0.5, 0.9, 0), True)
        weak = RekognitionLabel("Weak", 30, [], [], [], self.a, True)
        items = selection.detected_objects(detection([invalid, weak]), options(5), self.user)
        self.assertEqual(len(items), 1)
        self.assertIsNone(items[0].selection_token)

    async def test_aliases_are_deduplicated_before_limiting_the_number_of_objects(self):
        alias = RekognitionLabel("Mug", 97, [], [], [], self.a, True)
        book = RekognitionLabel("Book", 96, [], [], [], BoundingBox(0.2, 0.2, 0.5, 0.7), True)
        result = detection([self.cup])
        result.candidates = [self.cup, alias, book]
        items = selection.detected_objects(result, options(3), self.user)
        self.assertEqual([item.keyword for item in items], ["Cup", "Book", "Cup"])

    async def test_unselectable_scene_labels_never_crowd_out_second_real_object_instance(self):
        scene_labels = [
            RekognitionLabel(name, 95 - idx, [], [], [])
            for idx, name in enumerate(("Floor", "Wall", "Ceiling", "Tabletop"))
        ]
        result = detection([self.cup, *scene_labels])
        result.candidates = [self.cup, *scene_labels]
        items = selection.detected_objects(result, options(5), self.user)
        selectable = [item for item in items if item.selection_token is not None]
        self.assertEqual([item.keyword for item in selectable], ["Cup", "Cup"])
        self.assertEqual([item.bounding_box.left for item in selectable], [0.1, 0.6])

    def test_rekognition_per_instance_confidence_is_enforced_not_parent_label_confidence(self):
        from unittest.mock import MagicMock

        from app.services import ai_service

        client = MagicMock()
        client.detect_labels.return_value = {
            "Labels": [
                {
                    "Name": "Cup",
                    "Confidence": 98.0,
                    "Instances": [
                        {
                            "Confidence": 96.0,
                            "BoundingBox": {"Width": 0.2, "Height": 0.3, "Left": 0.1, "Top": 0.2},
                        },
                        {
                            "Confidence": 32.0,
                            "BoundingBox": {"Width": 0.2, "Height": 0.3, "Left": 0.6, "Top": 0.2},
                        },
                    ],
                }
            ]
        }
        with patch.object(ai_service, "_get_rekognition_client", return_value=client):
            parsed = ai_service._sync_detect_labels(b"fixture", max_labels=5)
        strict = ScanSettings(
            max_detected_objects=5, max_allowed_objects=10, confidence_threshold=0.75
        )
        items = selection.detected_objects(parsed, strict, self.user)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].confidence, 96.0)
        self.assertIsNotNone(items[0].selection_token)
        self.assertEqual(items[1].confidence, 32.0)
        self.assertIsNone(items[1].selection_token)

    async def test_object_selection_http_routes_enforce_auth_validation_and_guest_rate_limit(self):
        import httpx

        from app.dependencies.auth import get_current_user
        from app.main import app
        from app.services.guest_quota_service import GuestScanLimitError

        guest_token = selection.detected_objects(detection([self.cup]), options(5), None)[
            0
        ].selection_token
        user_token = selection.detected_objects(detection([self.cup]), options(5), self.user)[
            0
        ].selection_token
        redis = AsyncMock()
        redis.eval = AsyncMock(return_value=0)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            self.assertEqual(
                (
                    await client.post(
                        "/vision/objects/select", json={"selection_token": user_token}
                    )
                ).status_code,
                401,
            )
            # Invalid guest token rejected in memory without touching Redis/Mongo
            with patch("app.routers.vision.get_redis") as get_redis_mock:
                bad = await client.post(
                    "/vision/objects/select/guest", json={"selection_token": "tampered"}
                )
                self.assertEqual(bad.status_code, 400)
                self.assertEqual(bad.json()["detail"], "OBJECT_SELECTION_EXPIRED_OR_INVALID")
                get_redis_mock.assert_not_called()

            with (
                patch("app.routers.vision.get_redis", return_value=redis),
                patch.object(
                    selection,
                    "fetch_system_settings",
                    AsyncMock(return_value=SystemSetting.model_construct()),
                ),
                patch.object(selection, "get_flashcard", AsyncMock(return_value=self.payload)),
            ):
                ok_guest = await client.post(
                    "/vision/objects/select/guest", json={"selection_token": guest_token}
                )
                self.assertEqual(ok_guest.status_code, 200)
                self.assertEqual(ok_guest.json()["keyword"], "cup")

                with patch(
                    "app.routers.vision.consume_guest_selection_quota",
                    AsyncMock(side_effect=GuestScanLimitError("GUEST_SLOW_DOWN")),
                ):
                    throttled = await client.post(
                        "/vision/objects/select/guest", json={"selection_token": guest_token}
                    )
                    self.assertEqual(throttled.status_code, 429)
                    self.assertEqual(throttled.headers.get("Retry-After"), "10")

                app.dependency_overrides[get_current_user] = lambda: self.user
                try:
                    ok_user = await client.post(
                        "/vision/objects/select", json={"selection_token": user_token}
                    )
                    self.assertEqual(ok_user.status_code, 200)
                    self.assertEqual(ok_user.json()["keyword"], "cup")
                finally:
                    app.dependency_overrides.clear()
