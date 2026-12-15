from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import select

from app.core.errors import NotFoundError, ProblemDetail
from app.modules.auth.dependencies import CurrentUser, SessionDep
from app.modules.chunking.models import CodeChunk
from app.modules.chunking.schemas import ChunkOut, FileChunksOut
from app.modules.repositories.models import File, VersionFile
from app.modules.repositories.router import ServiceDep as RepositoryServiceDep
from app.modules.repositories.router import VersionParam

router = APIRouter(tags=["chunks"])


@router.get(
    "/repositories/{repository_id}/chunks",
    response_model=FileChunksOut,
    response_model_by_alias=True,
    responses={404: {"model": ProblemDetail}, 409: {"model": ProblemDetail}},
)
async def file_chunks(
    repository_id: uuid.UUID,
    user: CurrentUser,
    session: SessionDep,
    repositories: RepositoryServiceDep,
    path: Annotated[str, Query(min_length=1, max_length=1024)],
    version: VersionParam = None,
) -> FileChunksOut:
    """How a file was split for retrieval (debugging, and the explorer's
    "chunks" view). Ownership and version checks via RepositoryService."""
    repo = await repositories.get_owned(user, repository_id)
    ver = await repositories.resolve_version(repo, version)
    file = await session.scalar(
        select(File)
        .join(VersionFile, VersionFile.file_id == File.id)
        .where(VersionFile.version_id == ver.id, File.path == path)
    )
    if file is None:
        raise NotFoundError("File not found in this version", code="file_not_found")
    chunks = await session.scalars(
        select(CodeChunk)
        .where(CodeChunk.file_id == file.id)
        .order_by(CodeChunk.start_line, CodeChunk.id)
    )
    return FileChunksOut(
        path=file.path,
        commit_sha=ver.commit_sha,
        chunker_version=file.chunker_version,
        chunks=[ChunkOut.model_validate(c) for c in chunks],
    )
