"""References -> definitions, on small multi-file projects and without a database."""

from __future__ import annotations

from app.modules.graph.resolver import FileNode, Reference, Resolver, SymbolNode
from app.modules.ingestion.languages import detect_language
from app.modules.parsing.registry import get_registry

Link = tuple[str, str, str, str]  # kind, source, target, resolution


def resolve(files: dict[str, str], **options: int) -> Resolver:
    nodes: list[FileNode] = []
    symbols: list[SymbolNode] = []
    references: list[Reference] = []
    for file_id, (path, source) in enumerate(files.items(), 1):
        language = detect_language(path, None)
        assert language is not None
        adapter = get_registry().for_file(language, path)
        assert adapter is not None
        result = adapter.parse(source.encode())
        nodes.append(FileNode(file_id, path, language))
        first = len(symbols) + 1
        symbols += [
            SymbolNode(
                first + i,
                file_id,
                None if s.parent is None else first + s.parent,
                s.kind.value,
                s.name,
                s.qualified_name,
                s.metadata,
            )
            for i, s in enumerate(result.symbols)
        ]
        references += [
            Reference(
                file_id,
                None if r.source is None else first + r.source,
                r.kind.value,
                r.name,
                r.target,
                r.line,
                r.metadata,
            )
            for r in result.references
        ]
    resolver = Resolver(nodes, symbols, **options)
    resolver.add_imports(r for r in references if r.kind == "import")
    resolver.add_default_exports(r for r in references if r.extra.get("default_export"))
    resolver.add_bases(r for r in references if r.kind == "inherit")
    for r in references:
        if r.kind in ("call", "use") and not r.extra.get("default_export"):
            resolver.add_reference(r)
    return resolver


def links(files: dict[str, str]) -> set[Link]:
    """Everything except imports, as ``path:qualified_name``."""
    resolver = resolve(files)

    def label(file_id: int, symbol_id: int | None) -> str:
        path = resolver.files[file_id].path
        return path if symbol_id is None else f"{path}:{resolver.symbols[symbol_id].qualified_name}"

    return {
        (
            e.kind.value,
            label(e.source_file_id, e.source_symbol_id),
            label(e.target_file_id, e.target_symbol_id),
            e.resolution.value,
        )
        for e in resolver.edges
        if e.kind != "import"
    }


def imports(files: dict[str, str]) -> set[tuple[str, str]]:
    resolver = resolve(files)
    return {
        (resolver.files[e.source_file_id].path, resolver.files[e.target_file_id].path)
        for e in resolver.edges
        if e.kind == "import"
    }


# --- Python -------------------------------------------------------------------------


def test_python_import_forms() -> None:
    files = {
        "src/pkg/__init__.py": "from .repo import Repo\n",  # re-export
        "src/pkg/repo.py": "class Repo:\n    def find_user(self): ...\ndef make(): ...\n",
        "src/pkg/sub/__init__.py": "",
        "src/pkg/sub/mod.py": "from ..repo import make\ndef a():\n    make()\n",
        "tests/test_it.py": (
            "import pkg.repo\n"
            "import pkg.repo as r\n"
            "from pkg import Repo as R, repo\n"
            "def one():\n    pkg.repo.make()\n"
            "def two():\n    r.make()\n"
            "def three():\n    R()\n"
            "def four():\n    repo.make()\n"
        ),
    }
    make, repo = "src/pkg/repo.py:make", "src/pkg/repo.py:Repo"
    assert links(files) == {
        ("call", "src/pkg/sub/mod.py:a", make, "exact"),
        ("call", "tests/test_it.py:one", make, "exact"),
        ("call", "tests/test_it.py:two", make, "exact"),
        ("call", "tests/test_it.py:three", repo, "exact"),
        ("call", "tests/test_it.py:four", make, "exact"),
    }
    assert ("tests/test_it.py", "src/pkg/repo.py") in imports(files)
    # "from pkg import Repo" is linked to the file that defines it.
    assert ("src/pkg/__init__.py", "src/pkg/repo.py") in imports(files)


def test_python_self_super_and_inheritance() -> None:
    files = {
        "base.py": "class Base:\n    def save(self): ...\n    def check(self): ...\n",
        "child.py": (
            "from base import Base\n"
            "class Child(Base):\n"
            "    def save(self):\n"
            "        self.check()\n"
            "        super().save()\n"
            "        self.missing()\n"
        ),
    }
    assert links(files) == {
        ("inherit", "child.py:Child", "base.py:Base", "exact"),
        ("call", "child.py:Child.save", "base.py:Base.check", "exact"),
        ("call", "child.py:Child.save", "base.py:Base.save", "exact"),
    }


