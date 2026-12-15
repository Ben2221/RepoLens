"""Auth dependencies used by every protected endpoint."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ForbiddenError, UnauthorizedError
from app.core.security import ExpiredTokenError, InvalidTokenError, decode_access_token
from app.infra.db import bind_tenant, get_db_session
from app.modules.auth.models import User
from app.modules.auth.service import AuthService

# auto_error=False: we raise our own problem+json 401 instead of FastAPI's 403.
_bearer = HTTPBearer(auto_error=False)

CSRF_HEADER = "X-Requested-With"


def get_settings_from_app(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


SettingsDep = Annotated[Settings, Depends(get_settings_from_app)]
SessionDep = Annotated[AsyncSession, Depends(get_db_session)]


def get_auth_service(session: SessionDep, settings: SettingsDep) -> AuthService:
    return AuthService(session, settings)


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]


async def get_current_user(
    session: SessionDep,
    settings: SettingsDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> User:
    if credentials is None:
        raise UnauthorizedError("Missing bearer token", code="missing_token")
    try:
        claims = decode_access_token(credentials.credentials, settings=settings)
    except ExpiredTokenError as exc:
        raise UnauthorizedError("Access token expired", code="token_expired") from exc
    except InvalidTokenError as exc:
        raise UnauthorizedError("Invalid access token", code="invalid_token") from exc

    # One primary-key lookup per request. Trade-off vs a purely stateless JWT:
    # a disabled/deleted user is locked out immediately instead of when the
    # token expires.
    user = await session.get(User, claims.user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError("Invalid access token", code="invalid_token")
    # Second line of defence: if a query ever forgets its owner check, Postgres still
    # returns nothing of other users.
    await bind_tenant(session, user.id)
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def require_csrf_header(request: Request) -> None:
    """CSRF defence for the cookie-authenticated endpoints (/refresh, /logout).

    The refresh cookie is SameSite=Strict (primary defence). Additionally we
    require a custom header: browsers cannot attach custom headers to a
    cross-site form post, and a cross-origin fetch with one triggers a CORS
    preflight that our origin allow-list rejects.
    """
    if not request.headers.get(CSRF_HEADER):
        raise ForbiddenError("Missing CSRF header", code="csrf_header_missing")
