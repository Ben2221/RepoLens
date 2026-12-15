import pytest
from pydantic import ValidationError

from app.core.config import Settings

STRONG_SECRET = "x" * 48


def make(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


def test_local_defaults_are_usable() -> None:
    s = make(env="local")
    assert s.api_prefix == "/api/v1"
    assert s.database_url.startswith("postgresql+asyncpg://")


def test_sync_url_swaps_driver_only() -> None:
    s = make(database_url="postgresql+asyncpg://u:p@h:5432/db")
    assert s.sync_database_url == "postgresql+psycopg://u:p@h:5432/db"


def test_production_rejects_default_secret() -> None:
    with pytest.raises(ValidationError, match="REPOLENS_SECRET_KEY"):
        make(env="production")


def test_production_rejects_short_secret() -> None:
    with pytest.raises(ValidationError, match="REPOLENS_SECRET_KEY"):
        make(env="production", secret_key="short-secret")


def test_production_rejects_wildcard_cors() -> None:
    with pytest.raises(ValidationError, match="CORS"):
        make(env="production", secret_key=STRONG_SECRET, cors_origins=["*"])


def test_production_accepts_strong_config() -> None:
    s = make(env="production", secret_key=STRONG_SECRET)
    assert s.secret_key.get_secret_value() == STRONG_SECRET


def test_secret_not_exposed_in_repr() -> None:
    s = make(secret_key=STRONG_SECRET)
    assert STRONG_SECRET not in repr(s)


def test_env_vars_are_read_with_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPOLENS_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("REPOLENS_CORS_ORIGINS", '["https://a.example","https://b.example"]')
    s = make()
    assert s.log_level == "DEBUG"
    assert s.cors_origins == ["https://a.example", "https://b.example"]


def test_only_real_embeddings_vote_by_default() -> None:
    fake = Settings(_env_file=None)  # type: ignore[call-arg]
    assert fake.vector_weight == 0.0
    assert fake.model_copy(update={"embedding_provider": "local"}).vector_weight == 1.0
    assert fake.model_copy(update={"search_vector_weight": 0.5}).vector_weight == 0.5


def test_empty_embedding_key_is_no_key() -> None:
    # What docker compose passes on when the variable is not set.
    with pytest.raises(ValidationError, match="VOYAGE_API_KEY"):
        Settings(_env_file=None, embedding_provider="voyage", voyage_api_key="")  # type: ignore[call-arg, arg-type]
