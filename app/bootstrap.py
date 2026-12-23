from __future__ import annotations

from pymongo.errors import OperationFailure

from app.config import settings
from app.database import get_motor_client
from app.models.flashcard import GlobalFlashcard, UserFlashcard
from app.models.review import ReviewLog
from app.models.setting import SystemSetting
from app.models.user import User
from app.models.word_set import WordSet


async def ensure_user_indexes(database) -> None:
    """Create partial unique indexes before dropping the legacy email-only index."""
    collection = database["users"]
    for index in User.Settings.indexes:
        await collection.create_indexes([index])
    for index in await collection.list_indexes().to_list(length=None):
        if list(index["key"].items()) == [("email", 1)] and index["name"] == "email_1":
            try:
                await collection.drop_index("email_1")
            except OperationFailure as exc:
                if exc.code != 27:
                    raise


async def setup_beanie() -> None:
    from beanie import init_beanie

    db = get_motor_client()[settings.MONGODB_DB_NAME]
    await ensure_user_indexes(db)
    await init_beanie(
        database=db,
        document_models=[
            User,
            GlobalFlashcard,
            UserFlashcard,
            ReviewLog,
            SystemSetting,
            WordSet,
        ],
    )
