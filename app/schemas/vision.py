from __future__ import annotations

from pydantic import BaseModel, Field


class BoundingBoxSchema(BaseModel):
    width: float
    height: float
    left: float
    top: float


class DetectedObjectItem(BaseModel):
    object_id: str | None = None
    selection_token: str | None = Field(None, repr=False)
    keyword: str
    confidence: float
    bounding_box: BoundingBoxSchema | None = None
    categories: list[str] = []
    aliases: list[str] = []
    parents: list[str] = []


class ScanResponse(BaseModel):
    selected_object_id: str | None = None
    status: str
    keyword: str | None = None
    pronunciation: str | None = None
    meaning_vi: str | None = None
    example_1: str | None = None
    example_2: str | None = None
    related_words: list[str] = []
    aliases: list[str] = []
    categories: list[str] = []
    parents: list[str] = []
    bounding_box: BoundingBoxSchema | None = None
    detected_objects: list[DetectedObjectItem] = []
    audio_base64: str | None = None
    confidence: float = 0.0
    source: str | None = None
    is_draft: bool = False
    message: str | None = None


class SelectObjectRequest(BaseModel):
    selection_token: str = Field(min_length=1, max_length=4096, repr=False)


class ScanSettings(BaseModel):
    max_detected_objects: int = Field(ge=1, le=10)
    max_allowed_objects: int = Field(ge=1, le=10)
    confidence_threshold: float = Field(ge=0, le=1)

    def accepts_confidence(self, percent: float) -> bool:
        return percent / 100 >= self.confidence_threshold