def test_super_of_an_external_class_is_not_the_class_itself() -> None:
    files = {
        "a.py": (
            "from lib import Request\n"
            "class Gzip(Request):\n    def payload(self):\n        super().payload()\n"
        )
    }
    assert links(files) == set()


def test_python_variable_types_make_method_calls_exact() -> None:
    files = {
        "repo.py": "class Repo:\n    def save(self): ...\n",
        "other.py": "class Other:\n    def save(self): ...\n",
        "app.py": (
            "from repo import Repo\n"
            "from other import Other\n"
            "shared = Repo()\n"
            "def constructed():\n    r = Repo()\n    r.save()\n"
            "def annotated(r: Repo | None):\n    r.save()\n"
            "def context():\n    with Repo() as r:\n        r.save()\n"
            "def module_level():\n    shared.save()\n"
            "def ambiguous(flag):\n    r = Repo()\n    r = Other()\n    r.save()\n"
            "def builtin():\n    r = []\n    r.save()\n"
            "class Service:\n"
            "    def __init__(self, repo: Repo):\n        self._repo = repo\n"
            "    def run(self):\n        self._repo.save()\n"
        ),
    }
    save = "repo.py:Repo.save"
    callers = {source for kind, source, target, how in links(files) if target == save}
    assert callers == {
        "app.py:constructed",
        "app.py:annotated",
        "app.py:context",
        "app.py:module_level",
        "app.py:Service.run",
    }
    assert all(how == "exact" for *_, how in links(files))


def test_a_client_of_another_library_is_not_linked() -> None:
    """The error that type tracking was added for: found on FastAPI's own tests."""
    files = {
        "api.py": "class Api:\n    def publish(self): ...\n",
        "test_api.py": (
            "from api import Api\nfrom lib import Client\n"
            "client = Client(Api())\n"
            "def test():\n    client.publish()\n"
        ),
    }
    assert {link for link in links(files) if link[0] == "call" and "publish" in link[2]} == set()


def test_parameters_hide_functions_of_the_same_name() -> None:
    files = {"a.py": "def handler(): ...\ndef run(handler):\n    handler()\n"}
    assert links(files) == set()


def test_unknown_receiver_is_likely_only_when_unambiguous() -> None:
    one = {
        "repo.py": "class Repo:\n    def save_all(self): ...\n    def get(self): ...\n",
        "app.py": "from repo import Repo\ndef f(r):\n    r.save_all()\n    r.get()\n",
    }
    # "get" exists on every dict: never guessed.
    assert links(one) == {("call", "app.py:f", "repo.py:Repo.save_all", "likely")}

    two = {
        "repo.py": one["repo.py"] + "class Other:\n    def save_all(self): ...\n",
        "app.py": one["app.py"],
    }
    assert links(two) == set()


def test_uses_are_linked() -> None:
    files = {
        "deps.py": "def get_db(): ...\nclass AppError(Exception): ...\n",
        "app.py": (
            "from deps import get_db, AppError\n"
            "def route(db=Depends(get_db)):\n"
            "    try: ...\n"
            "    except AppError: ...\n"
        ),
    }
    assert {(kind, target) for kind, _, target, _ in links(files)} == {
        ("use", "deps.py:get_db"),
        ("use", "deps.py:AppError"),
    }


def test_import_cycles_and_unknown_names_end() -> None:
    files = {
        "a.py": "from b import x\ndef f():\n    x()\n",
        "b.py": "from a import x\n",
        "c.py": "class A(B): ...\nclass B(A):\n    def m(self):\n        self.nope()\n",
    }
    assert {link[0] for link in links(files)} == {"inherit"}


# --- JavaScript / TypeScript -----------------------------------------------------------


def test_typescript_modules_jsx_and_default_exports() -> None:
    files = {
        "web/src/ui/button.tsx": "const Button = () => null;\nexport default Button;\n",
        "web/src/ui/index.ts": 'export { default as Button } from "./button";\n'
        'export * from "./format";\n',
        "web/src/ui/format.ts": "export function money(n: number) { return n; }\n",
        "web/src/page.tsx": (
            'import { Button, money } from "@/ui";\n'
            'import * as ui from "./ui/index.js";\n'
            "export function Page() {\n  ui.money(1);\n"
            "  return <Button onClick={money} />;\n}\n"
        ),
    }
    page = "web/src/page.tsx:Page"
    assert links(files) == {
        ("call", page, "web/src/ui/button.tsx:Button", "exact"),
        ("call", page, "web/src/ui/format.ts:money", "exact"),
        ("use", page, "web/src/ui/format.ts:money", "exact"),
    }


