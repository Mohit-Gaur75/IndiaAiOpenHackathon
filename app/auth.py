import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any
import jwt
from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from app.config import settings
from app.models import UserRole

bearer_scheme = HTTPBearer(auto_error=False)


class AppError(HTTPException):
    def __init__(self, status_code: int, code: str, message: str, details: Any = None):
        super().__init__(
            status_code=status_code,
            detail={"error": {"code": code, "message": message, "details": details}},
        )


def hash_password(password: str) -> str:
    return hashlib.sha256(f"tomato:{password}".encode("utf-8")).hexdigest()


def verify_password(password: str, password_hash: str) -> bool:
    return hash_password(password) == password_hash


def create_access_token(user_id: str, role: UserRole | str, actor_id: str | None = None) -> str:
    now = datetime.now(timezone.utc)
    exp = now + timedelta(minutes=settings.JWT_EXPIRE_MINUTES)
    payload: dict[str, Any] = {
        "sub": user_id,
        "role": role.value if isinstance(role, UserRole) else role,
        "actor_id": actor_id or user_id,
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def decode_access_token(token: str) -> dict[str, Any]:
    try:
        return jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise AppError(status.HTTP_401_UNAUTHORIZED, "TOKEN_EXPIRED", "Authentication token has expired")
    except jwt.PyJWTError:
        raise AppError(status.HTTP_401_UNAUTHORIZED, "INVALID_TOKEN", "Invalid authentication token")


class CurrentUser:
    def __init__(self, user_id: str, role: UserRole, actor_id: str):
        self.user_id = user_id
        self.role = role
        self.actor_id = actor_id


async def get_current_user(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    token: str | None = Query(default=None, include_in_schema=False),
) -> CurrentUser:
    raw_token = creds.credentials if creds else token
    if not raw_token:
        raise AppError(status.HTTP_401_UNAUTHORIZED, "UNAUTHORIZED", "Missing bearer token")

    payload = decode_access_token(raw_token)
    try:
        role = UserRole(payload["role"])
    except Exception:
        raise AppError(status.HTTP_401_UNAUTHORIZED, "INVALID_TOKEN", "Invalid role in token")

    return CurrentUser(
        user_id=str(payload["sub"]),
        role=role,
        actor_id=str(payload.get("actor_id") or payload["sub"]),
    )


def require_roles(*allowed_roles: UserRole):
    async def _dependency(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if user.role not in allowed_roles and user.role != UserRole.ADMIN:
            raise AppError(
                status.HTTP_403_FORBIDDEN,
                "FORBIDDEN",
                f"Role '{user.role.value}' is not authorized for this action",
            )
        return user

    return _dependency
