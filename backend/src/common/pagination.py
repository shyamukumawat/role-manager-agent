"""Cursor pagination. IDs are UUIDv7 (time-ordered), so `ORDER BY id` is stable and the cursor
is simply the last id of the previous page, base64-encoded."""

import base64
import uuid
from typing import Any

from pydantic import BaseModel
from sqlalchemy import Select
from sqlalchemy.orm import Session

from src.common.errors import BadRequest

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None = None


def encode_cursor(value: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(value.bytes).decode().rstrip("=")


def decode_cursor(cursor: str) -> uuid.UUID:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        return uuid.UUID(bytes=base64.urlsafe_b64decode(padded))
    except (ValueError, TypeError) as exc:
        raise BadRequest("Invalid cursor", code="invalid_cursor") from exc


def paginate(
    db: Session, stmt: Select[Any], id_column: Any, limit: int | None, cursor: str | None
) -> tuple[list[Any], str | None]:
    """Apply cursor + limit to `stmt` (which must select one ORM entity).
    Returns (rows, next_cursor)."""
    limit = max(1, min(limit or DEFAULT_LIMIT, MAX_LIMIT))
    if cursor:
        stmt = stmt.where(id_column > decode_cursor(cursor))
    rows = list(db.scalars(stmt.order_by(id_column).limit(limit + 1)))
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = encode_cursor(rows[-1].id)
    return rows, next_cursor
