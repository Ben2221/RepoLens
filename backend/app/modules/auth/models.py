"""Auth persistence model.

refresh_tokens implements *rotation with reuse detection*:

* Every login starts a new token **family** (one per device/session).
* Each refresh revokes the presented token and issues a successor in the same
  family (``replaced_by_id`` links the chain, useful for auditing).
* If an already-revoked token is presented again, someone replayed a stolen
  token (or the legitimate client after the thief already rotated). We cannot
  tell which, so the **whole family is revoked**: both parties are logged out
  and the thief's copy becomes useless.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, LargeBinary, String, Text, Uuid, func, true
from sqlalchemy.dialects.postgresql import CITEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base, TimestampMixin
from app.shared.ids import uuid7


class User(TimestampMixin, Base):
    __tablename__ = "users"
    # Fetch server-generated values (created_at, is_active...) via RETURNING in
    # the INSERT/UPDATE itself. Otherwise SQLAlchemy would lazy-load them on
    # first access, which is an error (MissingGreenlet) under asyncio.
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    # citext: case-insensitive comparisons *and* uniqueness, so "A@x.com" and
    # "a@x.com" cannot both register, without lower() calls everywhere.
    email: Mapped[str] = mapped_column(CITEXT(), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(100))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=true(), nullable=False)


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    family_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True, nullable=False)
    # SHA-256 of the token; the raw token exists only in the client's cookie.
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    replaced_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("refresh_tokens.id", ondelete="SET NULL")
    )
