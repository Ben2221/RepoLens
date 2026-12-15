from __future__ import annotations

import pytest

from app.modules.retrieval.query import MAX_IDENTIFIERS, Identifier, analyze_query


def idents(query: str) -> list[str]:
    return [i.qualified for i in analyze_query(query).identifiers]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("where is solve_dependencies called", ["solve_dependencies"]),
        ("how does OAuth2PasswordBearer read the token", ["OAuth2PasswordBearer"]),
        ("getUserById", ["getUserById"]),
        ("APIRouter.add_api_route", ["APIRouter.add_api_route"]),
        ("what does Depends() do", ["Depends"]),
        ("explain `router` setup", ["router"]),
        ("HTTPException", ["HTTPException"]),
        ("router", ["router"]),  # single word: a go-to-symbol query
        ("router?", ["router"]),
        ("how are routes registered", []),  # plain English: no identifiers
        ("MAX_RETRIES and max_retries", ["MAX_RETRIES"]),  # case-insensitive dedupe
        ("`two words` only", []),  # backticks around non-identifiers are ignored
        ("a", []),  # too short
    ],
)
def test_identifier_extraction(query: str, expected: list[str]) -> None:
    assert idents(query) == expected


def test_name_is_last_segment() -> None:
    (ident,) = analyze_query("fastapi.routing.APIRoute").identifiers
    assert ident == Identifier(qualified="fastapi.routing.APIRoute", name="APIRoute")


def test_whitespace_is_normalised() -> None:
    assert analyze_query("  find \n  the\tthing ").text == "find the thing"


def test_identifier_count_is_capped() -> None:
    query = " ".join(f"name_{i}" for i in range(20))
    assert len(idents(query)) == MAX_IDENTIFIERS
