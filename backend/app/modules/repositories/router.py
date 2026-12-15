from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.core.errors import ProblemDetail
from app.infra.rate_limit import get_rate_limiter
from app.modules.auth.dependencies import CurrentUser, SessionDep, SettingsDep
from app.modules.github.router import GitHubAppDep
from app.modules.ingestion.github import GitHubClient
from app.modules.jobs.queue import JobQueue, get_job_queue
from app.modules.jobs.schemas import JobOut
from app.modules.repositories.schemas import (
    ConnectRepositoryRequest,
    ConnectRepositoryResponse,
    FileOut,
    LanguagesOut,
    RepositoryOut,
    TreeOut,
)
from app.modules.repositories.service import RepositoryService
from app.shared.pagination import DEFAULT_LIMIT, CursorParam, LimitParam, Page, parse_cursor

router = APIRouter(tags=["repositories"])
_problem = {"model": ProblemDetail}


def get_github_client(request: Request) -> GitHubClient:
    client: GitHubClient = request.app.state.github
    return client


def get_repository_service(
    session: SessionDep,
    settings: SettingsDep,
    github: Annotated[GitHubClient, Depends(get_github_client)],
    queue: Annotated[JobQueue, Depends(get_job_queue)],
    github_app: GitHubAppDep,
) -> RepositoryService:
    return RepositoryService(session, settings, github, queue, github_app)


ServiceDep = Annotated[RepositoryService, Depends(get_repository_service)]
VersionParam = Annotated[uuid.UUID | None, Query(description="Defaults to the active version")]


@router.post(
    "/repositories",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ConnectRepositoryResponse,
    responses={403: _problem, 404: _problem, 409: _problem, 429: _problem, 503: _problem},
)
async def connect_repository(
    body: ConnectRepositoryRequest,
    request: Request,
    user: CurrentUser,
    settings: SettingsDep,
    service: ServiceDep,
) -> ConnectRepositoryResponse:
    """Connect a GitHub repository; a private one needs a linked GitHub account (see
    ``/github/account``). Indexing runs asynchronously: poll ``GET /jobs/{job_id}``."""
    await get_rate_limiter(request).enforce(
        f"connect:user:{user.id}", limit=settings.rl_connect_per_user, window_s=60
    )
    repo, job = await service.connect(user, body.url)
    return ConnectRepositoryResponse(
        repository=await service.to_out(repo), job=JobOut.model_validate(job)
    )


@router.get("/repositories", response_model=Page[RepositoryOut])
async def list_repositories(
    user: CurrentUser,
    service: ServiceDep,
    cursor: CursorParam = None,
    limit: LimitParam = DEFAULT_LIMIT,
) -> Page[RepositoryOut]:
    return await service.list_for_user(user, cursor=parse_cursor(cursor), limit=limit)


@router.get(
    "/repositories/{repository_id}", response_model=RepositoryOut, responses={404: _problem}
)
async def get_repository(
    repository_id: uuid.UUID, user: CurrentUser, service: ServiceDep
) -> RepositoryOut:
    return await service.to_out(await service.get_owned(user, repository_id))


@router.delete(
    "/repositories/{repository_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: _problem},
)
async def delete_repository(
    repository_id: uuid.UUID, user: CurrentUser, service: ServiceDep
) -> Response:
    await service.delete(user, repository_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/repositories/{repository_id}/sync",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobOut,
    responses={404: _problem, 409: _problem},
)
async def sync_repository(
    repository_id: uuid.UUID, user: CurrentUser, service: ServiceDep
) -> JobOut:
    """Re-index the latest commit of the default branch. Unchanged files are reused."""
    return JobOut.model_validate(await service.request_sync(user, repository_id))


@router.get(
    "/repositories/{repository_id}/jobs", response_model=Page[JobOut], responses={404: _problem}
)
async def list_repository_jobs(
    repository_id: uuid.UUID,
    user: CurrentUser,
    service: ServiceDep,
    cursor: CursorParam = None,
    limit: LimitParam = DEFAULT_LIMIT,
) -> Page[JobOut]:
    return await service.list_jobs(user, repository_id, cursor=parse_cursor(cursor), limit=limit)


@router.get("/jobs/{job_id}", response_model=JobOut, responses={404: _problem})
async def get_job(job_id: uuid.UUID, user: CurrentUser, service: ServiceDep) -> JobOut:
    return JobOut.model_validate(await service.get_job(user, job_id))


@router.get(
    "/repositories/{repository_id}/tree",
    response_model=TreeOut,
    responses={404: _problem, 409: _problem},
)
async def get_tree(
    repository_id: uuid.UUID, user: CurrentUser, service: ServiceDep, version: VersionParam = None
) -> TreeOut:
    return await service.tree(user, repository_id, version)


@router.get(
    "/repositories/{repository_id}/files",
    response_model=FileOut,
    responses={404: _problem, 409: _problem},
)
async def get_file(
    repository_id: uuid.UUID,
    user: CurrentUser,
    service: ServiceDep,
    path: Annotated[str, Query(min_length=1, max_length=1024)],
    version: VersionParam = None,
) -> FileOut:
    return await service.file(user, repository_id, path, version)


@router.get(
    "/repositories/{repository_id}/languages",
    response_model=LanguagesOut,
    responses={404: _problem, 409: _problem},
)
async def get_languages(
    repository_id: uuid.UUID, user: CurrentUser, service: ServiceDep, version: VersionParam = None
) -> LanguagesOut:
    return await service.languages(user, repository_id, version)
