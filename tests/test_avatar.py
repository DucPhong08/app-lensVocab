from __future__ import annotations

import io
import os
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("SECRET_KEY", "local-avatar-test-secret-not-for-production")

from PIL import Image  # noqa: E402

from app.config import settings  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services import avatar_service as service  # noqa: E402
from app.services.image_codec import CardImageError  # noqa: E402


def make_user(key: str | None = None) -> User:
    return User.model_construct(id=uuid.uuid4(), avatar_key=key)


def photo() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (1600, 1200), "teal").save(output, format="JPEG")
    return output.getvalue()


class AvatarTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.update = AsyncMock(return_value=SimpleNamespace(matched_count=1))
        self.find = Mock(return_value=SimpleNamespace(update=self.update))
        self.put = Mock()
        self.cleanup = AsyncMock()
        for patcher in (
            patch.object(settings, "S3_IMAGE_BUCKET", "test-bucket"),
            patch.object(User, "find_one", self.find),
            patch.object(service, "put_object", self.put),
            patch.object(service, "cleanup_image", self.cleanup),
            patch.object(service, "signed_url", lambda key: f"https://img.test/{key}"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_replace_stores_small_jpeg_and_removes_old_photo(self):
        user = make_user()
        old_key = user.avatar_key = f"user-avatars/{user.id.hex}/{'a' * 32}.jpg"
        result = await service.set_avatar(user, photo())
        key, content = self.put.call_args.args
        self.assertTrue(key.startswith(f"user-avatars/{user.id.hex}/"))
        self.assertEqual(result.avatar_url, f"https://img.test/{key}")
        self.assertEqual(Image.open(io.BytesIO(content)).size, (640, 480))
        self.assertEqual(self.find.call_args.args[0], {"_id": user.id, "avatar_key": old_key})
        self.cleanup.assert_awaited_once_with(old_key)

    async def test_conflict_removes_only_the_new_photo(self):
        self.update.return_value = SimpleNamespace(matched_count=0)
        with self.assertRaises(CardImageError) as caught:
            await service.set_avatar(make_user(), photo())
        self.assertEqual(caught.exception.status, 409)
        self.cleanup.assert_awaited_once_with(self.put.call_args.args[0])

    async def test_delete_clears_key_and_photo(self):
        user = make_user()
        user.avatar_key = key = f"user-avatars/{user.id.hex}/{'b' * 32}.jpg"
        self.assertIsNone((await service.delete_avatar(user)).avatar_url)
        self.update.assert_awaited_once_with({"$set": {"avatar_key": None}})
        self.cleanup.assert_awaited_once_with(key)

    async def test_key_of_another_user_is_never_signed(self):
        user = make_user(f"user-avatars/{uuid.uuid4().hex}/{'c' * 32}.jpg")
        self.assertIsNone(await service.avatar_url(user))


if __name__ == "__main__":
    unittest.main()
