from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import bcrypt
from jose import JWTError, jwt
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.models.user import User


class EmailAlreadyRegisteredError(Exception):
    pass


class InvalidCredentialsError(Exception):
    pass


class UserInactiveError(Exception):
    pass


class UsernameAlreadyRegisteredError(Exception):
    pass


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))
    except ValueError:
        return False


def create_access_token(user_id: uuid.UUID, expires_delta: timedelta | None = None) -> str:
    now = datetime.now(UTC)
    lifetime = (
        expires_delta
        if expires_delta is not None
        else timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    return jwt.encode(
        {"sub": str(user_id), "iat": now, "exp": now + lifetime},
        settings.SECRET_KEY,
        algorithm=settings.ALGORITHM,
    )


def decode_access_token(token: str) -> str | None:
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM]).get("sub")
    except JWTError:
        return None


async def register_user(
    username: str, password: str, display_name: str | None = None, *, email: str | None = None
) -> User:
    username = username.strip().lower()
    email = (email.strip().lower() or None) if email else None
    if await User.find_one({"username": username}) is not None:
        raise UsernameAlreadyRegisteredError("USERNAME_ALREADY_REGISTERED")
    if email and await User.find_one({"email": email}) is not None:
        raise EmailAlreadyRegisteredError("EMAIL_ALREADY_REGISTERED")
    user = User(
        username=username,
        email=email,
        hashed_password=await asyncio.to_thread(hash_password, password),
        display_name=(display_name.strip() or None) if display_name is not None else None,
    )
    try:
        await user.insert()
    except DuplicateKeyError as exc:
        if email and await User.find_one({"email": email}) is not None:
            raise EmailAlreadyRegisteredError("EMAIL_ALREADY_REGISTERED") from exc
        raise UsernameAlreadyRegisteredError("USERNAME_ALREADY_REGISTERED") from exc
    return user


async def authenticate_user(username: str, password: str) -> User:
    identity = username.strip().lower()
    user = await User.find_one({"email" if "@" in identity else "username": identity})
    if (
        user is None
        or not user.hashed_password
        or not await asyncio.to_thread(verify_password, password, user.hashed_password)
    ):
        raise InvalidCredentialsError("INVALID_CREDENTIALS")
    if not user.is_active:
        raise UserInactiveError("USER_INACTIVE")
    return user
