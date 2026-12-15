from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any

from botocore.exceptions import BotoCoreError, ClientError

from app.config import settings
from app.models.setting import SystemSetting
from app.models.user import User
from app.schemas.vision import BoundingBoxSchema, ScanResponse
from app.services.ai_service import detect_image_labels
from app.services.cache_service import get_flashcard, stream_flashcard
from app.services.degradation_service import DegradationResult, evaluate_vision_result
from app.services.system_setting_service import fetch_system_settings
from app.services.tier_service import scan_settings
from app.services.vision_selection_service import detected_objects as scan_objects

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = logging.getLogger(__name__)
_STREAM_VISION_FIELDS = {
    "status",
    "selected_object_id",
    "keyword",
    "confidence",
    "bounding_box",
    "categories",
    "aliases",
    "parents",
    "detected_objects",
    "message",
}


def _format_sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def _analyze_image(
    image_bytes: bytes, user: User | None, system_settings: SystemSetting
) -> ScanResponse:
    options = scan_settings(user, system_settings)
    threshold_pct = options.confidence_threshold * 100
    extra = (
        {"min_confidence": threshold_pct}
        if threshold_pct < settings.REKOGNITION_MIN_CONFIDENCE
        else {}
    )
    result = await detect_image_labels(
        image_bytes, max_labels=options.max_detected_objects, **extra
    )
    objects = scan_objects(result, options, user)
    analysis = await evaluate_vision_result(
        keyword=result.top_label,
        confidence=result.top_confidence,
        raw_description=result.raw_description,
        options=options,
    )
    top_box = result.top_bounding_box if analysis.status == DegradationResult.OK else None
    box = (
        BoundingBoxSchema(
            width=top_box.width, height=top_box.height, left=top_box.left, top=top_box.top
        )
        if top_box
        else None
    )
    selected_id = (
        next(
            (
                item.object_id
                for item in objects
                if item.keyword.casefold() == (result.top_label or "").casefold()
                and item.bounding_box is not None
            ),
            None,
        )
        if box
        else None
    )
    return ScanResponse(
        status=analysis.status.value,
        selected_object_id=selected_id,
        keyword=analysis.keyword,
        confidence=analysis.confidence,
        message=analysis.message,
        bounding_box=box,
        detected_objects=objects,
        categories=result.top_categories,
        aliases=result.top_aliases,
        parents=result.top_parents,
    )


async def execute_vision_scan(
    image_bytes: bytes,
    current_user: User | None,
    redis: Redis,
    *,
    system_settings: SystemSetting | None = None,
) -> ScanResponse:
    sys_cfg = system_settings or await fetch_system_settings()
    scan = await _analyze_image(image_bytes, current_user, sys_cfg)
    if scan.status == DegradationResult.UNRECOGNIZABLE:
        return scan
    payload = await get_flashcard(keyword=scan.keyword, redis=redis)  # type: ignore[arg-type]
    return ScanResponse(**{**scan.model_dump(), **payload.to_dict()})


async def execute_vision_stream(
    image_bytes: bytes,
    current_user: User,
    redis: Redis,
    *,
    system_settings: SystemSetting | None = None,
) -> AsyncGenerator[str, None]:
    sys_cfg = system_settings or await fetch_system_settings()
    yield _format_sse(
        "status", {"step": "START", "message": "Đang phân tích hình ảnh qua AWS Rekognition..."}
    )
    try:
        scan = await _analyze_image(image_bytes, current_user, sys_cfg)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        detail = (
            "INVALID_IMAGE_DATA"
            if code in ("InvalidImageFormatException", "ImageTooLargeException")
            else "AWS_VISION_UNAVAILABLE"
        )
        yield _format_sse("error", {"step": "ERROR", "detail": detail})
        return
    except BotoCoreError as exc:
        logger.error("aws_stream_rekognition_failed: %s", exc)
        yield _format_sse("error", {"step": "ERROR", "detail": "AWS_VISION_UNAVAILABLE"})
        return

    yield _format_sse(
        "vision_detected",
        {"step": "VISION_DETECTED", **scan.model_dump(include=_STREAM_VISION_FIELDS)},
    )
    if scan.status == DegradationResult.UNRECOGNIZABLE:
        yield _format_sse("done", {"step": "DONE", "status": "UNRECOGNIZABLE"})
        return
    async for chunk in stream_flashcard(scan.keyword, redis):  # type: ignore[arg-type]
        yield _format_sse(chunk["event"], chunk["data"])
