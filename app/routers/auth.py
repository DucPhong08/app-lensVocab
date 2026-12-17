from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.dependencies.auth import get_current_user
from app.models.user import User
from app.redis_client import get_redis
from app.schemas.auth import (
    GoogleLoginRequest,
    LoginRequest,
    RegisterRequest,
    TokenResponse,
    UserMeResponse,
)
from app.schemas.user import PreferenceLimits
from app.services.auth_service import (
    EmailAlreadyRegisteredError,
    InvalidCredentialsError,
    UserInactiveError,
    UsernameAlreadyRegisteredError,
    authenticate_user,
    create_access_token,
    register_user,
)
from app.services.google_auth_service import GoogleAuthError, authenticate_google, link_google
from app.services.guest_quota_service import AuthRateLimitError, consume_auth_quota
from app.services.user_service import read_preferences_and_quota

router = APIRouter()


async def _enforce_auth_limit(request: Request, action: str) -> None:
    try:
        await consume_auth_quota(request, action, get_redis())  # type: ignore[arg-type]
    except AuthRateLimitError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="TOO_MANY_AUTH_ATTEMPTS",
            headers={"Retry-After": "60"},
        ) from exc


@router.post(
    "/auth/register",
    response_model=TokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new account",
)
async def register(request: Request, body: RegisterRequest) -> TokenResponse:
    await _enforce_auth_limit(request, "register")
    try:
        user = await register_user(
            body.username, body.password, body.display_name, email=body.email
        )
    except UsernameAlreadyRegisteredError as exc:
        raise HTTPException(status_code=409, detail="USERNAME_ALREADY_REGISTERED") from exc
    except EmailAlreadyRegisteredError as exc:
        raise HTTPException(status_code=400, detail="EMAIL_ALREADY_REGISTERED") from exc
    return TokenResponse(access_token=create_access_token(user.id))


@router.post("/auth/login", response_model=TokenResponse, summary="Sign in with username or email")
async def login(request: Request, body: LoginRequest) -> TokenResponse:
    await _enforce_auth_limit(request, "login")
    try:
        user = await authenticate_user(body.username, body.password)
    except InvalidCredentialsError as exc:
        raise HTTPException(status_code=401, detail="INVALID_CREDENTIALS") from exc
    except UserInactiveError as exc:
        raise HTTPException(status_code=403, detail="USER_INACTIVE") from exc
    return TokenResponse(access_token=create_access_token(user.id))


@router.get(
    "/auth/me", response_model=UserMeResponse, summary="Get current user profile and scan quota"
)
async def get_me(current_user: User = Depends(get_current_user)) -> UserMeResponse:
    preferences, quota_left = await read_preferences_and_quota(current_user)
    response = UserMeResponse.model_validate(current_user, from_attributes=True)
    return response.model_copy(
        update={
            "google_linked": bool(current_user.google_sub),
            "daily_quota_left": quota_left,
            "preferences": preferences.preferences,
            "scan_settings": preferences.scan_settings,
            "preference_limits": PreferenceLimits.model_validate(preferences.model_dump()),
        }
    )


@router.post("/auth/google", response_model=TokenResponse, summary="Sign in with Google ID token")
async def google_login(request: Request, body: GoogleLoginRequest) -> TokenResponse:
    await _enforce_auth_limit(request, "google")
    try:
        user = await authenticate_google(body.id_token)
    except GoogleAuthError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    except UserInactiveError as exc:
        raise HTTPException(status_code=403, detail="USER_INACTIVE") from exc
    return TokenResponse(access_token=create_access_token(user.id))


@router.post("/auth/google/link", summary="Link Google identity to current account")
async def google_link(
    body: GoogleLoginRequest, current_user: User = Depends(get_current_user)
) -> dict[str, str]:
    try:
        await link_google(current_user, body.id_token)
        return {"message": "GOOGLE_ACCOUNT_LINKED"}
    except GoogleAuthError as exc:
        # Invalid Google token must not masquerade as an expired app JWT (401).
        raise HTTPException(
            status_code=400 if exc.status == 401 else exc.status, detail=str(exc)
        ) from exc
