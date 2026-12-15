from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.core.errors import ProblemDetail
from app.modules.auth.dependencies import CurrentUser, SessionDep
from app.modules.parsing.schemas import FileOutlineOut, SymbolSearchOut
from app.modules.parsing.service import SymbolService
from app.modules.parsing.types import SymbolKind
from app.modules.repositories.router import ServiceDep as RepositoryServiceDep
from app.modules.repositories.router import VersionParam
from app.shared.pagination import MAX_LIMIT

router = APIRouter(tags=["symbols"])
_problem = {"model": ProblemDetail}


def get_symbol_service(session: SessionDep, repositories: RepositoryServiceDep) -> SymbolService:
    return SymbolService(session, repositories)


SymbolServiceDep = Annotated[SymbolService, Depends(get_symbol_service)]


@router.get(
    "/repositories/{repository_id}/symbols/outline",
    response_model=FileOutlineOut,
    response_model_by_alias=True,
    responses={404: _problem, 409: _problem},
)
async def file_outline(
    repository_id: uuid.UUID,
    user: CurrentUser,
    service: SymbolServiceDep,
    path: Annotated[str, Query(min_length=1, max_length=1024)],
    version: VersionParam = None,
) -> FileOutlineOut:
    """Classes, functions and methods of one file, in document order."""
    return await service.outline(user, repository_id, path, version)


@router.get(
    "/repositories/{repository_id}/symbols",
    response_model=SymbolSearchOut,
    response_model_by_alias=True,
    responses={404: _problem, 409: _problem},
)
async def search_symbols(
    repository_id: uuid.UUID,
    user: CurrentUser,
    service: SymbolServiceDep,
    q: Annotated[str, Query(min_length=2, max_length=100, description="Name substring")],
    kind: SymbolKind | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 20,
    version: VersionParam = None,
) -> SymbolSearchOut:
    """Find symbols by name: exact matches first, then prefixes, then substrings."""
    return await service.search(
        user, repository_id, q=q, kind=kind, limit=limit, version_id=version
    )
