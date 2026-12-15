# syntax=docker/dockerfile:1.7
# Multi-stage build: dependencies are resolved in a builder stage with uv; the
# runtime stage contains only the virtualenv + source and runs as non-root.

FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.12.0 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Install deps first (cached layer) -- only invalidated when the lockfile changes.
COPY pyproject.toml uv.lock .python-version ./
# UV_EXTRAS="--extra local" adds embeddings and reranking on the CPU (about 250 MB more).
ARG UV_EXTRAS=""
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project ${UV_EXTRAS}
COPY . .

FROM python:3.12-slim AS runtime
RUN groupadd --system app && useradd --system --gid app --home /app app
WORKDIR /app
# Downloaded local models; a volume mounted here inherits the owner.
RUN mkdir /models && chown app:app /models
COPY --from=builder --chown=app:app /app /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    REPOLENS_LOCAL_MODELS_DIR=/models
USER app
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
