from __future__ import annotations

import uuid
from datetime import UTC, datetime

from beanie import Document
from pydantic import Field
from pymongo import ASCENDING, IndexModel


class WordSet(Document):
    """A user-made group of saved cards; one card may belong to several sets."""

    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    user_id: uuid.UUID
    name: str
    card_ids: list[uuid.UUID] = []
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    class Settings:
        name = "word_sets"
        indexes = [IndexModel([("user_id", ASCENDING), ("created_at", ASCENDING)])]
