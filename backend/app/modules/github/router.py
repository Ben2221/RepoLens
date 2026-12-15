from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status

from app.core.errors import ProblemDetail
from app.modules.auth.dependencies import CurrentUser, SessionDep, SettingsDep
from app.modules.github.app_client import GitHubApp
from app.modules.github.schemas import (
    AuthorizationOut,
    CompleteAuthorizationRequest,
    GitHubAccountOut,
)
from app.modules.github.service import GitHubAccountService

router = APIRouter(tags=["github"])
_problem = {"model": ProblemDetail}


def get_github_app(request: Request) -> GitHubApp | None:
    app: GitHubApp | None = getattr(request.app.state, "github_app", None)
    return app


GitHubAppDep = Annotated[GitHubApp | None, Depends(get_github_app)]


def get_account_service(
    session: SessionDep, settings: SettingsDep, app: GitHubAppDep
) -> GitHubAccountService:
    return GitHubAccountService(session, settings, app)


ServiceDep = Annotated[GitHubAccountService, Depends(get_account_service)]


@router.get("/github/account", response_model=GitHubAccountOut)
async def get_github_account(user: CurrentUser, service: ServiceDep) -> GitHubAccountOut:
    return await service.status(user)


@router.post("/github/authorization", response_model=AuthorizationOut, responses={404: _problem})
async def start_github_authorization(user: CurrentUser, service: ServiceDep) -> AuthorizationOut:
    """The address at GitHub where the user confirms who they are. GitHub then redirects to
    ``/github/callback`` of the web app with a ``code`` and the ``state``."""
    return AuthorizationOut(url=service.authorization_url(user))


@router.post(
    "/github/authorization/complete",
    response_model=GitHubAccountOut,
    responses={400: _problem, 404: _problem, 503: _problem},
)
async def complete_github_authorization(
    body: CompleteAuthorizationRequest, user: CurrentUser, service: ServiceDep
) -> GitHubAccountOut:
    return await service.complete(user, code=body.code, state=body.state)


@router.delete("/github/account", status_code=status.HTTP_204_NO_CONTENT)
async def unlink_github_account(user: CurrentUser, service: ServiceDep) -> Response:
    """Private repositories cannot be read any more until an account with access is linked."""
    await service.unlink(user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
