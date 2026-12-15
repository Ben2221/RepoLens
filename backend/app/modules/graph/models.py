"""Links between symbols of one version: who calls, uses, extends or imports what.

``symbol_references`` belongs to a file and is shared between versions. Edges cannot
be: the same unchanged call can mean another function after a commit that touches
only other files. So edges belong to a version and are rebuilt as a whole for each
one. That takes about a second for a thousand files, because nothing is parsed.

The file and symbol columns deliberately have **no foreign keys**. Every edge would
add four index lookups to each insert and, worse, re-parsing one shared file would
have to delete edges of every version. Instead, ``repository_versions.graph_version``
says whether a version's edges are valid, and re-parsing resets it. Rows leave with
their version (``ON DELETE CASCADE``).
"""

from __future__ import annotations

import uuid

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.graph.resolver import EdgeKind, Resolution


def _in(column: str, values: type[EdgeKind] | type[Resolution]) -> str:
    return f"{column} IN ({', '.join(repr(m.value) for m in values)})"


class ResolvedEdge(Base):
    __tablename__ = "resolved_edges"
    __table_args__ = (
        CheckConstraint(_in("kind", EdgeKind), name="kind_valid"),
        CheckConstraint(_in("resolution", Resolution), name="resolution_valid"),
        # Callees. Not partial: it also serves the cascade from repository_versions.
        Index("ix_resolved_edges_version_id_source_symbol_id", "version_id", "source_symbol_id"),
        # Callers, and every step of the impact query.
        Index("ix_resolved_edges_version_id_target_symbol_id", "version_id", "target_symbol_id"),
        # The folder diagram reads all imports of a version, a small part of the edges.
        Index(
            "ix_resolved_edges_imports",
            "version_id",
            postgresql_where=text("kind = 'import'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repository_versions.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    source_file_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # NULL: code at the top level of the file.
    source_symbol_id: Mapped[int | None] = mapped_column(BigInteger)
    target_file_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # NULL: the file itself (imports).
    target_symbol_id: Mapped[int | None] = mapped_column(BigInteger)
    line: Mapped[int] = mapped_column(Integer, nullable=False)  # first occurrence
    count: Mapped[int] = mapped_column(Integer, nullable=False)  # occurrences
    resolution: Mapped[str] = mapped_column(String(8), nullable=False)
