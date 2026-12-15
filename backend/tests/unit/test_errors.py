import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel

from app.core.errors import PROBLEM_JSON, ConflictError, NotFoundError


class Payload(BaseModel):
    password: str
    count: int


@pytest.fixture
def app_with_routes(app: FastAPI) -> FastAPI:
    @app.get("/_test/not-found")
    async def not_found() -> None:
        raise NotFoundError("repository does not exist")

    @app.get("/_test/conflict")
    async def conflict() -> None:
        raise ConflictError("already indexing", code="job_already_running")

    @app.get("/_test/boom")
    async def boom() -> None:
        raise RuntimeError("db password is hunter2")

    @app.post("/_test/validate")
    async def validate(body: Payload) -> None:
        return None

    return app


async def test_app_error_maps_to_problem_json(
    app_with_routes: FastAPI, client: httpx.AsyncClient
) -> None:
    resp = await client.get("/_test/not-found")
    assert resp.status_code == 404
    assert resp.headers["content-type"] == PROBLEM_JSON
    body = resp.json()
    assert body["code"] == "not_found"
    assert body["detail"] == "repository does not exist"
    assert body["request_id"] == resp.headers["x-request-id"]


async def test_custom_error_code_override(
    app_with_routes: FastAPI, client: httpx.AsyncClient
) -> None:
    resp = await client.get("/_test/conflict")
    assert resp.status_code == 409
    assert resp.json()["code"] == "job_already_running"


async def test_unhandled_error_is_generic_and_leaks_nothing(
    app_with_routes: FastAPI, client: httpx.AsyncClient
) -> None:
    resp = await client.get("/_test/boom")
    assert resp.status_code == 500
    body = resp.json()
    assert body["code"] == "internal_error"
    assert "hunter2" not in resp.text
    assert "RuntimeError" not in resp.text


async def test_validation_error_does_not_echo_input(
    app_with_routes: FastAPI, client: httpx.AsyncClient
) -> None:
    resp = await client.post(
        "/_test/validate", json={"password": "s3cret-value", "count": "not-a-number"}
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == "validation_error"
    assert body["errors"][0]["loc"] == ["body", "count"]
    assert "s3cret-value" not in resp.text


async def test_unknown_route_uses_problem_format(client: httpx.AsyncClient) -> None:
    resp = await client.get("/does-not-exist")
    assert resp.status_code == 404
    assert resp.headers["content-type"] == PROBLEM_JSON
    assert resp.json()["code"] == "http_404"
