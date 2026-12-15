from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel

from app.modules.graph.resolver import EdgeKind, Resolution
from app.modules.parsing.schemas import SymbolHit


class GraphNode(BaseModel):
    """A symbol, or the top-level code of a file (``id`` and ``kind`` are null)."""

    id: int | None
    kind: str | None
    name: str
    qualified_name: str
    path: str
    start_line: int


class GraphLink(BaseModel):
    kind: EdgeKind
    resolution: Resolution
    path: str  # where the reference is written
    line: int  # its first occurrence there
    count: int
    node: GraphNode  # the other end


class NeighborhoodOut(BaseModel):
    version_id: uuid.UUID
    commit_sha: str
    symbol: SymbolHit
    incoming: list[GraphLink]  # callers, users, subclasses
    outgoing: list[GraphLink]  # callees, used names, base classes
    incoming_total: int
    outgoing_total: int


class ImpactedNode(GraphNode):
    depth: int  # 1: refers to the symbol directly
    resolution: Resolution  # exact: some path to it uses only exact links


class ImpactOut(BaseModel):
    version_id: uuid.UUID
    symbol_id: int
    max_depth: int
    items: list[ImpactedNode]
    files: int  # distinct files in items
    truncated: bool


class ModuleNode(BaseModel):
    path: str
    kind: Literal["folder", "file"]
    files: int


class ModuleEdge(BaseModel):
    source: str
    target: str
    imports: int  # pairs of files


class ModuleGraphOut(BaseModel):
    version_id: uuid.UUID
    path: str
    nodes: list[ModuleNode]
    edges: list[ModuleEdge]
    truncated: bool
