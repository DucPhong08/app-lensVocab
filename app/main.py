from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from app.bootstrap import setup_beanie
from app.database import close_motor_client, get_motor_client
from app.redis_client import close_redis_pool, get_redis, get_redis_pool

logger = logging.getLogger(__name__)
_UNSET = object()

_OPENAPI_TAGS = [
    {"name": "Health", "description": "Liveness and MongoDB/Redis readiness probes."},
    {
        "name": "Auth",
        "description": "Account registration, password/Google sign-in, and session profile.",
    },
    {
        "name": "Vision",
        "description": "AI photo object detection, multi-object selection, and SSE streaming.",
    },
    {
        "name": "Flashcards",
        "description": "Vocabulary confirmation, paginated library, audio, and personal images.",
    },
    {"name": "Review", "description": "Daily SM-2 spaced-repetition queue and idempotent grading."},
    {"name": "Users", "description": "Learning preferences, tier limits, and account deletion."},
    {
        "name": "Admin",
        "description": "Live system quota, threshold, and maintenance configuration.",
    },
]


def _error_response(
    status_code: int,
    message: str,
    error: str,
    *,
    detail: Any = _UNSET,
    data: Any = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "status_code": status_code,
            "message": message,
            "error": error,
            "data": data,
            "detail": message if detail is _UNSET else detail,
        },
        headers=headers,
    )


def _image_too_large_response() -> JSONResponse:
    return _error_response(413, "IMAGE_TOO_LARGE", HTTPStatus(413).phrase)


MAX_REQUEST_BODY_BYTES = 6 * 1024 * 1024


class _ProcessTimeMiddleware:
    """Attach X-Process-Time header and reject oversized request bodies before spooling."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        response_started = False

        async def send_timed(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                elapsed = f"{(time.perf_counter() - start) * 1000:.2f}ms".encode("ascii")
                headers = [*message.get("headers", []), (b"x-process-time", elapsed)]
                message = {**message, "headers": headers}
            await send(message)

        for key, raw_value in scope.get("headers", ()):
            if key == b"content-length":
                try:
                    too_large = int(raw_value) > MAX_REQUEST_BODY_BYTES
                except ValueError:
                    too_large = True
                if too_large:
                    resp = _image_too_large_response()
                    await resp(scope, receive, send_timed)
                    return
                break

        received_bytes = 0

        async def receive_bounded():
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > MAX_REQUEST_BODY_BYTES:
                    scope["_body_too_large"] = True
                    # Raise MultiPartException so Starlette closes in-progress SpooledTemporaryFiles.
                    raise MultiPartException("IMAGE_TOO_LARGE")
            return message

        try:
            await self.app(scope, receive_bounded, send_timed)
        except MultiPartException:
            if not response_started and scope.get("_body_too_large"):
                resp = _image_too_large_response()
                await resp(scope, receive, send_timed)
            else:
                raise


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_redis_pool()
    get_motor_client()
    try:
        await setup_beanie()
        yield
    finally:
        from app.services.ai_service import close_aws_clients
        from app.services.cache_service import finish_generation
        from app.services.card_image_service import close_storage_client, finish_image_operations
        from app.services.google_auth_service import close_google_session

        await finish_image_operations()
        await finish_generation()
        close_storage_client()
        close_aws_clients()
        close_google_session()
        await close_redis_pool()
        close_motor_client()


def create_app() -> FastAPI:
    app = FastAPI(
        title="LensVocab API",
        version="1.0.0",
        description="AI-powered English vocabulary learning from real-world photos with SM-2 spaced repetition.",
        openapi_tags=_OPENAPI_TAGS,
        lifespan=lifespan,
        docs_url="/api",
        swagger_ui_parameters={"defaultModelsExpandDepth": -1, "displayRequestDuration": True},
    )
    app.add_middleware(_ProcessTimeMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health", tags=["Health"], summary="Liveness check")
    async def health_check():
        return {"status": "ok"}

    @app.get("/health/ready", tags=["Health"], summary="MongoDB and Redis readiness check")
    async def readiness_check():
        try:
            await asyncio.gather(get_motor_client().admin.command("ping"), get_redis().ping())
            return {"status": "ready"}
        except Exception as exc:
            logger.warning("readiness_check_failed type=%s", type(exc).__name__)
            return _error_response(503, "SERVICE_UNAVAILABLE", "Service Unavailable")

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        if request.scope.get("_body_too_large"):
            return _image_too_large_response()
        phrase = (
            HTTPStatus(exc.status_code).phrase
            if exc.status_code in HTTPStatus._value2member_map_
            else "HTTP_ERROR"
        )
        return _error_response(
            exc.status_code,
            exc.detail if isinstance(exc.detail, str) else str(exc.detail),
            phrase,
            detail=exc.detail,
            headers=exc.headers,
        )

    @app.exception_handler(MultiPartException)
    async def multipart_exception_handler(request: Request, exc: MultiPartException):
        if request.scope.get("_body_too_large"):
            return _image_too_large_response()
        return _error_response(400, exc.message, HTTPStatus(400).phrase)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        # Strip raw user input so passwords or tokens are never echoed back.
        details = jsonable_encoder(
            [{k: v for k, v in err.items() if k != "input"} for err in exc.errors()]
        )
        return _error_response(
            422, "VALIDATION_ERROR", "Unprocessable Entity", detail=details, data=details
        )

    @app.exception_handler(PyMongoError)
    async def database_exception_handler(request: Request, exc: PyMongoError):
        logger.error("database_unavailable type=%s", type(exc).__name__)
        return _error_response(503, "DATABASE_UNAVAILABLE", "Service Unavailable")

    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        logger.exception("unhandled_server_exception: %s", exc)
        return _error_response(500, "INTERNAL_SERVER_ERROR", "Internal Server Error")

    from app.routers import admin, auth, flashcards, review, users, vision, word_sets

    app.include_router(auth.router, tags=["Auth"])
    app.include_router(users.router, tags=["Users"])
    app.include_router(admin.router, tags=["Admin"])
    app.include_router(vision.router, prefix="/vision", tags=["Vision"])
    app.include_router(flashcards.router, tags=["Flashcards"])
    app.include_router(word_sets.router, tags=["Word Sets"])
    app.include_router(review.router, tags=["Review"])
    return app


app = create_app()
