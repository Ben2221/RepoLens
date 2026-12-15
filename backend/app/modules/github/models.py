from __future__ import annotations

import uuid

from sqlalchemy import BigInteger, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base, TimestampMixin


class GitHubAccount(TimestampMixin, Base):
    """The GitHub account a user proved to own. No token: see app_client.py."""

    __tablename__ = "github_accounts"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    github_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    login: Mapped[str] = mapped_column(String(100), nullable=False)  # for display only
