"""Access tokens (HS256 JWT) and opaque refresh tokens."""

import hashlib
import secrets
import uuid
from datetime import timedelta
from typing import Any

import jwt

from src.common.errors import Unauthorized
from src.common.time import utcnow
from src.config import get_settings


def create_access_token(person_id: uuid.UUID, session_id: uuid.UUID) -> tuple[str, int]:
    """Returns (jwt, expires_in_seconds). `sid` is the session family id."""
    settings = get_settings()
    ttl = settings.access_token_ttl_minutes * 60
    now = utcnow()
    claims = {
        "sub": str(person_id),
        "sid": str(session_id),
        "typ": "access",
        "iat": now,
        "exp": now + timedelta(seconds=ttl),
    }
    return jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm), ttl


def decode_access_token(token: str) -> tuple[uuid.UUID, uuid.UUID | None]:
    """Returns (person_id, session_id). Raises Unauthorized(invalid_token) on any problem."""
    settings = get_settings()
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["exp", "sub"]},
        )
        if claims.get("typ") != "access":
            raise ValueError("not an access token")
        person_id = uuid.UUID(claims["sub"])
        sid = uuid.UUID(claims["sid"]) if claims.get("sid") else None
    except (jwt.PyJWTError, ValueError, TypeError, KeyError) as exc:
        raise Unauthorized("Invalid or expired access token", code="invalid_token") from exc
    return person_id, sid


def new_refresh_token() -> str:
    return secrets.token_urlsafe(48)


def hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
