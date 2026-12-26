from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from redis.exceptions import RedisError

from app.dependencies.auth import get_current_user
from app.models.user import User
from app.redis_client import get_redis
from app.schemas.auth import (
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    GoogleLoginRequest,
    GoogleTokenResponse,
    LoginRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenResponse,
    UserMeResponse,
)
from app.services.auth_service import (
    EmailAlreadyRegisteredError,
    InvalidCredentialsError,
    UserInactiveError,
    UsernameAlreadyRegisteredError,
    authenticate_user,
    create_access_token,
    register_user,
)
from app.services.google_auth_service import (
    GoogleAuthError,
    authenticate_google_with_status,
    link_google,
)
from app.services.guest_quota_service import AuthRateLimitError, consume_auth_quota
from app.services.password_reset_service import (
    EmailNotRegisteredError,
    InvalidOrExpiredOtpError,
    OtpTooManyAttemptsError,
    PasswordResetDeliveryError,
    PasswordResetNotConfiguredError,
    confirm_password_reset,
    request_password_reset,
)
from app.services.user_service import read_profile

router = APIRouter()


AuthAction = Literal["login", "register", "google", "forgot_password", "reset_password"]


async def _enforce_auth_limit(request: Request, action: AuthAction) -> None:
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
    return await read_profile(current_user)


@router.post(
    "/auth/forgot-password",
    response_model=ForgotPasswordResponse,
    summary="Request a password reset OTP by email",
)
async def forgot_password(request: Request, body: ForgotPasswordRequest) -> ForgotPasswordResponse:
    await _enforce_auth_limit(request, "forgot_password")
    try:
        return await request_password_reset(body.email, get_redis())
    except EmailNotRegisteredError as exc:
        raise HTTPException(status_code=404, detail="EMAIL_NOT_REGISTERED") from exc
    except UserInactiveError as exc:
        raise HTTPException(status_code=403, detail="USER_INACTIVE") from exc
    except PasswordResetNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail="PASSWORD_RESET_NOT_CONFIGURED") from exc
    except PasswordResetDeliveryError as exc:
        raise HTTPException(status_code=503, detail="PASSWORD_RESET_DELIVERY_FAILED") from exc
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="REDIS_CONNECTION_FAILED") from exc


@router.post("/auth/reset-password", summary="Set a new password with the emailed OTP")
async def reset_password(request: Request, body: ResetPasswordRequest) -> dict[str, str]:
    await _enforce_auth_limit(request, "reset_password")
    try:
        await confirm_password_reset(body.email, body.otp, body.new_password, get_redis())
    except InvalidOrExpiredOtpError as exc:
        raise HTTPException(status_code=400, detail="INVALID_OR_EXPIRED_OTP") from exc
    except OtpTooManyAttemptsError as exc:
        raise HTTPException(status_code=429, detail="OTP_TOO_MANY_ATTEMPTS") from exc
    except UserInactiveError as exc:
        raise HTTPException(status_code=403, detail="USER_INACTIVE") from exc
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="REDIS_CONNECTION_FAILED") from exc
    return {"message": "PASSWORD_RESET_SUCCESS"}


@router.post(
    "/auth/google",
    response_model=GoogleTokenResponse,
    summary="Register or sign in with Google ID token",
    description=(
        "Verify the Google ID token before issuing an app session. "
        "A new Google identity creates an account (is_new_user=true); "
        "an already linked identity signs in (is_new_user=false). "
        "An email belonging to another account requires authenticated linking (409)."
    ),
)
async def google_login(request: Request, body: GoogleLoginRequest) -> GoogleTokenResponse:
    await _enforce_auth_limit(request, "google")
    try:
        user, is_new_user = await authenticate_google_with_status(body.id_token)
    except GoogleAuthError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    except UserInactiveError as exc:
        raise HTTPException(status_code=403, detail="USER_INACTIVE") from exc
    return GoogleTokenResponse(access_token=create_access_token(user.id), is_new_user=is_new_user)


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
