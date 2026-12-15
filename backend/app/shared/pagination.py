"""Cursor (keyset) pagination.

Why not ``OFFSET``? ``OFFSET 10000`` makes Postgres read and discard 10,000
rows on every request (O(offset)), and rows inserted between page loads shift
everything, producing duplicates or gaps. Keyset pagination remembers the
last key seen and asks for ``WHERE id < :cursor ORDER BY id DESC LIMIT n``: an
index range scan that costs the same on page 1 and page 1000.

Our ids are UUIDv7 (time-ordered), so ordering by id is ordering by creation.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Query
from pydantic import BaseModel

from app.core.errors import AppError

DEFAULT_LIMIT = 20
MAX_LIMIT = 100


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None = None


class InvalidCursorError(AppError):
    code = "invalid_cursor"
    title = "Invalid pagination cursor"


def parse_cursor(cursor: str | None) -> uuid.UUID | None:
    if cursor is None:
        return None
    try:
        return uuid.UUID(cursor)
    except ValueError as exc:
        raise InvalidCursorError() from exc


CursorParam = Annotated[str | None, Query(description="Opaque cursor from a previous page")]
LimitParam = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
