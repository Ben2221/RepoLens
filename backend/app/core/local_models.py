"""Loads local ONNX models (fastembed). Optional: ``uv sync --extra local``.

The import happens on first use, so an installation without the extra pays nothing and
only fails when a local model is configured. Models are downloaded from Hugging Face
once, into ``REPOLENS_LOCAL_MODELS_DIR``.
"""

from __future__ import annotations

from typing import Any


class LocalModelsNotInstalled(RuntimeError):  # noqa: N818 - reads better without a suffix
    def __init__(self) -> None:
        super().__init__(
            "Local models need the optional dependencies: run `uv sync --extra local` "
            "(Docker: build with REPOLENS_UV_EXTRAS='--extra local')"
        )


def load_text_embedding(model: str, cache_dir: str | None) -> Any:
    try:
        from fastembed import TextEmbedding
    except ImportError as exc:
        raise LocalModelsNotInstalled from exc
    return TextEmbedding(model, cache_dir=cache_dir)


def load_cross_encoder(model: str, cache_dir: str | None) -> Any:
    try:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
    except ImportError as exc:
        raise LocalModelsNotInstalled from exc
    return TextCrossEncoder(model, cache_dir=cache_dir)
