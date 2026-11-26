from __future__ import annotations

import asyncio
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

import requests
from google.auth import exceptions
from google.auth.transport.requests import Request
from google.oauth2 import id_token
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.models.user import User
from app.schemas.auth import _EMAIL_PATTERN
from app.services.auth_service import UserInactiveError

_MAX_AGE_RE = re.compile(r"max-age=(\d+)")
_MAX_CERT_TTL_SECONDS = 21600
_http_lock = threading.Lock()
_http_session: requests.Session | None = None
_cert_cache: dict[tuple[int, str], tuple[Any, float]] = {}


def _get_google_session() -> requests.Session:
    global _http_session
    with _http_lock:
        if _http_session is None:
            _http_session = requests.Session()
        return _http_session


def close_google_session() -> None:
    global _http_session
    with _http_lock:
        session = _http_session
        _http_session = None
        _cert_cache.clear()
    if session is not None:
        session.close()


def _parse_cache_ttl(response: Any) -> int:
    headers = getattr(response, "headers", None)
    if not headers or not hasattr(headers, "get"):
        return 0
    control = headers.get("Cache-Control") or headers.get("cache-control") or ""
    if "no-store" in control or "no-cache" in control:
        return 0
    match = _MAX_AGE_RE.search(control)
    return min(int(match.group(1)), _MAX_CERT_TTL_SECONDS) if match else 0


def _cached_transport(base_request: Any):
    transport_id = id(Request)

    def fetch(url: str, method: str = "GET", **kwargs):
        kwargs.setdefault("timeout", 5)
        if method.upper() == "GET":
            cache_key = (transport_id, url)
            now = time.monotonic()
            with _http_lock:
                cached = _cert_cache.get(cache_key)
                if cached is not None and cached[1] > now:
                    return cached[0]
            response = base_request(url, method=method, **kwargs)
            ttl = _parse_cache_ttl(response) if getattr(response, "status", 0) == 200 else 0
            if ttl > 0:
                with _http_lock:
                    _cert_cache[cache_key] = (response, time.monotonic() + ttl)
            return response
        return base_request(url, method=method, **kwargs)

    return fetch


class GoogleAuthError(Exception):
    def __init__(self, code: str, status: int = 401):
        super().__init__(code)
        self.status = status


@dataclass(frozen=True)
class GoogleIdentity:
    subject: str
    email: str | None
    name: str | None


def _verify_google_token(token: str) -> GoogleIdentity:
    audience = settings.GOOGLE_WEB_CLIENT_ID.strip()
    if not audience:
        raise GoogleAuthError("GOOGLE_AUTH_NOT_CONFIGURED", 503)
    if not isinstance(token, str) or token.count(".") != 2:
        raise GoogleAuthError("GOOGLE_TOKEN_INVALID")
    try:
        transport = _cached_transport(Request(session=_get_google_session()))
        claims = id_token.verify_oauth2_token(token, transport, audience=audience)
    except exceptions.TransportError as exc:
        raise GoogleAuthError("GOOGLE_AUTH_UNAVAILABLE", 503) from exc
    except (ValueError, exceptions.GoogleAuthError) as exc:
        raise GoogleAuthError("GOOGLE_TOKEN_INVALID") from exc
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject or len(subject) > 255:
        raise GoogleAuthError("GOOGLE_TOKEN_INVALID")
    email = claims.get("email") if claims.get("email_verified") is True else None
    if email is not None:
        if (
            not isinstance(email, str)
            or len(email) > 254
            or not re.fullmatch(_EMAIL_PATTERN, email)
        ):
            raise GoogleAuthError("GOOGLE_TOKEN_INVALID")
        email = email.strip().lower()
    name = claims.get("name")
    name = (name.strip()[:100] or None) if isinstance(name, str) else None
    return GoogleIdentity(subject, email, name)


async def verify_google_token(token: str) -> GoogleIdentity:
    # Verification includes signature, audience, issuer and expiry. Never trust client profile fields.
    return await asyncio.to_thread(_verify_google_token, token)


def _active(user: User) -> User:
    if not user.is_active:
        raise UserInactiveError("USER_INACTIVE")
    return user


async def authenticate_google(token: str) -> User:
    identity = await verify_google_token(token)
    existing = await User.find_one({"google_sub": identity.subject})
    if existing is not None:
        return _active(existing)
    if identity.email and await User.find_one({"email": identity.email}) is not None:
        # An optional, unverified local email must never become proof of account ownership.
        raise GoogleAuthError("GOOGLE_ACCOUNT_LINK_REQUIRED", 409)
    user = User(
        username=f"g_{uuid.uuid4().hex[:20]}",
        email=identity.email,
        google_sub=identity.subject,
        hashed_password=None,
        display_name=identity.name,
    )
    try:
        await user.insert()
    except DuplicateKeyError as exc:
        existing = await User.find_one({"google_sub": identity.subject})
        if existing is not None:
            return _active(existing)
        if identity.email and await User.find_one({"email": identity.email}) is not None:
            raise GoogleAuthError("GOOGLE_ACCOUNT_LINK_REQUIRED", 409) from exc
        raise GoogleAuthError("GOOGLE_ACCOUNT_CONFLICT", 409) from exc
    return user


async def link_google(current_user: User, token: str) -> None:
    identity = await verify_google_token(token)
    try:
        result = await User.find_one(
            {
                "_id": current_user.id,
                "$or": [{"google_sub": None}, {"google_sub": identity.subject}],
            }
        ).update({"$set": {"google_sub": identity.subject}})
    except DuplicateKeyError as exc:
        raise GoogleAuthError("GOOGLE_ACCOUNT_ALREADY_LINKED", 409) from exc
    if result.matched_count != 1:
        raise GoogleAuthError("GOOGLE_ACCOUNT_ALREADY_LINKED", 409)
