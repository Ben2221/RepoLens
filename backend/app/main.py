"""Application factory.

``create_app()`` builds a fresh app from a ``Settings`` object. Tests call it
with their own settings; production runs ``app.main:app`` via uvicorn.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import Settings, get_settings
from app.core.errors import ProblemDetail, register_exception_handlers
from app.core.logging import configure_logging, get_logger
from app.core.middleware import RequestContextMiddleware
from app.infra.db import create_api_engine, create_session_factory
from app.infra.rate_limit import RateLimiter
from app.infra.redis import create_redis
from app.modules.auth.router import router as auth_router
from app.modules.chunking.router import router as chunks_router
from app.modules.conversations.router import router as conversations_router
from app.modules.embeddings.providers import create_provider
from app.modules.github.app_client import create_github_app
from app.modules.github.router import router as github_router
from app.modules.graph.router import router as graph_router
from app.modules.health.router import router as health_router
from app.modules.ingestion.github import GitHubClient
from app.modules.jobs.queue import CeleryJobQueue
from app.modules.parsing.router import router as symbols_router
from app.modules.rag.llm import create_llm
from app.modules.repositories.router import router as repositories_router
from app.modules.retrieval.rerank import create_reranker
from app.modules.retrieval.router import router as search_router

log = get_logger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Creating an engine does not open connections; the pool connects lazily.
        engine = create_api_engine(settings)
        redis = create_redis(settings)
        app.state.engine = engine
        app.state.session_factory = create_session_factory(engine)
        app.state.redis = redis
        app.state.rate_limiter = RateLimiter(redis, enabled=settings.rate_limit_enabled)
        token = settings.github_token.get_secret_value() if settings.github_token else None
        github = GitHubClient(
            api_url=settings.github_api_url, token=token, timeout_s=settings.github_timeout_s
        )
        app.state.github = github
        github_app = create_github_app(settings)
        app.state.github_app = github_app
        app.state.job_queue = CeleryJobQueue()
        # Query embeddings use the same model as indexing (vectors must share a space).
        query_embedder = create_provider(settings)
        app.state.query_embedder = query_embedder
        # Loads the model now, if one is configured: not during the first search.
        app.state.reranker = create_reranker(settings)
        llm = create_llm(settings)
        app.state.llm = llm
        log.info(
            "app_startup",
            env=settings.env,
            embedding_model=query_embedder.spec.label,
            llm_model=llm.model,
        )
        try:
            yield
        finally:
            await llm.close()
            query_embedder.close()
            github.close()
            if github_app is not None:
                github_app.close()
            await redis.aclose()
            await engine.dispose()
            log.info("app_shutdown")

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
        # Document the error schema once for every endpoint.
        responses={
            422: {"model": ProblemDetail, "description": "Validation error"},
            500: {"model": ProblemDetail, "description": "Internal error"},
        },
        docs_url="/docs" if settings.env != "production" else None,
        redoc_url=None,
    )
    app.state.settings = settings

    register_exception_handlers(app)

    # Middleware order: the last added runs first (outermost). Request context
    # must be outermost so even CORS rejections get a request id.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Idempotency-Key",
            "X-Request-ID",
            "X-Requested-With",
        ],
        expose_headers=["X-Request-ID"],
    )
    app.add_middleware(RequestContextMiddleware)

    app.include_router(health_router)

    api_v1 = APIRouter(prefix=settings.api_prefix)
    api_v1.include_router(auth_router)
    api_v1.include_router(github_router)
    api_v1.include_router(repositories_router)
    api_v1.include_router(symbols_router)
    api_v1.include_router(graph_router)
    api_v1.include_router(chunks_router)
    api_v1.include_router(search_router)
    api_v1.include_router(conversations_router)
    app.include_router(api_v1)

    return app


app = create_app()
