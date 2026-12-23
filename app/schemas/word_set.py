from __future__ import annotations

import uuid
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

# One page of /flashcards/page holds a whole set, so clients can study it in one request.
MAX_CARDS_PER_SET = 100

WordSetName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
CardIds = Annotated[list[uuid.UUID], Field(max_length=MAX_CARDS_PER_SET)]


class CreateWordSetRequest(BaseModel):
    name: WordSetName
    card_ids: CardIds = []


class UpdateWordSetRequest(BaseModel):
    name: WordSetName | None = None
    card_ids: CardIds | None = None


class WordSetResponse(BaseModel):
    id: uuid.UUID
    name: str
    card_ids: list[uuid.UUID]


class DeleteWordSetResponse(BaseModel):
    deleted: bool
