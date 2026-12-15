from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Cookie, Depends, Request, Response, status

from app.core.config import Settings
from app.core.errors import ProblemDetail, UnauthorizedError
from app.infra.rate_limit import get_rate_limiter, limit_by_ip
from app.modules.auth.dependencies import (
    AuthServiceDep,
    CurrentUser,
    SettingsDep,
    get_settings_from_app,
    require_csrf_header,
)
from app.modules.auth.schemas import LoginRequest, RegisterRequest, TokenResponse, UserOut
from app.modules.auth.service import TokenPair

router = APIRouter(tags=["auth"])

REFRESH_COOKIE = "repolens_refresh"
_problem = {"model": ProblemDetail}
_MINUTE = 60.0


def _cookie_path(settings: Settings) -> str:
    return f"{settings.api_prefix}/auth"  # cookie is only ever sent to auth endpoints


def _set_refresh_cookie(response: Response, settings: Settings, pair: TokenPair) -> None:
    response.set_cookie(
        key=REFRESH_COOKIE,
        value=pair.refresh_token,
        max_age=settings.refresh_token_ttl_s,
        httponly=True,  # not readable by JavaScript -> not stealable via XSS
        secure=settings.cookie_secure,
        samesite="strict",
        path=_cookie_path(settings),
    )


def _clear_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        key=REFRESH_COOKIE,
        path=_cookie_path(settings),
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
    )


def _clear_cookie_header(settings: Settings) -> dict[str, str]:
    """Set-Cookie header that deletes the refresh cookie.

    Needed on error paths: headers set on FastAPI's injected ``Response`` are
    discarded when an exception is raised, so they must travel on the error.
    """
    scratch = Response()
    _clear_refresh_cookie(scratch, settings)
    return {"Set-Cookie": scratch.headers["set-cookie"]}


def _token_response(response: Response, settings: Settings, pair: TokenPair) -> TokenResponse:
    _set_refresh_cookie(response, settings, pair)
    response.headers["Cache-Control"] = "no-store"  # tokens must never be cached
    return TokenResponse(access_token=pair.access_token, expires_in=pair.access_expires_in)


def _limit(attr: str, window_s: float, scope: str) -> Any:
    return Depends(
        limit_by_ip(
            scope,
            limit=lambda r: int(getattr(get_settings_from_app(r), attr)),
            window_s=window_s,
        )
    )


@router.post(
    "/auth/register",
    status_code=status.HTTP_201_CREATED,
    response_model=UserOut,
    responses={409: _problem, 429: _problem},
    dependencies=[_limit("rl_register_per_ip", 60 * _MINUTE, "register")],
)
async def register(body: RegisterRequest, service: AuthServiceDep) -> UserOut:
    user = await service.register(
        email=str(body.email), password=body.password, display_name=body.display_name
    )
    return UserOut.model_validate(user)


@router.post(
    "/auth/login",
    response_model=TokenResponse,
    responses={401: _problem, 429: _problem},
    dependencies=[_limit("rl_login_per_ip", _MINUTE, "login")],
)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    service: AuthServiceDep,
    settings: SettingsDep,
) -> TokenResponse:
    # Second limit keyed by the target account: stops a distributed attack
    # (many IPs) from brute-forcing a single account.
    await get_rate_limiter(request).enforce(
        f"login:email:{str(body.email).lower()}",
        limit=settings.rl_login_per_email,
        window_s=15 * _MINUTE,
    )
    pair = await service.login(email=str(body.email), password=body.password)
    return _token_response(response, settings, pair)


@router.post(
    "/auth/refresh",
    response_model=TokenResponse,
    responses={401: _problem, 403: _problem, 429: _problem},
    dependencies=[
        Depends(require_csrf_header),
        _limit("rl_refresh_per_ip", _MINUTE, "refresh"),
    ],
)
async def refresh(
    response: Response,
    service: AuthServiceDep,
    settings: SettingsDep,
    refresh_cookie: Annotated[str | None, Cookie(alias=REFRESH_COOKIE)] = None,
) -> TokenResponse:
    if not refresh_cookie:
        raise UnauthorizedError("Missing refresh token", code="missing_refresh_token")
    try:
        pair = await service.refresh(refresh_cookie)
    except UnauthorizedError as exc:
        # Make sure a dead token does not linger in the browser.
        raise UnauthorizedError(
            exc.detail, code=exc.code, headers=_clear_cookie_header(settings)
        ) from exc
    return _token_response(response, settings, pair)


@router.post(
    "/auth/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={403: _problem},
    dependencies=[Depends(require_csrf_header)],
)
async def logout(
    service: AuthServiceDep,
    settings: SettingsDep,
    refresh_cookie: Annotated[str | None, Cookie(alias=REFRESH_COOKIE)] = None,
) -> Response:
    if refresh_cookie:
        await service.logout(refresh_cookie)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _clear_refresh_cookie(response, settings)
    return response


@router.get("/me", response_model=UserOut, responses={401: _problem})
async def me(user: CurrentUser) -> UserOut:
    return UserOut.model_validate(user)
