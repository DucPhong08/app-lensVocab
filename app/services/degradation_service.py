from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum

from app.schemas.vision import ScanSettings
from app.services.ai_service import fallback_keyword_from_context

logger = logging.getLogger(__name__)
_FALLBACK_MESSAGE = "Không nhận rõ vật thể chính, đề xuất học từ bối cảnh chung."
_UNRECOGNIZABLE_MESSAGE = "Không nhận diện được vật thể trong ảnh, vui lòng nhập từ vựng thủ công."


class DegradationResult(StrEnum):
    OK = "OK"
    FALLBACK_CONTEXT = "FALLBACK"
    UNRECOGNIZABLE = "AI_COULD_NOT_RECOGNIZE"


@dataclass
class VisionAnalysis:
    status: DegradationResult
    keyword: str | None = None
    confidence: float = 0.0
    message: str | None = None


async def evaluate_vision_result(
    keyword: str | None,
    confidence: float,
    raw_description: str,
    *,
    options: ScanSettings,
) -> VisionAnalysis:
    if keyword and options.accepts_confidence(confidence):
        return VisionAnalysis(DegradationResult.OK, keyword.lower().strip(), confidence)
    if not raw_description.strip():
        return VisionAnalysis(
            DegradationResult.UNRECOGNIZABLE, confidence=confidence, message=_UNRECOGNIZABLE_MESSAGE
        )
    logger.info("vision_low_confidence confidence=%.1f keyword=%s", confidence, keyword)
    try:
        fallback_kw = await fallback_keyword_from_context(raw_description)
    except Exception as exc:
        logger.error("bedrock_fallback_failed: %s", exc)
        fallback_kw = None
    if fallback_kw:
        return VisionAnalysis(
            DegradationResult.FALLBACK_CONTEXT,
            fallback_kw.lower().strip(),
            confidence,
            _FALLBACK_MESSAGE,
        )
    return VisionAnalysis(
        DegradationResult.UNRECOGNIZABLE, confidence=confidence, message=_UNRECOGNIZABLE_MESSAGE
    )
