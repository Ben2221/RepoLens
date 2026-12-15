"""Typed application configuration.

All configuration comes from environment variables (prefix ``REPOLENS_``) or a
local ``.env`` file. Nothing secret is hardcoded: the only default for
``secret_key`` is an obviously-insecure placeholder that is *rejected* outside
local/test environments.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_INSECURE_SECRET = "change-me-in-production"  # noqa: S105 - sentinel, rejected in production


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="REPOLENS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: Literal["local", "test", "production"] = "local"
    app_name: str = "RepoLens"
    api_prefix: str = "/api/v1"

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True

    secret_key: SecretStr = SecretStr(_INSECURE_SECRET)

    database_url: str = "postgresql+asyncpg://repolens:repolens@localhost:5432/repolens"
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_statement_timeout_ms: int = Field(default=30_000, ge=100)

    redis_url: str = "redis://localhost:6379/0"

    cors_origins: list[str] = ["http://localhost:5173"]

    readiness_timeout_s: float = Field(default=2.0, gt=0, le=30)

    # --- Auth -----------------------------------------------------------------
    jwt_issuer: str = "repolens"
    jwt_audience: str = "repolens-api"
    access_token_ttl_s: int = Field(default=15 * 60, ge=60, le=24 * 3600)
    refresh_token_ttl_s: int = Field(default=14 * 24 * 3600, ge=3600)

    # --- Rate limits (requests per window) --------------------------------------
    rate_limit_enabled: bool = True
    rl_login_per_ip: int = 20  # per minute
    rl_login_per_email: int = 5  # per 15 minutes
    rl_register_per_ip: int = 5  # per hour
    rl_refresh_per_ip: int = 60  # per minute

    # --- GitHub -------------------------------------------------------------------
    github_api_url: str = "https://api.github.com"
    # Optional: raises GitHub's limit from 60 to 5000 requests/hour. Read-only,
    # no scopes needed for public repositories.
    github_token: SecretStr | None = None
    github_timeout_s: float = Field(default=20.0, gt=0)

    # --- Private repositories (a GitHub App; all four values or none) ------------------
    github_app_slug: str = ""  # the last part of https://github.com/apps/<slug>
    github_app_client_id: str = ""
    github_app_client_secret: SecretStr | None = None
    github_app_private_key: SecretStr | None = None  # PEM; line breaks may be written as \n
    # Address of the web app. GitHub sends users back to <public_url>/github/callback.
    public_url: str = "http://localhost:5173"
    # OpenAI, Voyage and Anthropic would receive code of private repositories.
    allow_private_code_to_ai_providers: bool = False
    rl_connect_per_user: int = 20  # per minute; each attempt costs several GitHub requests

    # --- Ingestion limits (defence against huge or hostile repositories) ---------
    max_repositories_per_user: int = Field(default=25, ge=1)
    max_repo_size_kb: int = Field(default=500_000, ge=1)  # GitHub-reported size
    max_download_bytes: int = Field(default=300 * 1024 * 1024, ge=1)  # compressed
    max_uncompressed_bytes: int = Field(default=1024 * 1024 * 1024, ge=1)
    max_archive_entries: int = Field(default=100_000, ge=1)
    max_indexed_files: int = Field(default=30_000, ge=1)
    max_file_bytes: int = Field(default=1024 * 1024, ge=1)  # larger files: tree only
    max_path_length: int = Field(default=1024, ge=16)

    # --- Parsing (per file; a pathological file is marked failed/partial) -------
    parse_timeout_s: float = Field(default=5.0, gt=0, le=60)
    parse_batch_files: int = Field(default=50, ge=1, le=1000)
    max_symbols_per_file: int = Field(default=5_000, ge=1)
    max_references_per_file: int = Field(default=20_000, ge=1)

    # --- Code graph ----------------------------------------------------------------
    graph_max_edges: int = Field(default=500_000, ge=1)  # per version

    # --- Chunking ------------------------------------------------------------------
    chunk_max_tokens: int = Field(default=512, ge=64, le=4096)  # estimated tokens
    chunk_overlap_lines: int = Field(default=2, ge=0, le=50)
    max_chunks_per_file: int = Field(default=300, ge=1)
    chunk_batch_files: int = Field(default=100, ge=1, le=1000)

    # --- Embeddings ------------------------------------------------------------------
    # "fake" needs no key (deterministic hashing; for development and tests).
    # "local" needs no key either: an ONNX model on the CPU (`uv sync --extra local`).
    embedding_provider: Literal["fake", "local", "openai", "voyage"] = "fake"
    embedding_model: str | None = None  # default per provider (see embeddings/providers.py)
    embedding_dimensions: int | None = Field(default=None, ge=8, le=2000)  # HNSW limit: 2000
    openai_api_key: SecretStr | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    voyage_api_key: SecretStr | None = None
    voyage_base_url: str = "https://api.voyageai.com/v1"
    # Where downloaded models are kept (local embeddings and reranker). None: temp folder.
    local_models_dir: str | None = None
    embedding_timeout_s: float = Field(default=60.0, gt=0)
    embedding_batch_size: int = Field(default=64, ge=1, le=1000)
    embedding_batch_max_tokens: int = Field(default=50_000, ge=1_000)
    # Cost guard: stop embedding (version still published, stats say so).
    max_embedding_tokens_per_job: int = Field(default=5_000_000, ge=1)

    # --- Search (hybrid retrieval) ----------------------------------------------------
    search_candidates: int = Field(default=50, ge=10, le=500)  # per retriever, before fusion
    search_rrf_k: int = Field(default=60, ge=1, le=1000)
    # Vote of vector search in hybrid mode (words and names: 1). None: 1 for a real model, 0
    # for "fake", whose vectors only repeat the words and made results worse (ADR-042).
    search_vector_weight: float | None = Field(default=None, ge=0, le=10)
    search_hnsw_ef_search: int = Field(default=100, ge=10, le=1000)
    search_trgm_threshold: float = Field(default=0.3, gt=0, le=1)
    # Cross-encoder over the best candidates; off by default: slow, and no clear gain (TESTING.md).
    search_reranker: Literal["none", "local"] = "none"
    search_reranker_model: str = "jinaai/jina-reranker-v1-turbo-en"
    search_rerank_depth: int = Field(default=20, ge=2, le=100)
    rl_search_per_user: int = 60  # per minute; each search may call the embedding API

    # --- Question answering ----------------------------------------------------------
    # "fake" needs no key: it lists the retrieved code instead of answering.
    # "ollama": an open model on your own machine (ollama_* below; llm_* are for Claude).
    llm_provider: Literal["fake", "anthropic", "ollama"] = "fake"
    llm_model: str = "claude-opus-5-5"
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    llm_refusal_fallback: bool = True
    # None: the SDK uses its own credentials (`ant auth login`, ANTHROPIC_API_KEY).
    anthropic_api_key: SecretStr | None = None
    llm_max_output_tokens: int = Field(default=16_000, ge=256, le=64_000)  # includes thinking
    llm_timeout_s: float = Field(default=60.0, gt=0)  # network inactivity
    ollama_url: str = Field(default="http://localhost:11434", pattern=r"^https?://")
    ollama_model: str = Field(default="qwen2.5-coder:1.5b", min_length=1)
    # Prompt and answer together; more needs more memory. Must hold answer_context_tokens,
    # answer_history_tokens and the answer, or long questions fail.
    ollama_context_tokens: int = Field(default=16_384, ge=2048, le=1_000_000)
    answer_deadline_s: float = Field(default=300.0, gt=0)  # one whole answer
    answer_heartbeat_s: float = Field(default=15.0, gt=0)
    answer_context_tokens: int = Field(default=8_000, ge=500, le=100_000)  # estimated
    answer_search_limit: int = Field(default=12, ge=1, le=50)
    # Callers and callees of the found code. "spare": only in the space that search
    # results leave free; "early": before the lower-ranked results; "off".
    answer_graph: Literal["off", "spare", "early"] = "spare"
    answer_graph_neighbors: int = Field(default=6, ge=1, le=20)
    answer_history_turns: int = Field(default=4, ge=0, le=20)
    answer_history_tokens: int = Field(default=4_000, ge=100, le=100_000)  # estimated
    rl_ask_per_user: int = 20  # per minute
    # Rolling 24 h. Checked before a question, so one answer can overshoot it.
    llm_daily_tokens_per_user: int = Field(default=500_000, ge=1)

    # --- Background jobs -------------------------------------------------------------
    job_lease_s: int = Field(default=300, ge=30)  # a running job must heartbeat within this
    job_max_attempts: int = Field(default=3, ge=1)
    job_requeue_after_s: int = Field(default=120, ge=10)  # sweeper re-enqueues stuck jobs
    # Old versions (see ingestion/gc.py): always keep the newest N, and any younger than this.
    keep_versions: int = Field(default=2, ge=1)
    version_grace_s: int = Field(default=24 * 3600, ge=0)
    celery_task_time_limit_s: int = Field(default=1800, ge=60)
    celery_always_eager: bool = False  # tests only: run tasks inline

    @property
    def vector_weight(self) -> float:
        if self.search_vector_weight is not None:
            return self.search_vector_weight
        return 0.0 if self.embedding_provider == "fake" else 1.0

    @property
    def github_app_enabled(self) -> bool:
        return bool(self.github_app_client_id)

    @property
    def cookie_secure(self) -> bool:
        """Secure cookies everywhere except plain-http local development/tests."""
        return self.env == "production"

    @property
    def sync_database_url(self) -> str:
        """Same database, synchronous driver (psycopg 3).

        Used by Alembic and (later) Celery workers, which run synchronous code.
        """
        return self.database_url.replace("+asyncpg", "+psycopg", 1)

    @model_validator(mode="after")
    def _require_embedding_key(self) -> Settings:
        if self.embedding_provider == "openai" and not self.openai_api_key:
            raise ValueError("REPOLENS_OPENAI_API_KEY is required for the openai provider")
        if self.embedding_provider == "voyage" and not self.voyage_api_key:
            raise ValueError("REPOLENS_VOYAGE_API_KEY is required for the voyage provider")
        return self

    @model_validator(mode="after")
    def _check_github_app(self) -> Settings:
        values = (
            self.github_app_slug,
            self.github_app_client_id,
            self.github_app_client_secret,
            self.github_app_private_key,
        )
        if not any(values):
            return self
        if not all(values):
            raise ValueError(
                "REPOLENS_GITHUB_APP_SLUG, _CLIENT_ID, _CLIENT_SECRET and _PRIVATE_KEY "
                "must be set together"
            )
        sends_code_out = (
            self.embedding_provider in ("openai", "voyage")
            or self.llm_provider == "anthropic"
            # Ollama's "cloud" models look local but run on ollama.com.
            or (self.llm_provider == "ollama" and self.ollama_model.endswith("cloud"))
        )
        if sends_code_out and not self.allow_private_code_to_ai_providers:
            raise ValueError(
                "With a GitHub App, code of private repositories would be sent to the configured "
                "AI provider. Set REPOLENS_ALLOW_PRIVATE_CODE_TO_AI_PROVIDERS=true to accept that"
            )
        if self.env == "production" and not self.public_url.startswith("https://"):
            raise ValueError("REPOLENS_PUBLIC_URL must be an https address in production")
        return self

    @model_validator(mode="after")
    def _reject_insecure_production_config(self) -> Settings:
        if self.env == "production":
            secret = self.secret_key.get_secret_value()
            if secret == _INSECURE_SECRET or len(secret) < 32:
                raise ValueError(
                    "REPOLENS_SECRET_KEY must be set to a random value of at least "
                    "32 characters in production"
                )
            if "*" in self.cors_origins:
                raise ValueError("Wildcard CORS origin is not allowed in production")
        return self


@lru_cache
def get_settings() -> Settings:
    """Process-wide settings singleton (cached; override in tests via DI)."""
    return Settings()