def test_typescript_constructor_properties_and_fields() -> None:
    files = {
        "repo.ts": "export class Repo { store() {} }\n",
        "service.ts": (
            'import { Repo } from "./repo";\n'
            "class Service {\n"
            "  backup = new Repo();\n"
            "  constructor(private readonly repo: Repo) {}\n"
            "  run() { this.repo.store(); this.helper(); }\n"
            "  helper() { this.backup.store(); }\n"
            "}\n"
        ),
    }
    calls = {link for link in links(files) if link[0] == "call"}
    assert ("call", "service.ts:Service.run", "repo.ts:Repo.store", "exact") in calls
    assert ("call", "service.ts:Service.helper", "repo.ts:Repo.store", "exact") in calls
    assert ("call", "service.ts:Service.run", "service.ts:Service.helper", "exact") in calls


def test_commonjs() -> None:
    files = {
        "lib/log.js": "function log() {}\nmodule.exports = log;\n",
        "lib/math.js": "function add() {}\nmodule.exports = { add };\n",
        "main.js": (
            'const log = require("./lib/log");\n'
            'const { add: plus } = require("./lib/math");\n'
            "function run() { log(); plus(); }\n"
        ),
    }
    assert {link for link in links(files) if link[1] == "main.js:run"} == {
        ("call", "main.js:run", "lib/log.js:log", "exact"),
        ("call", "main.js:run", "lib/math.js:add", "exact"),
    }


# --- Java, C, C++ ------------------------------------------------------------------------


def test_java_packages_fields_and_inheritance() -> None:
    files = {
        "src/com/acme/db/Repo.java": (
            "package com.acme.db;\npublic class Repo { public void persist() {} }\n"
        ),
        "src/com/acme/Base.java": "package com.acme;\nclass Base { void audit() {} }\n",
        "src/com/acme/Service.java": (
            "package com.acme;\nimport com.acme.db.Repo;\n"
            "class Service extends Base {\n"
            "  private final Repo repo = new Repo();\n"
            "  void run() { repo.persist(); audit(); }\n"
            "}\n"
        ),
    }
    run = "src/com/acme/Service.java:com.acme.Service.run"
    found = links(files)
    assert (
        "call",
        run,
        "src/com/acme/db/Repo.java:com.acme.db.Repo.persist",
        "exact",
    ) in found
    assert ("call", run, "src/com/acme/Base.java:com.acme.Base.audit", "exact") in found
    assert ("src/com/acme/Service.java", "src/com/acme/db/Repo.java") in imports(files)


def test_cpp_prefers_the_definition_over_the_header() -> None:
    files = {
        "include/shape.h": (
            "namespace geo {\nclass Shape { public: double area(); };\ndouble scale(double);\n}\n"
        ),
        "src/shape.cpp": (
            '#include "shape.h"\nnamespace geo {\n'
            "double Shape::area() { return scale(1); }\n"
            "double scale(double x) { return x; }\n}\n"
        ),
        "src/main.cpp": (
            '#include "../include/shape.h"\nint main() { geo::Shape s; s.area(); geo::scale(2); }\n'
        ),
    }
    if detect_language("include/shape.h", None) == "c":  # headers count as C by default
        files["include/shape.hpp"] = files.pop("include/shape.h")
        files = {k: v.replace("shape.h", "shape.hpp") for k, v in files.items()}
    found = {(source, target) for kind, source, target, _ in links(files) if kind == "call"}
    assert ("src/main.cpp:main", "src/shape.cpp:geo::scale") in found
    assert ("src/main.cpp:main", "src/shape.cpp:geo::Shape::area") in found
    assert ("src/shape.cpp:geo::Shape::area", "src/shape.cpp:geo::scale") in found


# --- Bookkeeping ----------------------------------------------------------------------------


def test_repeated_references_are_one_edge_with_a_count() -> None:
    resolver = resolve({"a.py": "def f(): ...\ndef g():\n    f()\n    f()\n    len([])\n"})
    (edge,) = resolver.edges
    assert (edge.line, edge.count) == (3, 2)
    assert resolver.outcomes == {"exact": 2, "unresolved": 1}


def test_edge_limit_marks_the_graph_truncated() -> None:
    files = {"a.py": "def f(): ...\ndef g():\n    f()\n    f()\ndef h():\n    f()\n"}
    resolver = resolve(files, max_edges=1)
    assert (len(resolver.edges), resolver.truncated) == (1, True)
    assert resolver.edges[0].count == 2  # known edges still count
