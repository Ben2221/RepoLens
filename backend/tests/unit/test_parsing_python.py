from __future__ import annotations

from tests.unit.parsing_helpers import kinds, parse, refs, source_of, symbols

SOURCE = '''\
"""Module docstring."""
import os
import os.path as osp, json
from . import sibling
from ..pkg.mod import Thing, other as alias
from typing import *


class Repo(Base, mixins.Audit, metaclass=Meta):
    """Stores things."""

    def __init__(self, db):
        self.db = db

    @property
    def size(self):
        return len(self.items())

    async def save(self, item):
        await self.db.insert(item)

    class Inner:
        def deep(self):
            pass


@app.get("/")
def handler():
    def local():
        return helper()
    return local()()
'''


def test_symbols_kinds_and_nesting() -> None:
    result = parse("python", SOURCE)
    assert result.status == "parsed"
    assert kinds(result) == {
        "Repo": "class",
        "Repo.__init__": "constructor",
        "Repo.size": "method",
        "Repo.save": "method",
        "Repo.Inner": "class",
        "Repo.Inner.deep": "method",
        "handler": "function",
        "handler.local": "function",  # nested function, not a method
    }
    syms = symbols(result)
    assert result.symbols[syms["Repo.Inner.deep"].parent or 0].qualified_name == "Repo.Inner"
    assert syms["Repo"].parent is None


def test_lines_docstrings_signatures_and_decorators() -> None:
    syms = symbols(parse("python", SOURCE))
    repo = syms["Repo"]
    assert (repo.start_line, repo.end_line) == (9, 24)
    assert repo.docstring == "Stores things."
    assert repo.signature == "class Repo(Base, mixins.Audit, metaclass=Meta)"

    # The decorator is part of the symbol's range (and signature).
    handler = syms["handler"]
    assert (handler.start_line, handler.end_line) == (27, 31)
    assert handler.metadata == {"decorators": ['app.get("/")']}
    assert syms["Repo.size"].metadata == {"decorators": ["property"]}
    assert syms["Repo.save"].metadata == {"async": True}


def test_imports() -> None:
    imports = [(r.name, r.target, r.metadata) for r in refs(parse("python", SOURCE), "import")]
    assert imports == [
        ("os", "os", {"module": "os"}),
        ("path", "os.path", {"module": "os.path", "alias": "osp"}),
        ("json", "json", {"module": "json"}),
        ("sibling", ".sibling", {"module": "", "level": 1}),
        ("Thing", "..pkg.mod.Thing", {"module": "pkg.mod", "level": 2}),
        ("other", "..pkg.mod.other", {"module": "pkg.mod", "level": 2, "alias": "alias"}),
        ("*", "typing", {"module": "typing", "level": 0, "wildcard": True}),
    ]


def test_calls_are_attributed_to_enclosing_symbol() -> None:
    result = parse("python", SOURCE)
    calls = {(r.target, source_of(result, r)) for r in refs(result, "call")}
    assert ("len", "Repo.size") in calls
    assert ("self.items", "Repo.size") in calls
    assert ("self.db.insert", "Repo.save") in calls
    assert ("helper", "handler.local") in calls
    assert ("app.get", None) in calls  # decorator call runs at module level
    # `local()()`: the outer call has no name to resolve, only `local` is kept.
    assert ("local", "handler") in calls
    assert all(r.name == r.target.rsplit(".", 1)[-1] for r in refs(result, "call"))


def test_inheritance_skips_keyword_arguments() -> None:
    result = parse("python", SOURCE)
    bases = [(r.target, source_of(result, r)) for r in refs(result, "inherit")]
    assert bases == [("Base", "Repo"), ("mixins.Audit", "Repo")]


def test_syntax_errors_yield_partial_results() -> None:
    result = parse(
        "python", "def ok():\n    pass\n\ndef broken(:\n    pass\n\nclass After:\n    pass\n"
    )
    assert result.status == "partial"
    assert result.error_nodes >= 1
    assert {"ok", "After"} <= set(kinds(result))
