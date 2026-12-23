from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Annotated

from beanie import Document, Indexed
from pydantic import Field
from pymongo import ASCENDING, DESCENDING, IndexModel

_DEFAULT_EFACTOR = 2.5


class FlashcardStatus(StrEnum):
    DRAFT = "DRAFT"
    CONFIRMED = "CONFIRMED"


class GlobalFlashcard(Document):
    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    keyword: Annotated[str, Indexed(unique=True)]
    pronunciation: str | None = None
    meaning_vi: str
    example_1: str
    example_2: str
    related_words: list[str] = []
    audio_base64: str | None = None
    example_1_audio_base64: str | None = None
    example_2_audio_base64: str | None = None
    embedding: list[float] | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    class Settings:
        name = "global_flashcards"


class UserFlashcard(Document):
    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    user_id: uuid.UUID
    global_flashcard_id: uuid.UUID
    image_key: str | None = Field(default=None, repr=False)
    status: FlashcardStatus = FlashcardStatus.DRAFT
    interval: int = 1
    repetitions: int = 0
    efactor: float = _DEFAULT_EFACTOR
    next_review_date: date = Field(default_factory=lambda: datetime.now(UTC).date())
    total_reviews: int = 0
    added_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_reviewed_at: datetime | None = None

    class Settings:
        name = "user_flashcards"
        indexes = [
            "user_id",
            "next_review_date",
            IndexModel([("user_id", ASCENDING), ("global_flashcard_id", ASCENDING)], unique=True),
            IndexModel([("user_id", ASCENDING), ("added_at", DESCENDING), ("_id", ASCENDING)]),
            IndexModel(
                [
                    ("user_id", ASCENDING),
                    ("status", ASCENDING),
                    ("next_review_date", ASCENDING),
                    ("_id", ASCENDING),
                ]
            ),
        ]
