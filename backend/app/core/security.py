"""
Security primitives: password hashing (bcrypt) and session tokens (JWT).

Kept dependency-light: bcrypt + PyJWT only. No passlib (avoids the well-known
bcrypt version warnings) — we call bcrypt directly.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import bcrypt
import jwt

from app.core.config import settings


# ── Passwords ───────────────────────────────────────────────────
def hash_password(plain: str) -> str:
    """Return a bcrypt hash (utf-8 string) for storage."""
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(plain.encode("utf-8"), salt).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    """Constant-time verify a plaintext password against a stored hash."""
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except (ValueError, TypeError):
        return False


# ── JWT session tokens ──────────────────────────────────────────
def create_access_token(
    *, user_id: int, role: str, extra: dict | None = None
) -> str:
    """Issue a signed JWT with a short lifetime (settings.SESSION_MINUTES)."""
    now = datetime.now(timezone.utc)
    payload: dict = {
        "sub": str(user_id),
        "role": role,
        "iat": now,
        "exp": now + timedelta(minutes=settings.SESSION_MINUTES),
    }
    if extra:
        payload.update(extra)
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_access_token(token: str) -> dict | None:
    """Return the payload dict if valid & unexpired, else None."""
    try:
        return jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
    except jwt.PyJWTError:
        return None
