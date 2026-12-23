from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError

from app.dependencies.auth import get_current_user
from app.models.user import User
from app.redis_client import get_redis
from app.schemas.vision import ScanResponse, SelectObjectRequest
from app.services.ai_service import BedrockOutputError, rekognition_error_detail
from app.services.guest_quota_service import (
    GuestScanLimitError,
    consume_guest_quota,
    consume_guest_selection_quota,
)
from app.services.image_codec import CardImageError
from app.services.quota_service import (
    MaintenanceModeError,
    QuotaExceededError,
    check_and_consume_quota,
    refund_quota,
)
from app.services.system_setting_service import fetch_system_settings
from app.services.vision_selection_service import (
    ObjectSelectionError,
    parse_selection_token,
    select_object,
)
from app.services.vision_service import _format_sse, execute_vision_scan, execute_vision_stream

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from app.models.setting import SystemSetting

logger = logging.getLogger(__name__)
router = APIRouter()
MAX_IMAGE_SIZE_BYTES = 5 * 1024 * 1024
ALLOWED_CONTENT_TYPES = {"image/jpeg", "image/png"}
_SCAN_ERRORS = (
    ClientError,
    BotoCoreError,
    RedisError,
    BedrockOutputError,
    GuestScanLimitError,
    MaintenanceModeError,
    QuotaExceededError,
)


async def read_validated_image(file: UploadFile) -> bytes:
    try:
        if not file.content_type or file.content_type.lower() not in ALLOWED_CONTENT_TYPES:
            raise HTTPException(status_code=400, detail="INVALID_IMAGE_FORMAT")
        image_bytes = await file.read(MAX_IMAGE_SIZE_BYTES + 1)
        if not image_bytes:
            raise HTTPException(status_code=400, detail="FILE_EMPTY")
        if len(image_bytes) > MAX_IMAGE_SIZE_BYTES:
            raise HTTPException(status_code=413, detail="IMAGE_TOO_LARGE")
        return image_bytes
    finally:
        await file.close()


def image_http_error(exc: CardImageError) -> HTTPException:
    headers = {"Retry-After": "2"} if exc.status == 429 else None
    return HTTPException(status_code=exc.status, detail=str(exc), headers=headers)


def scan_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, MaintenanceModeError):
        return HTTPException(status_code=503, detail="MAINTENANCE_MODE")
    if isinstance(exc, QuotaExceededError):
        return HTTPException(status_code=403, detail="QUOTA_EXCEEDED")
    if isinstance(exc, GuestScanLimitError):
        code = str(exc)
        return HTTPException(
            status_code=503 if code in {"MAINTENANCE_MODE", "CLIENT_IP_UNAVAILABLE"} else 429,
            detail=code,
            headers={"Retry-After": "10" if code == "GUEST_SLOW_DOWN" else "3600"},
        )
    if isinstance(exc, RedisError):
        return HTTPException(status_code=503, detail="REDIS_CONNECTION_FAILED")
    if isinstance(exc, BedrockOutputError):
        return HTTPException(status_code=502, detail="AI_CONTENT_INVALID")
    if isinstance(exc, ClientError) and rekognition_error_detail(exc) == "INVALID_IMAGE_DATA":
        return HTTPException(status_code=400, detail="INVALID_IMAGE_DATA")
    logger.warning("scan_aws_failure type=%s", type(exc).__name__)
    return HTTPException(status_code=502, detail="AWS_VISION_UNAVAILABLE")


async def _prepare_scan_context(file: UploadFile) -> tuple[bytes, Redis, SystemSetting]:
    image_bytes = await read_validated_image(file)
    redis = get_redis()
    sys_cfg = (await fetch_system_settings()).model_copy(deep=True)
    return image_bytes, redis, sys_cfg


async def _prepare_user_scan(
    file: UploadFile, current_user: User
) -> tuple[bytes, Redis, SystemSetting]:
    try:
        image_bytes, redis, sys_cfg = await _prepare_scan_context(file)
        await check_and_consume_quota(current_user, redis, system_settings=sys_cfg)
    except _SCAN_ERRORS as exc:
        raise scan_http_error(exc) from exc
    return image_bytes, redis, sys_cfg


@router.post("/scan/guest", response_model=ScanResponse, summary="Trial photo scan for guests")
async def scan_image_guest(request: Request, file: UploadFile = File(...)) -> ScanResponse:
    try:
        image_bytes, redis, sys_cfg = await _prepare_scan_context(file)
        await consume_guest_quota(request, redis, system_settings=sys_cfg)
        return await execute_vision_scan(image_bytes, None, redis, system_settings=sys_cfg)
    except _SCAN_ERRORS as exc:
        raise scan_http_error(exc) from exc


@router.post("/scan", response_model=ScanResponse, summary="Authenticated AI photo scan")
async def scan_image(
    file: UploadFile = File(...), current_user: User = Depends(get_current_user)
) -> ScanResponse:
    image_bytes, redis, sys_cfg = await _prepare_user_scan(file, current_user)
    try:
        return await execute_vision_scan(image_bytes, current_user, redis, system_settings=sys_cfg)
    except _SCAN_ERRORS as exc:
        err = scan_http_error(exc)
        if err.status_code == 502:
            await refund_quota(current_user, system_settings=sys_cfg)
        raise err from exc


@router.post("/scan/stream", summary="Authenticated SSE streaming photo scan")
async def scan_image_stream(
    file: UploadFile = File(...), current_user: User = Depends(get_current_user)
) -> StreamingResponse:
    image_bytes, redis, sys_cfg = await _prepare_user_scan(file, current_user)

    async def events() -> AsyncGenerator[str, None]:
        try:
            async for event in execute_vision_stream(
                image_bytes, current_user, redis, system_settings=sys_cfg
            ):
                if event.startswith("event: error\n") and "AWS_VISION_UNAVAILABLE" in event:
                    await refund_quota(current_user, system_settings=sys_cfg)
                yield event
        except _SCAN_ERRORS as exc:
            err = scan_http_error(exc)
            if err.status_code == 502:
                await refund_quota(current_user, system_settings=sys_cfg)
            yield _format_sse("error", {"step": "ERROR", "detail": err.detail})
        except Exception:
            logger.exception("scan_stream_failed")
            await refund_quota(current_user, system_settings=sys_cfg)
            yield _format_sse("error", {"step": "ERROR", "detail": "INTERNAL_SERVER_ERROR"})

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def object_response(
    body: SelectObjectRequest, user: User | None, *, request: Request | None = None
) -> ScanResponse:
    try:
        parsed = parse_selection_token(body.selection_token, user)
        redis = get_redis()
        if user is None and request is not None:
            await consume_guest_selection_quota(request, redis)
        return await select_object(body.selection_token, user, redis, parsed_item=parsed)
    except ObjectSelectionError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    except _SCAN_ERRORS as exc:
        raise scan_http_error(exc) from exc


@router.post("/objects/select", response_model=ScanResponse, summary="Select a detected object")
async def select_scan_object(body: SelectObjectRequest, user: User = Depends(get_current_user)):
    return await object_response(body, user)


@router.post(
    "/objects/select/guest", response_model=ScanResponse, summary="Select a detected object (guest)"
)
async def select_guest_object(request: Request, body: SelectObjectRequest):
    return await object_response(body, None, request=request)
