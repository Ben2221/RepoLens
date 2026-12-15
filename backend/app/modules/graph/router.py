from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query

from app.core.errors import ProblemDetail
from app.modules.auth.dependencies import CurrentUser, SessionDep
from app.modules.graph.schemas import ImpactOut, ModuleGraphOut, NeighborhoodOut
from app.modules.graph.service import GraphService
from app.modules.repositories.router import ServiceDep as RepositoryServiceDep
from app.modules.repositories.router import VersionParam

router = APIRouter(prefix="/repositories/{repository_id}/graph", tags=["graph"])
_problem = {"model": ProblemDetail}

MAX_DEPTH = 5


def get_graph_service(session: SessionDep, repositories: RepositoryServiceDep) -> GraphService:
    return GraphService(session, repositories)


GraphServiceDep = Annotated[GraphService, Depends(get_graph_service)]
# Larger numbers are no bigint, and would fail in the database.
SymbolId = Annotated[int, Path(ge=1, le=2**63 - 1)]


@router.get(
    "/symbols/{symbol_id}",
    response_model=NeighborhoodOut,
    response_model_by_alias=True,
    responses={404: _problem, 409: _problem},
)
async def symbol_neighborhood(
    repository_id: uuid.UUID,
    symbol_id: SymbolId,
    user: CurrentUser,
    service: GraphServiceDep,
    version: VersionParam = None,
) -> NeighborhoodOut:
    """What refers to a symbol, and what it refers to itself."""
    return await service.neighborhood(user, repository_id, symbol_id, version)


@router.get(
    "/impact/{symbol_id}",
    response_model=ImpactOut,
    responses={404: _problem, 409: _problem},
)
async def symbol_impact(
    repository_id: uuid.UUID,
    symbol_id: SymbolId,
    user: CurrentUser,
    service: GraphServiceDep,
    depth: Annotated[int, Query(ge=1, le=MAX_DEPTH)] = 3,
    include_likely: Annotated[bool, Query(description="Also follow uncertain links")] = True,
    version: VersionParam = None,
) -> ImpactOut:
    """Everything that refers to a symbol directly or through other symbols."""
    return await service.impact(
        user,
        repository_id,
        symbol_id,
        depth=depth,
        include_likely=include_likely,
        version_id=version,
    )


@router.get(
    "/modules",
    response_model=ModuleGraphOut,
    responses={404: _problem, 409: _problem},
)
async def module_graph(
    repository_id: uuid.UUID,
    user: CurrentUser,
    service: GraphServiceDep,
    path: Annotated[str, Query(max_length=1024, description="Folder; empty: the root")] = "",
    version: VersionParam = None,
) -> ModuleGraphOut:
    """Files and folders inside a folder, and the imports between them."""
    return await service.modules(user, repository_id, path, version)
