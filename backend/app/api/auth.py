"""
Authentication endpoints: login, logout, me, change-password.

Login accepts EITHER email or username in the single `identifier` field.
On success a short-lived JWT is set as an httpOnly cookie.
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.security import (
    create_access_token,
    hash_password,
    verify_password,
)
from app.db.session import get_db
from app.models.db_models import User

router = APIRouter(prefix="/api/auth", tags=["auth"])


# ── Schemas ─────────────────────────────────────────────────────
class LoginRequest(BaseModel):
    identifier: str = Field(..., description="email or username")
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=6)


class UserOut(BaseModel):
    id: int
    username: str
    email: str
    title: str
    full_name: str
    display_name: str
    role: str
    avatar_url: str | None = None
    theme: str = "dark"

    @classmethod
    def from_user(cls, u: User) -> "UserOut":
        return cls(
            id=u.id,
            username=u.username,
            email=u.email,
            title=u.title,
            full_name=u.full_name,
            display_name=u.display_name,
            role=u.role.value,
            avatar_url=u.avatar_url,
            theme=(u.settings.theme if u.settings else "dark"),
        )


# ── Helpers ─────────────────────────────────────────────────────
def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=settings.COOKIE_NAME,
        value=token,
        max_age=settings.SESSION_MINUTES * 60,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        path="/",
    )


# ── Endpoints ───────────────────────────────────────────────────
@router.post("/login", response_model=UserOut)
def login(
    body: LoginRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    ident = body.identifier.strip().lower()
    user = db.scalar(
        select(User).where(
            (func.lower(User.email) == ident) | (func.lower(User.username) == ident)
        )
    )
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email/username or password.",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account is disabled. Contact the administrator.",
        )

    user.last_login = datetime.utcnow()
    db.commit()

    token = create_access_token(user_id=user.id, role=user.role.value)
    _set_session_cookie(response, token)
    return UserOut.from_user(user)


@router.post("/logout")
def logout(response: Response):
    response.delete_cookie(settings.COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return UserOut.from_user(user)


@router.post("/change-password")
def change_password(
    body: ChangePasswordRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not verify_password(body.current_password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect.",
        )
    user.password_hash = hash_password(body.new_password)
    db.commit()
    return {"ok": True, "message": "Password updated successfully."}


# ── User Settings ───────────────────────────────────────────────
class UpdateSettingsRequest(BaseModel):
    theme: str | None = None
    font_size: int | None = None
    sidebar_open: bool | None = None
    notifications: bool | None = None


class UpdateProfileRequest(BaseModel):
    full_name: str | None = None
    title: str | None = None
    email: str | None = None
    phone: str | None = None


@router.get("/settings")
def get_settings(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.models.db_models import UserSettings as US
    s = user.settings
    if not s:
        s = US(user_id=user.id, theme="dark", font_size=15, sidebar_open=True, notifications=True)
        db.add(s)
        db.commit()
        db.refresh(s)
    return {
        "theme": s.theme,
        "font_size": s.font_size,
        "sidebar_open": s.sidebar_open,
        "notifications": s.notifications,
    }


@router.put("/settings")
def update_settings(
    body: UpdateSettingsRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.models.db_models import UserSettings as US
    s = user.settings
    if not s:
        s = US(user_id=user.id)
        db.add(s)

    if body.theme is not None:
        if body.theme not in ("light", "dark", "system", "oled"):
            raise HTTPException(400, "Invalid theme.")
        s.theme = body.theme
    if body.font_size is not None:
        if body.font_size < 12 or body.font_size > 24:
            raise HTTPException(400, "Font size must be between 12 and 24.")
        s.font_size = body.font_size
    if body.sidebar_open is not None:
        s.sidebar_open = body.sidebar_open
    if body.notifications is not None:
        s.notifications = body.notifications

    db.commit()
    return {"ok": True, "message": "Settings saved."}


@router.put("/profile")
def update_profile(
    body: UpdateProfileRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if body.full_name is not None:
        if len(body.full_name.strip()) < 2:
            raise HTTPException(400, "Name must be at least 2 characters.")
        user.full_name = body.full_name.strip()
    if body.title is not None:
        user.title = body.title.strip()
    if body.email is not None:
        existing = db.scalar(
            select(User).where(User.email == body.email.lower().strip(), User.id != user.id)
        )
        if existing:
            raise HTTPException(400, "Email already in use.")
        user.email = body.email.lower().strip()
    if body.phone is not None:
        user.phone = body.phone.strip() or None

    db.commit()
    return {"ok": True, "message": "Profile updated.", "display_name": user.display_name}
