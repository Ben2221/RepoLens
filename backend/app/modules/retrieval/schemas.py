from __future__ import annotations

import uuid
from typing import Annotated, Any

from pydantic import BaseModel, Field, StringConstraints

from app.modules.retrieval.searcher import SearchMode

Language = Annotated[str, StringConstraints(pattern=r"^[a-z0-9+#-]{1,32}$")]


class SearchFiltersIn(BaseModel):
    languages: list[Language] = Field(default_factory=list, max_length=20)
    path_prefix: str | None = Field(
        default=None, min_length=1, max_length=1024, description="e.g. 'src/api/'"
    )


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    mode: SearchMode = SearchMode.HYBRID
    limit: int = Field(default=10, ge=1, le=50)
    filters: SearchFiltersIn = Field(default_factory=SearchFiltersIn)
    version_id: uuid.UUID | None = Field(default=None, description="Defaults to the active version")


class RetrieverOut(BaseModel):
    status: str = Field(description="ok | skipped | unavailable | error")
    hits: int
    ms: float
    detail: str | None = None


class SearchHit(BaseModel):
    chunk_id: int
    path: str
    language: str | None
    kind: str
    start_line: int
    end_line: int
    symbol_id: int | None
    header: str
    content: str
    metadata: dict[str, Any]
    score: float = Field(description="RRF score (comparable within one response only)")
    ranks: dict[str, int] = Field(description="1-based rank in each retriever that found it")
    scores: dict[str, float] = Field(description="Raw retriever scores, for debugging")
    exact_symbol: bool = Field(
        description="Exact definition of an identifier in the query; such hits are listed first"
    )
    rerank_score: float | None = Field(
        default=None, description="Cross-encoder score, if a reranker is configured"
    )


class SearchResponse(BaseModel):
    version_id: uuid.UUID
    commit_sha: str
    query: str
    mode: SearchMode
    identifiers: list[str]
    embedding_model: str | None
    retrievers: dict[str, RetrieverOut]
    reranker: RetrieverOut | None = Field(
        default=None, description="null: no reranker configured, or mode is not hybrid"
    )
    took_ms: float
    items: list[SearchHit]
