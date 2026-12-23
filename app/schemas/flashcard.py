from __future__ import annotations

import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.models.flashcard import FlashcardStatus, GlobalFlashcard, UserFlashcard


class ConfirmFlashcardRequest(BaseModel):
    keyword: Annotated[
        str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=1, max_length=100)
    ]


AudioPart = Literal["word", "example_1", "example_2"]


class CardItemBase(BaseModel):
    user_flashcard_id: uuid.UUID
    keyword: str
    pronunciation: str | None
    meaning_vi: str
    example_1: str
    example_2: str
    related_words: list[str]
    audio_base64: str | None
    image_url: str | None = None
    image_style: Literal["photo", "sticker"] = "photo"
    has_image: bool = False
    interval: int
    repetitions: int
    efactor: float
    next_review_date: str


class FlashcardItemResponse(CardItemBase):
    global_flashcard_id: uuid.UUID
    status: FlashcardStatus


class FlashcardText(BaseModel):
    """Mongo projection excluding stored audio and embeddings."""

    id: uuid.UUID = Field(alias="_id")
    keyword: str
    pronunciation: str | None = None
    meaning_vi: str
    example_1: str
    example_2: str
    related_words: list[str] = []


class FlashcardContent(FlashcardText):
    """Card text with word audio, leaving the heavier example audio in the database."""

    audio_base64: str | None = None


def card_image_style(image_key: str | None) -> Literal["photo", "sticker"]:
    return "sticker" if (image_key or "").endswith(".png") else "photo"


def card_fields(
    card: UserFlashcard, content: FlashcardText | GlobalFlashcard, image_url: str | None
) -> dict[str, object]:
    return {
        "user_flashcard_id": card.id,
        "keyword": content.keyword,
        "pronunciation": content.pronunciation,
        "meaning_vi": content.meaning_vi,
        "example_1": content.example_1,
        "example_2": content.example_2,
        "related_words": content.related_words,
        "image_url": image_url,
        "has_image": bool(card.image_key),
        "image_style": card_image_style(card.image_key),
        "interval": card.interval,
        "repetitions": card.repetitions,
        "efactor": card.efactor,
        "next_review_date": card.next_review_date.isoformat(),
    }


class FlashcardPageResponse(BaseModel):
    items: list[FlashcardItemResponse]
    total: int
    next_offset: int | None


class CardAudioSource(BaseModel):
    """Text to read aloud and its stored audio, loaded for one audio part only."""

    text: str = ""
    audio: str | None = None


class WordAudioSource(CardAudioSource):
    class Settings:
        projection = {"text": "$keyword", "audio": "$audio_base64"}


class Example1AudioSource(CardAudioSource):
    class Settings:
        projection = {"text": "$example_1", "audio": "$example_1_audio_base64"}


class Example2AudioSource(CardAudioSource):
    class Settings:
        projection = {"text": "$example_2", "audio": "$example_2_audio_base64"}


class FlashcardAudioResponse(BaseModel):
    part: AudioPart = "word"
    audio_base64: str | None = None


class CropBox(BaseModel):
    model_config = {"extra": "forbid", "allow_inf_nan": False}
    left: float = Field(ge=0, lt=1)
    top: float = Field(ge=0, lt=1)
    width: float = Field(gt=0, le=1)
    height: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def within_image(self):
        if self.left + self.width > 1.000001 or self.top + self.height > 1.000001:
            raise ValueError("Crop box must stay within the image")
        return self


class FlashcardIdOnly(BaseModel):
    id: uuid.UUID = Field(alias="_id")


class DeleteFlashcardResponse(BaseModel):
    deleted: bool = True
    user_flashcard_id: uuid.UUID


class CardImageResponse(BaseModel):
    image_url: str | None = None
    image_style: Literal["photo", "sticker"] = "photo"
    has_image: bool = False
