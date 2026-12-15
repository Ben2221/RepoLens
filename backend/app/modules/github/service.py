"""Linking a RepoLens user to a GitHub account.

``state`` is a signed token that names the user who started the flow. The callback is an
ordinary authenticated request, so a link that an attacker prepared with their own GitHub
account fails: its ``state`` names somebody else. It needs no table, and replaying it is
pointless because GitHub accepts each code once.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import timedelta

import jwt
from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import Settings
from app.core.errors import AppError, NotFoundError, ServiceUnavailableError
from app.core.logging import get_logger
from app.modules.auth.models import User
from app.modules.github.app_client import AuthorizationRejectedError, GitHubApp, GitHubIdentity
from app.modules.github.models import GitHubAccount
from app.modules.github.schemas import GitHubAccountOut
from app.modules.ingestion.errors import IngestionError
from app.modules.repositories.models import Repository
from app.shared.clock import utcnow

log = get_logger(__name__)

STATE_AUDIENCE = "repolens-github-link"
STATE_TTL = timedelta(minutes=10)


class GitHubAccountService:
    def __init__(self, session: AsyncSession, settings: Settings, app: GitHubApp | None) -> None:
        self._session = session
        self._settings = settings
        self._app = app

    async def status(self, user: User) -> GitHubAccountOut:
        if self._app is None:
            return GitHubAccountOut(enabled=False)
        account = await self._session.get(GitHubAccount, user.id)
        return GitHubAccountOut(
            enabled=True,
            login=account.login if account else None,
            install_url=self._app.install_url,
        )

    def authorization_url(self, user: User) -> str:
        app = self._require_app()
        nonce = secrets.token_urlsafe(16)
        state = jwt.encode(
            {
                "sub": str(user.id),
                "aud": STATE_AUDIENCE,
                "exp": utcnow() + STATE_TTL,
                "jti": nonce,
            },
            self._secret,
            algorithm="HS256",
        )
        challenge = _b64(hashlib.sha256(self._code_verifier(nonce).encode()).digest())
        return app.authorize_url(state=state, code_challenge=challenge)

    async def complete(self, user: User, *, code: str, state: str) -> GitHubAccountOut:
        app = self._require_app()
        nonce = self._check_state(user, state)
        try:
            identity: GitHubIdentity = await run_in_threadpool(
                app.identify, code=code, code_verifier=self._code_verifier(nonce)
            )
        except AuthorizationRejectedError as exc:
            raise AppError(exc.detail, code=exc.code) from exc
        except IngestionError as exc:
            raise ServiceUnavailableError(
                "GitHub is unavailable, try again later", code=exc.code
            ) from exc

        previous = await self._session.get(GitHubAccount, user.id)
        if previous is not None and previous.github_user_id != identity.id:
            # The new account has to show its own access first (next update or check).
            await self._lock_private_repositories(user)
        values = {"github_user_id": identity.id, "login": identity.login}
        await self._session.execute(
            pg_insert(GitHubAccount)
            .values(user_id=user.id, **values)
            .on_conflict_do_update(
                index_elements=["user_id"], set_=values | {"updated_at": utcnow()}
            )
        )
        await self._session.commit()
        log.info("github_account_linked", user_id=str(user.id), github_user_id=identity.id)
        return GitHubAccountOut(enabled=True, login=identity.login, install_url=app.install_url)

    async def unlink(self, user: User) -> None:
        account = await self._session.get(GitHubAccount, user.id)
        if account is None:
            return
        await self._session.delete(account)
        await self._lock_private_repositories(user)
        await self._session.commit()
        log.info("github_account_unlinked", user_id=str(user.id))

    # --- Helpers -----------------------------------------------------------------------------

    async def _lock_private_repositories(self, user: User) -> None:
        await self._session.execute(
            update(Repository)
            .where(
                Repository.owner_id == user.id,
                Repository.private,
                Repository.access_lost_at.is_(None),
            )
            .values(access_lost_at=utcnow())
        )

    def _require_app(self) -> GitHubApp:
        if self._app is None:
            raise NotFoundError("No GitHub App is configured", code="github_app_not_configured")
        return self._app

    @property
    def _secret(self) -> str:
        return self._settings.secret_key.get_secret_value()

    def _code_verifier(self, nonce: str) -> str:
        """Derived instead of stored: only this server can compute it from the nonce."""
        return _b64(hmac.digest(self._secret.encode(), f"github-pkce:{nonce}".encode(), "sha256"))

    def _check_state(self, user: User, state: str) -> str:
        try:
            claims = jwt.decode(
                state,
                self._secret,
                algorithms=["HS256"],
                audience=STATE_AUDIENCE,
                options={"require": ["sub", "exp", "aud", "jti"]},
            )
        except jwt.PyJWTError as exc:
            raise _invalid_state() from exc
        if claims["sub"] != str(user.id):
            raise _invalid_state()
        return str(claims["jti"])


def _invalid_state() -> AppError:
    return AppError(
        "This sign-in at GitHub has expired or was started by somebody else",
        code="github_state_invalid",
    )


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()
