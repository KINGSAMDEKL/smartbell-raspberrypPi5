"""
Authentication & authorization dependencies.

The session token lives in an httpOnly cookie. These helpers resolve the
current user from that cookie and provide role-gating dependencies.

Identity always comes from the SIGNED TOKEN, never from request body/query —
this is what makes "postpone MY class" trustworthy (a user cannot impersonate
another by typing their name).
"""
from __future__ import annotations

from collections.abc import Callable

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import decode_access_token
from app.db.session import get_db
from app.models.db_models import User
from app.models.enums import Role


def _extract_token(request: Request) -> str | None:
    """Token from cookie (browser) or Authorization: Bearer (API/WS)."""
    token = request.cookies.get(settings.COOKIE_NAME)
    if token:
        return token
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:]
    return None


def get_current_user_optional(
    request: Request, db: Session = Depends(get_db)
) -> User | None:
    """Return the logged-in user, or None if not authenticated/expired."""
    token = _extract_token(request)
    if not token:
        return None
    payload = decode_access_token(token)
    if not payload:
        return None
    user_id = payload.get("sub")
    if user_id is None:
        return None
    user = db.get(User, int(user_id))
    if user is None or not user.is_active:
        return None
    return user


def get_current_user(
    user: User | None = Depends(get_current_user_optional),
) -> User:
    """Require an authenticated user (401 otherwise)."""
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )
    return user


def require_roles(*roles: Role) -> Callable[..., User]:
    """Dependency factory: allow only the given roles (403 otherwise)."""
    allowed = set(roles)

    def _checker(user: User = Depends(get_current_user)) -> User:
        if user.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to perform this action.",
            )
        return user

    return _checker


def require_min_rank(min_role: Role) -> Callable[..., User]:
    """Dependency factory: allow roles at or above the given rank."""

    def _checker(user: User = Depends(get_current_user)) -> User:
        if user.role.rank < min_role.rank:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to perform this action.",
            )
        return user

    return _checker


# Convenience role groups used across the app
ADMIN_ROLES = (Role.SYSTEM_ADMIN, Role.HEAD_MASTER, Role.ACADEMIC_MASTER)


def is_admin_like(user: User) -> bool:
    """Users who can see the Admin Panel (content differs by exact role)."""
    return user.role in ADMIN_ROLES
