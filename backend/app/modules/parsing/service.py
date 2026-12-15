"""Symbol read use cases (API side, async).

Authorization and version resolution are delegated to RepositoryService so
the "owner_id scoping" rule stays in one place.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.modules.auth.models import User
from app.modules.parsing.models import CodeSymbol
from app.modules.parsing.schemas import FileOutlineOut, SymbolHit, SymbolOut, SymbolSearchOut
from app.modules.parsing.types import SymbolKind
from app.modules.repositories.models import File, VersionFile
from app.modules.repositories.service import RepositoryService


def escape_like(value: str) -> str:
    """Make user input literal inside LIKE/ILIKE (``%`` and ``_`` are wildcards)."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SymbolService:
    def __init__(self, session: AsyncSession, repositories: RepositoryService) -> None:
        self._session = session
        self._repositories = repositories

    async def outline(
        self, user: User, repository_id: uuid.UUID, path: str, version_id: uuid.UUID | None
    ) -> FileOutlineOut:
        repo = await self._repositories.get_owned(user, repository_id)
        version = await self._repositories.resolve_version(repo, version_id)
        file = await self._session.scalar(
            select(File)
            .join(VersionFile, VersionFile.file_id == File.id)
            .where(VersionFile.version_id == version.id, File.path == path)
        )
        if file is None:
            raise NotFoundError("File not found in this version", code="file_not_found")
        symbols = await self._session.scalars(
            select(CodeSymbol)
            .where(CodeSymbol.file_id == file.id)
            .order_by(CodeSymbol.start_line, CodeSymbol.id)
        )
        return FileOutlineOut(
            path=file.path,
            language=file.language,
            parse_status=file.parse_status,
            commit_sha=version.commit_sha,
            symbols=[SymbolOut.model_validate(s) for s in symbols],
        )

    async def search(
        self,
        user: User,
        repository_id: uuid.UUID,
        *,
        q: str,
        kind: SymbolKind | None,
        limit: int,
        version_id: uuid.UUID | None,
    ) -> SymbolSearchOut:
        repo = await self._repositories.get_owned(user, repository_id)
        version = await self._repositories.resolve_version(repo, version_id)
        pattern = escape_like(q)
        stmt = (
            select(CodeSymbol, File.path, File.language)
            .join(VersionFile, VersionFile.file_id == CodeSymbol.file_id)
            .join(File, File.id == CodeSymbol.file_id)
            .where(
                VersionFile.version_id == version.id,
                # Substring match; served by the trigram GIN index on name.
                CodeSymbol.name.ilike(f"%{pattern}%", escape="\\"),
            )
        )
        if kind is not None:
            stmt = stmt.where(CodeSymbol.kind == kind.value)
        # Ranking: exact name, then prefix, then shorter (closer) names.
        stmt = stmt.order_by(
            (func.lower(CodeSymbol.name) == q.lower()).desc(),
            CodeSymbol.name.ilike(f"{pattern}%", escape="\\").desc(),
            func.length(CodeSymbol.name),
            CodeSymbol.name,
            CodeSymbol.id,
        ).limit(limit)
        rows = await self._session.execute(stmt)
        items = [
            SymbolHit(**SymbolOut.model_validate(sym).model_dump(), path=path, language=language)
            for sym, path, language in rows
        ]
        return SymbolSearchOut(version_id=version.id, items=items)
