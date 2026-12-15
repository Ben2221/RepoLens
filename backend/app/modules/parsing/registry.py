"""Maps a file (language + path) to its adapter.

Adapters are built once per process (grammar loading is not free) and are
stateless, so sharing them is safe; each ``parse`` call creates its own
``tree_sitter.Parser``.
"""

from __future__ import annotations

from functools import lru_cache

from app.modules.parsing.base import TreeSitterAdapter
from app.modules.parsing.cpp import CppAdapter
from app.modules.parsing.java import JavaAdapter
from app.modules.parsing.javascript import JavaScriptAdapter
from app.modules.parsing.python import PythonAdapter


class AdapterRegistry:
    def __init__(self) -> None:
        self._python = PythonAdapter()
        self._javascript = JavaScriptAdapter.javascript()
        self._typescript = JavaScriptAdapter.typescript()
        self._tsx = JavaScriptAdapter.tsx()
        self._java = JavaAdapter()
        self._cpp = CppAdapter.cpp()
        self._c = CppAdapter.c()
        self._by_language: dict[str, TreeSitterAdapter] = {
            "python": self._python,
            "javascript": self._javascript,
            "typescript": self._typescript,
            "java": self._java,
            "cpp": self._cpp,
            "c": self._c,
        }

    @property
    def languages(self) -> frozenset[str]:
        return frozenset(self._by_language)

    def versions(self) -> dict[str, int]:
        """Current extractor version per language (files.parser_version)."""
        return {lang: adapter.version for lang, adapter in self._by_language.items()}

    def for_file(self, language: str | None, path: str) -> TreeSitterAdapter | None:
        if language is None:
            return None
        if language == "typescript" and path.lower().endswith(".tsx"):
            # TSX needs its own grammar: `<T>x` is a cast in .ts but JSX in .tsx.
            return self._tsx
        return self._by_language.get(language)


@lru_cache(maxsize=1)
def get_registry() -> AdapterRegistry:
    return AdapterRegistry()
