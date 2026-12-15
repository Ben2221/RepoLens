"""Authentication use cases.

The service talks to SQLAlchemy directly. A separate "repository" layer on top
of the ORM would add an abstraction without solving a problem we have; the
service is tested against a real PostgreSQL instead (integration tests),
because the behaviour that matters -- unique constraints, row locks,
transactions -- only exists in the real database.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ConflictError, UnauthorizedError
from app.core.logging import get_logger
from app.core.security import (
    burn_dummy_verification,
    create_access_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    password_needs_rehash,
    verify_password,
)
from app.modules.auth.models import RefreshToken, User
from app.shared.clock import Clock, utcnow
from app.shared.ids import uuid7

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class TokenPair:
    access_token: str
    access_expires_in: int
    refresh_token: str
    refresh_expires_at: datetime


class AuthService:
    def __init__(self, session: AsyncSession, settings: Settings, clock: Clock = utcnow) -> None:
        self._session = session
        self._settings = settings
        self._now = clock

    # --- Registration & login ---------------------------------------------------

    async def register(self, *, email: str, password: str, display_name: str | None) -> User:
        user = User(
            email=email,
            password_hash=await hash_password(password),
            display_name=display_name,
        )
        self._session.add(user)
        try:
            await self._session.commit()
        except IntegrityError as exc:
            # Rely on the UNIQUE constraint, not a "SELECT then INSERT" check:
            # two concurrent registrations would both pass the SELECT.
            await self._session.rollback()
            raise ConflictError("Email is already registered", code="email_taken") from exc
        log.info("user_registered", user_id=str(user.id))
        return user

    async def authenticate(self, *, email: str, password: str) -> User:
        user = await self._session.scalar(select(User).where(User.email == email))
        if user is None:
            await burn_dummy_verification(password)
            raise self._invalid_credentials()
        if not await verify_password(user.password_hash, password):
            raise self._invalid_credentials()
        if not user.is_active:
            raise UnauthorizedError("Account is disabled", code="account_disabled")
        if password_needs_rehash(user.password_hash):
            user.password_hash = await hash_password(password)
            await self._session.commit()
        return user

    async def login(self, *, email: str, password: str) -> TokenPair:
        user = await self.authenticate(email=email, password=password)
        pair = self._issue(user.id, family_id=uuid7())
        await self._session.commit()
        log.info("user_logged_in", user_id=str(user.id))
        return pair

    # --- Refresh rotation -------------------------------------------------------

    async def refresh(self, raw_token: str) -> TokenPair:
        now = self._now()
        # FOR UPDATE serialises concurrent refreshes of the same token: the
        # second waits, then sees revoked_at set and is treated as a replay.
        token = await self._session.scalar(
            select(RefreshToken)
            .where(RefreshToken.token_hash == hash_refresh_token(raw_token))
            .with_for_update()
        )
        if token is None:
            raise UnauthorizedError("Invalid refresh token", code="invalid_refresh_token")

        if token.revoked_at is not None:
            await self._revoke_family(token.family_id, now)
            await self._session.commit()
            log.warning(
                "refresh_token_reuse_detected",
                user_id=str(token.user_id),
                family_id=str(token.family_id),
            )
            raise UnauthorizedError("Refresh token reuse detected", code="refresh_token_reused")

        if token.expires_at <= now:
            raise UnauthorizedError("Refresh token expired", code="refresh_token_expired")

        user = await self._session.get(User, token.user_id)
        if user is None or not user.is_active:
            await self._revoke_family(token.family_id, now)
            await self._session.commit()
            raise UnauthorizedError("Account is disabled", code="account_disabled")

        pair, successor = self._issue_with_row(user.id, family_id=token.family_id)
        await self._session.flush()  # assign successor row before linking to it
        token.revoked_at = now
        token.replaced_by_id = successor.id
        await self._session.commit()
        return pair

    async def logout(self, raw_token: str) -> None:
        """Revoke the session (token family). Idempotent: unknown tokens are ignored."""
        token = await self._session.scalar(
            select(RefreshToken).where(RefreshToken.token_hash == hash_refresh_token(raw_token))
        )
        if token is None:
            return
        await self._revoke_family(token.family_id, self._now())
        await self._session.commit()

    # --- Helpers ------------------------------------------------------------------

    def _issue(self, user_id: uuid.UUID, *, family_id: uuid.UUID) -> TokenPair:
        pair, _ = self._issue_with_row(user_id, family_id=family_id)
        return pair

    def _issue_with_row(
        self, user_id: uuid.UUID, *, family_id: uuid.UUID
    ) -> tuple[TokenPair, RefreshToken]:
        now = self._now()
        raw = generate_refresh_token()
        expires_at = now + timedelta(seconds=self._settings.refresh_token_ttl_s)
        row = RefreshToken(
            id=uuid7(),
            user_id=user_id,
            family_id=family_id,
            token_hash=hash_refresh_token(raw),
            expires_at=expires_at,
        )
        self._session.add(row)
        access = create_access_token(user_id, settings=self._settings, now=now)
        pair = TokenPair(
            access_token=access,
            access_expires_in=self._settings.access_token_ttl_s,
            refresh_token=raw,
            refresh_expires_at=expires_at,
        )
        return pair, row

    async def _revoke_family(self, family_id: uuid.UUID, now: datetime) -> None:
        await self._session.execute(
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )

    @staticmethod
    def _invalid_credentials() -> UnauthorizedError:
        # Same message for unknown email and wrong password: no user enumeration.
        return UnauthorizedError("Invalid email or password", code="invalid_credentials")
