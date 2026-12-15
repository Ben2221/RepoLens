"""Links references ("save" is called here) to definitions ("this save").

Pure Python, no database: the stage feeds it one version's files, symbols and
references. The parser only knows one file; which ``save`` is meant depends on
the others, so this runs once per version.

How a name is looked up
-----------------------
1. **Lexically:** definitions inside the enclosing functions, members of the
   enclosing class where the language allows bare names (Java, C++), then the
   top level of the file.
2. **Through imports,** following re-exports (``__init__.py``, ``index.ts``) to
   the file that really defines the name.
3. Remaining parts (``mod.Class.method``) walk modules and classes; members are
   searched in base classes too. ``self`` / ``this`` is the enclosing class.
4. ``repo.save()`` on a variable uses the variable's type where the parser found it
   written down (``repo: Repo``, ``repo = Repo()``, ``Repo repo;``).

Everything found this way is ``exact``: it follows the language's own rules,
although it can still be wrong when code rebinds names at run time.

There is no further type inference. For a variable of unknown type, if **exactly
one** class that this file defines or imports has a method ``save``, the edge is
stored as ``likely``. Otherwise it stays unresolved: a missing edge is better than a
wrong one that looks the same as a right one. Names that every collection or client
has (``get``, ``append``) are never guessed.
"""

from __future__ import annotations

import enum
import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from app.modules.parsing.types import FUNCTION_KINDS, TYPE_KINDS

# Stored per version; bump it when results change, and edges are rebuilt.
RESOLVER_VERSION = 1

_MAX_HOPS = 12  # re-export chains; also stops cycles
_MAX_CLASSES = 200  # visited while searching one member
_MAX_INCLUDES = 500


class Resolution(enum.StrEnum):
    EXACT = "exact"
    LIKELY = "likely"


class EdgeKind(enum.StrEnum):
    CALL = "call"
    INHERIT = "inherit"
    USE = "use"
    IMPORT = "import"


@dataclass(frozen=True, slots=True)
class FileNode:
    id: int
    path: str
    language: str


@dataclass(frozen=True, slots=True)
class SymbolNode:
    id: int
    file_id: int
    parent_id: int | None
    kind: str
    name: str
    qualified_name: str
    extra: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Reference:
    file_id: int
    source_symbol_id: int | None
    kind: str
    name: str
    target: str
    line: int
    extra: dict[str, Any]


@dataclass(slots=True)
class Edge:
    kind: EdgeKind
    source_file_id: int
    source_symbol_id: int | None  # None: code at the top level of the file
    target_file_id: int
    target_symbol_id: int | None  # None: the file itself (imports)
    line: int  # of the first occurrence
    count: int
    resolution: Resolution


@dataclass(frozen=True, slots=True)
class _Module:
    """A repository file seen as a module, or (file_id None) a package folder."""

    file_id: int | None
    folder: str | None = None


class _External:
    """Known to be defined outside the repository."""


EXTERNAL = _External()
_Found = SymbolNode | _Module | _External | None

_FAMILY = {
    "python": "python",
    "javascript": "js",
    "typescript": "js",
    "java": "java",
    "c": "c",
    "cpp": "c",
}
_PLAIN = re.compile(r"^[\w$#~]+(?:(?:\.|::|->|\?\.)[\w$#~]+)*$")
_SEPARATOR = re.compile(r"::|->|\?\.|\.")
_OWN_MEMBER = re.compile(r"^(?:self|cls|this|super|super\([^()]*\))(?:\.|->)\w+$")
_PYTHON_SUPER = re.compile(r"^super\([^()]*\)\.(\w+)$")
_SELF = {
    "python": frozenset({"self", "cls"}),
    "js": frozenset({"this"}),
    "java": frozenset({"this"}),
    "c": frozenset({"this"}),
}
_JS_EXTENSIONS = (".ts", ".tsx", ".d.ts", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")

# Methods of built-in collections, strings, files, HTTP clients...: the receiver is
# far more often one of those than the one class here that has such a method.
_COMMON_METHODS = frozenset(
    {
        "add",
        "all",
        "any",
        "append",
        "apply",
        "at",
        "begin",
        "c_str",
        "call",
        "catch",
        "clear",
        "close",
        "commit",
        "concat",
        "connect",
        "contains",
        "copy",
        "count",
        "data",
        "decode",
        "delete",
        "each",
        "emplace_back",
        "empty",
        "encode",
        "end",
        "endswith",
        "entries",
        "equals",
        "erase",
        "execute",
        "exists",
        "extend",
        "fill",
        "filter",
        "finally",
        "find",
        "first",
        "flush",
        "forEach",
        "format",
        "get",
        "has",
        "hashCode",
        "head",
        "index",
        "indexOf",
        "insert",
        "isEmpty",
        "items",
        "iterator",
        "join",
        "json",
        "keys",
        "last",
        "length",
        "list",
        "lower",
        "map",
        "match",
        "max",
        "min",
        "next",
        "open",
        "options",
        "parse",
        "patch",
        "pop",
        "post",
        "print",
        "push",
        "push_back",
        "put",
        "read",
        "reduce",
        "remove",
        "render",
        "replace",
        "request",
        "reset",
        "resolve",
        "reverse",
        "rollback",
        "run",
        "search",
        "seek",
        "send",
        "set",
        "setdefault",
        "size",
        "slice",
        "some",
        "sort",
        "split",
        "start",
        "startswith",
        "stop",
        "str",
        "strip",
        "substring",
        "sum",
        "test",
        "then",
        "toString",
        "trim",
        "update",
        "upper",
        "values",
        "write",
    }
)


class Resolver:
    """Call ``add_imports``, ``add_default_exports``, ``add_bases``, then
    ``add_reference`` for the rest: each step needs the ones before it."""

    def __init__(
        self,
        files: Iterable[FileNode],
        symbols: Iterable[SymbolNode],
        *,
        max_edges: int = 500_000,
    ) -> None:
        self.files = {f.id: f for f in files}
        self.by_path = {f.path: f.id for f in self.files.values()}
        self.symbols: dict[int, SymbolNode] = {}
        #: References by outcome; "external" is code outside the repository.
        self.outcomes: Counter[str] = Counter()
        self.truncated = False
        self._max_edges = max_edges

        self._top: dict[int, dict[str, list[SymbolNode]]] = defaultdict(dict)
        self._members: dict[int, dict[str, list[SymbolNode]]] = defaultdict(dict)
        self._types_in: dict[int, list[SymbolNode]] = defaultdict(list)
        # Java and C/C++ refer to things by qualified name across files.
        self._qualified: dict[tuple[str, str], list[SymbolNode]] = defaultdict(list)
        for s in symbols:
            f = self.files.get(s.file_id)
            if f is None:
                continue
            self.symbols[s.id] = s
            table = self._top[s.file_id] if s.parent_id is None else self._members[s.parent_id]
            table.setdefault(s.name, []).append(s)
            if s.kind in TYPE_KINDS:
                self._types_in[s.file_id].append(s)
            family = _FAMILY.get(f.language, "")
            if family in ("java", "c"):
                self._qualified[family, s.qualified_name].append(s)

        self._imports: dict[int, dict[str, Reference]] = defaultdict(dict)
        self._wildcards: dict[int, list[Reference]] = defaultdict(list)
        self._dotted: dict[int, set[str]] = defaultdict(set)  # Python: import a.b.c
        self._default_export: dict[int, str] = {}
        self._base_refs: dict[int, list[Reference]] = defaultdict(list)

        self._base_cache: dict[int, list[SymbolNode]] = {}
        self._module_cache: dict[tuple[str, str, int, bool], _Module | None] = {}
        self._visible_cache: dict[int, dict[str, SymbolNode | None]] = {}
        self._include_cache: dict[int, dict[int, None]] = {}
        self._edges: dict[tuple[Any, ...], Edge] = {}

        self._by_basename: dict[str, list[int]] = defaultdict(list)
        self._files_in: dict[str, list[int]] = defaultdict(list)
        self._folders: set[str] = set()
        for f in self.files.values():
            folder = posixpath.dirname(f.path)
            self._by_basename[posixpath.basename(f.path)].append(f.id)
            self._files_in[folder].append(f.id)
            while folder and folder not in self._folders:
                self._folders.add(folder)
                folder = posixpath.dirname(folder)
        self._python_modules = self._index_python_modules()

    # --- Input ------------------------------------------------------------------------

    def add_imports(self, references: Iterable[Reference]) -> None:
        pending = []
        for ref in references:
            if ref.file_id not in self.files:
                continue
            pending.append(ref)
            names = self._imports[ref.file_id]
            family = self._family(ref.file_id)
            if ref.extra.get("alias"):
                names.setdefault(ref.extra["alias"], ref)
            elif ref.extra.get("wildcard") and ref.name == "*":
                self._wildcards[ref.file_id].append(ref)
            elif family == "python" and "level" not in ref.extra:
                self._dotted[ref.file_id].add(ref.extra["module"])
            elif family == "c":
                names.setdefault(ref.target, ref)  # two folders may each have a "util.h"
            elif not ref.extra.get("side_effect") and not ref.extra.get("dynamic"):
                names.setdefault(ref.name, ref)
        for ref in pending:
            self._import_edge(ref)

    def add_default_exports(self, references: Iterable[Reference]) -> None:
        """``export default name;`` and ``module.exports = name;``"""
        for ref in references:
            self._default_export.setdefault(ref.file_id, ref.target)

    def add_bases(self, references: Iterable[Reference]) -> None:
        pending = [r for r in references if r.file_id in self.files]
        for ref in pending:
            if ref.source_symbol_id is not None:
                self._base_refs[ref.source_symbol_id].append(ref)
        for ref in pending:
            self._link(ref, EdgeKind.INHERIT)

    def add_reference(self, ref: Reference) -> None:
        """A call or a use."""
        if ref.file_id in self.files:
            self._link(ref, EdgeKind(ref.kind))

    @property
    def edges(self) -> list[Edge]:
        return list(self._edges.values())

    # --- Edges ------------------------------------------------------------------------

    def _link(self, ref: Reference, kind: EdgeKind) -> None:
        found = self._resolve(ref)
        resolution = Resolution.EXACT
        if found is None and kind is EdgeKind.CALL and not self._has_known_type(ref):
            found = self._guess_method(ref)
            resolution = Resolution.LIKELY
        if isinstance(found, SymbolNode):
            self.outcomes[resolution.value] += 1
            self._add(ref, kind, found.file_id, found.id, resolution)
        elif isinstance(found, _Module):
            self.outcomes["exact"] += 1  # a module used as a value: no symbol to link
        elif found is EXTERNAL:
            self.outcomes["external"] += 1
        else:
            self.outcomes["unresolved"] += 1

    def _has_known_type(self, ref: Reference) -> bool:
        """Then the method is inherited from elsewhere or dynamic, not in another class."""
        stated = ref.extra.get("receiver")
        if stated is None:
            return False
        found = self._resolve(replace(ref, name=stated, target=stated, extra={}))
        return isinstance(found, SymbolNode) and found.kind in TYPE_KINDS

    def _import_edge(self, ref: Reference) -> None:
        target = self._import_target(ref)
        if not isinstance(target, SymbolNode | _Module) or target.file_id is None:
            # The name is unknown (a constant, say), but the module may be ours.
            target = self._module_of(ref)
        file_id = target.file_id if target is not None else None
        if file_id is None:
            self.outcomes["external"] += 1
            return
        self.outcomes["exact"] += 1
        if file_id != ref.file_id:
            self._add(ref, EdgeKind.IMPORT, file_id, None, Resolution.EXACT)

    def _add(
        self,
        ref: Reference,
        kind: EdgeKind,
        target_file: int,
        target_symbol: int | None,
        resolution: Resolution,
    ) -> None:
        source = None if kind is EdgeKind.IMPORT else ref.source_symbol_id
        key = (kind, ref.file_id, source, target_file, target_symbol)
        edge = self._edges.get(key)
        if edge is None and len(self._edges) >= self._max_edges:
            self.truncated = True
            return
        if edge is None:
            self._edges[key] = Edge(
                kind, ref.file_id, source, target_file, target_symbol, ref.line, 1, resolution
            )
            return
        edge.count += 1
        edge.line = min(edge.line, ref.line)
        if resolution is Resolution.EXACT:
            edge.resolution = resolution

    # --- Names --------------------------------------------------------------------------

    def _family(self, file_id: int) -> str:
        return _FAMILY.get(self.files[file_id].language, "")

    def _resolve(self, ref: Reference) -> _Found:
        scope = ref.source_symbol_id
        if "receiver" in ref.extra:
            return self._on_receiver(ref)
        if not _PLAIN.match(ref.target):
            match = _PYTHON_SUPER.match(ref.target)
            return self._from_bases(scope, [match.group(1)]) if match else None
        family = self._family(ref.file_id)
        parts = _SEPARATOR.split(ref.target)
        if parts[0] in _SELF.get(family, ()):
            cls = self._enclosing_type(scope)
            # self.a.b(): the type of self.a is unknown
            return self._member(cls, parts[1]) if cls is not None and len(parts) == 2 else None
        if ref.extra.get("local"):
            return None
        if parts[0] == "super" and family in ("js", "java"):
            return self._from_bases(scope, parts[1:])
        if family == "c":
            return self._resolve_c(ref, parts)

        # import a.b.c  ...  a.b.c.func()
        dotted = self._dotted.get(ref.file_id, ())
        for cut in range(len(parts), 0, -1) if dotted else ():
            name = ".".join(parts[:cut])
            if name in dotted:
                return self._walk(
                    self._python_module(name, 0, ref.file_id) or EXTERNAL, parts[cut:]
                )
            if cut == 1 and any(d.startswith(f"{name}.") for d in dotted):
                # import a.b makes "a" visible as well
                return self._walk(self._python_module(name, 0, ref.file_id) or EXTERNAL, parts[1:])

        found = self._lexical(parts[0], ref)
        if found is None and family == "java":
            found, used = self._java_type(parts, ref.file_id)
            return self._walk(found, parts[used:])
        return self._walk(found, parts[1:])

    def _on_receiver(self, ref: Reference) -> _Found:
        """A method call on a variable whose type is known."""
        stated = ref.extra["receiver"]
        found = self._resolve(replace(ref, name=stated, target=stated, extra={}))
        if isinstance(found, SymbolNode):
            # Not a class: the result of one of our functions, or a type alias.
            return self._member(found, ref.name) if found.kind in TYPE_KINDS else None
        if found is None and not re.search(r"\.|->", stated):
            return EXTERNAL  # str, list, std::string: a type, but none of ours
        return found

    def _lexical(self, name: str, ref: Reference) -> _Found:
        bare_members = self._family(ref.file_id) == "java"
        scope = ref.source_symbol_id
        while scope is not None and scope in self.symbols:
            symbol = self.symbols[scope]
            found: SymbolNode | None = None
            if symbol.kind not in TYPE_KINDS:
                found = self._pick(self._members.get(scope, {}).get(name))
            elif bare_members or scope == ref.source_symbol_id:
                # Elsewhere members need self. or this., except directly in the class body.
                found = self._member(symbol, name)
            if found is not None:
                return found
            scope = symbol.parent_id
        return self._exported(ref.file_id, name, private=True)

    def _exported(self, file_id: int, name: str, *, private: bool = False, hops: int = 0) -> _Found:
        """``name`` as seen in a module. ``private``: seen from inside the file itself."""
        if hops > _MAX_HOPS:
            return None
        own = self._pick(self._top.get(file_id, {}).get(name))
        if own is not None:
            return own
        family = self._family(file_id)
        if family == "js" and name == "default" and not private:
            return self._js_default(file_id, hops)
        imported = self._imports.get(file_id, {}).get(name)
        if imported is not None and (
            private or family == "python" or imported.extra.get("reexport")
        ):
            return self._import_target(imported, hops + 1)
        for ref in self._wildcards.get(file_id, ()):
            if family == "js" and not ref.extra.get("reexport"):
                continue
            found: _Found = None
            if family == "java":
                found = self._pick(self._qualified.get(("java", f"{ref.target}.{name}")))
            else:
                module = self._module_of(ref)
                if module is not None and module.file_id is not None:
                    found = self._exported(module.file_id, name, hops=hops + 1)
            if found is not None:
                return found
        return None

    def _walk(self, found: _Found, parts: list[str]) -> _Found:
        for part in parts:
            if isinstance(found, _Module):
                found = self._module_member(found, part)
            elif not isinstance(found, SymbolNode):
                return found  # external stays external, unknown stays unknown
            elif found.kind in TYPE_KINDS:
                found = self._member(found, part)
            elif found.kind == "namespace":
                found = self._pick(self._members.get(found.id, {}).get(part))
            else:
                return None  # an attribute of a function
        return found

    def _module_member(self, module: _Module, name: str, hops: int = 0) -> _Found:
        folder = module.folder
        if module.file_id is not None:
            found = self._exported(module.file_id, name, hops=hops)
            if found is not None:
                return found
            path = self.files[module.file_id].path
            folder = posixpath.dirname(path) if posixpath.basename(path) == "__init__.py" else None
        return self._python_path(posixpath.join(folder, name)) if folder is not None else None

    @staticmethod
    def _pick(candidates: list[SymbolNode] | None) -> SymbolNode | None:
        """One symbol per name; overloads share one. Definitions win over declarations,
        and the last one wins, as at run time in Python."""
        if not candidates:
            return None
        defined = [
            s
            for s in candidates
            if not s.extra.get("declaration")
            and not any("overload" in d for d in s.extra.get("decorators", ()))
        ]
        return (defined or candidates)[-1]

    # --- Classes --------------------------------------------------------------------------

    def _enclosing_type(self, scope: int | None) -> SymbolNode | None:
        while scope is not None and scope in self.symbols:
            symbol = self.symbols[scope]
            if symbol.kind in TYPE_KINDS:
                return symbol
            if self._family(symbol.file_id) == "c":  # void Foo::bar() {} outside the class
                owner = symbol.qualified_name.rpartition("::")[0]
                for s in self._qualified.get(("c", owner), ()):
                    if s.kind in TYPE_KINDS:
                        return s
            scope = symbol.parent_id
        return None

    def _bases(self, cls: SymbolNode) -> list[SymbolNode]:
        if cls.id not in self._base_cache:
            self._base_cache[cls.id] = []  # ends the recursion of a cyclic hierarchy
            found = [self._resolve(ref) for ref in self._base_refs.get(cls.id, ())]
            self._base_cache[cls.id] = [
                b for b in found if isinstance(b, SymbolNode) and b.kind in TYPE_KINDS
            ]
        return self._base_cache[cls.id]

    def _from_bases(self, scope: int | None, parts: list[str]) -> _Found:
        cls = self._enclosing_type(scope)
        if cls is None or len(parts) > 1:
            return None
        for base in self._bases(cls):
            found = self._member(base, parts[0]) if parts else base  # super(): the base itself
            if found is not None:
                return found
        return None

    def _member(self, cls: SymbolNode, name: str) -> SymbolNode | None:
        """Breadth first through the base classes: the nearest definition wins."""
        queue, seen = [cls], {cls.id}
        for current in queue:
            found = self._pick(self._members.get(current.id, {}).get(name))
            if found is None and self._family(current.file_id) == "c":
                found = self._pick(self._qualified.get(("c", f"{current.qualified_name}::{name}")))
            if found is not None:
                return self._c_definition(found)
            for base in self._bases(current):
                if base.id not in seen and len(seen) < _MAX_CLASSES:
                    seen.add(base.id)
                    queue.append(base)
        return None

    # --- Guessing ---------------------------------------------------------------------------

    def _guess_method(self, ref: Reference) -> SymbolNode | None:
        """See the module docstring: one candidate among the visible classes, or nothing."""
        if ref.name in _COMMON_METHODS or not re.search(r"[.>]", ref.target):
            return None
        if _OWN_MEMBER.match(ref.target):
            return None  # looked up already: inherited from a class outside the repository
        return self._visible_methods(ref.file_id).get(ref.name)

    def _visible_methods(self, file_id: int) -> dict[str, SymbolNode | None]:
        """Method name -> the only visible method with that name (None: several)."""
        cached = self._visible_cache.get(file_id)
        if cached is not None:
            return cached
        modules = {file_id}
        for ref in [*self._imports.get(file_id, {}).values(), *self._wildcards.get(file_id, ())]:
            target = self._import_target(ref)
            if isinstance(target, SymbolNode | _Module) and target.file_id is not None:
                # Also for a function: what it returns is probably defined next to it.
                modules.add(target.file_id)
        family = self._family(file_id)
        if family == "java":
            modules.update(self._files_in[posixpath.dirname(self.files[file_id].path)])
        elif family == "c":
            modules.update(self._includes(file_id))
        classes = {s.id: s for m in modules for s in self._types_in.get(m, ())}
        queue = list(classes.values())
        for cls in queue:
            for base in self._bases(cls):
                if base.id not in classes:
                    classes[base.id] = base
                    queue.append(base)

        methods: dict[str, SymbolNode | None] = {}
        for cls in classes.values():
            for name, candidates in self._members.get(cls.id, {}).items():
                method = self._pick(candidates)
                if method is not None and method.kind in FUNCTION_KINDS:
                    methods[name] = None if name in methods else self._c_definition(method)
        self._visible_cache[file_id] = methods
        return methods

    # --- Imports ----------------------------------------------------------------------------

    def _import_target(self, ref: Reference, hops: int = 0) -> _Found:
        """What an import statement binds: a symbol, a module, or something external."""
        if hops > _MAX_HOPS:
            return None
        family = self._family(ref.file_id)
        if family == "java":
            return self._java_import(ref)
        module = self._module_of(ref)
        if module is None:
            return EXTERNAL
        if family == "c" or ref.extra.get("side_effect") or ref.extra.get("dynamic"):
            return module
        if family == "python" and "level" not in ref.extra:
            return module  # import a.b as c
        if ref.name == "default" and module.file_id is not None:
            return self._js_default(module.file_id, hops) or module
        if ref.extra.get("wildcard"):
            return module
        return self._module_member(module, ref.name, hops)

    def _module_of(self, ref: Reference) -> _Module | None:
        module = ref.extra.get("module")
        if module is None:
            return None
        level, system = int(ref.extra.get("level") or 0), bool(ref.extra.get("system"))
        key = (posixpath.dirname(self.files[ref.file_id].path), module, level, system)
        if key not in self._module_cache:
            family = self._family(ref.file_id)
            found: _Module | None = None
            if family == "python":
                found = self._python_module(module, level, ref.file_id)
            elif family == "js":
                found = self._js_module(module, ref.file_id)
            elif family == "c":
                found = self._c_header(module, system, ref.file_id)
            self._module_cache[key] = found
        return self._module_cache[key]

    # --- Python ---

    def _index_python_modules(self) -> dict[str, list[str]]:
        """Module name -> paths without suffix. The import root of a file is the first
        folder above it that is not a package (has no ``__init__.py``)."""
        index: dict[str, list[str]] = defaultdict(list)
        for f in self.files.values():
            if f.language != "python":
                continue
            stem = f.path.rsplit(".", 1)[0]
            if posixpath.basename(stem) == "__init__":
                stem = posixpath.dirname(stem)
            root = posixpath.dirname(stem)
            while root and f"{root}/__init__.py" in self.by_path:
                root = posixpath.dirname(root)
            name = stem[len(root) :].strip("/").replace("/", ".")
            if name:
                index[name].append(stem)
        return index

    def _python_path(self, stem: str) -> _Module | None:
        for path in (f"{stem}/__init__.py", f"{stem}.py", f"{stem}.pyi"):
            if path in self.by_path:
                return _Module(self.by_path[path])
        return _Module(None, stem) if stem in self._folders else None

    def _python_module(self, module: str, level: int, importer: int) -> _Module | None:
        path = self.files[importer].path
        folder = posixpath.dirname(path)
        relative = module.replace(".", "/")
        if level:
            for _ in range(level - 1):
                folder = posixpath.dirname(folder)
            return self._python_path(posixpath.join(folder, relative).rstrip("/"))
        stems = self._python_modules.get(module)
        if stems:
            return self._python_path(max(stems, key=lambda s: _shared_folders(s, path)))
        # Namespace packages: folders without __init__.py, below any folder above us.
        while True:
            found = self._python_path(posixpath.join(folder, relative))
            if found is not None and (found.file_id is not None or "." in module or not folder):
                return found
            if not folder:
                return None
            folder = posixpath.dirname(folder)

    # --- JavaScript / TypeScript ---

    def _js_module(self, module: str, importer: int) -> _Module | None:
        folder = posixpath.dirname(self.files[importer].path)
        if module.startswith("."):
            return self._js_path(posixpath.normpath(posixpath.join(folder, module)))
        if not module.startswith(("@/", "~/")):
            return None
        while True:  # the usual alias for the nearest src/ folder
            for root in (posixpath.join(folder, "src"), folder):
                found = self._js_path(posixpath.join(root, module[2:]))
                if found is not None:
                    return found
            if not folder:
                return None
            folder = posixpath.dirname(folder)

    def _js_path(self, stem: str) -> _Module | None:
        candidates = [stem, *(stem + ext for ext in _JS_EXTENSIONS)]
        base, ext = posixpath.splitext(stem)
        if ext in (".js", ".jsx", ".mjs", ".cjs"):  # TypeScript sources import "./x.js"
            candidates += [base + e for e in _JS_EXTENSIONS]
        index = "index" if stem in (".", "") else f"{stem}/index"
        candidates += [index + e for e in _JS_EXTENSIONS]
        for path in candidates:
            file_id = self.by_path.get(path)
            if file_id is not None and self._family(file_id) == "js":
                return _Module(file_id)
        return None

    def _js_default(self, file_id: int, hops: int) -> _Found:
        for candidates in self._top.get(file_id, {}).values():
            for s in candidates:
                if s.extra.get("default_export"):
                    return s
        target = self._default_export.get(file_id)
        if target is not None:
            root, *rest = target.split(".")
            return self._walk(self._exported(file_id, root, private=True, hops=hops + 1), rest)
        reexport = self._imports.get(file_id, {}).get("default")
        if reexport is not None and reexport.extra.get("reexport"):
            return self._import_target(reexport, hops + 1)
        return None

    # --- Java ---

    def _java_import(self, ref: Reference) -> _Found:
        found: _Found = self._pick(self._qualified.get(("java", ref.target)))
        if found is None and ref.extra.get("static"):
            owner, _, member = ref.target.rpartition(".")
            cls = self._pick(self._qualified.get(("java", owner)))
            found = self._member(cls, member) if cls is not None else None
        return found or EXTERNAL

    def _java_type(self, parts: list[str], file_id: int) -> tuple[_Found, int]:
        """A type of the same package, or one written with its full name."""
        for neighbour in self._files_in[posixpath.dirname(self.files[file_id].path)]:
            found = self._pick(self._top.get(neighbour, {}).get(parts[0]))
            if found is not None:
                return found, 1
        for cut in range(len(parts), 1, -1):
            found = self._pick(self._qualified.get(("java", ".".join(parts[:cut]))))
            if found is not None:
                return found, cut
        return None, 1

    # --- C / C++ ---

    def _c_header(self, include: str, system: bool, importer: int) -> _Module | None:
        path = self.files[importer].path
        if not system:
            local = posixpath.normpath(posixpath.join(posixpath.dirname(path), include))
            if local in self.by_path:
                return _Module(self.by_path[local])
        elif "/" not in include:
            return None  # <vector>
        matches = [
            i
            for i in self._by_basename.get(posixpath.basename(include), ())
            if f"/{self.files[i].path}".endswith(f"/{include}")
        ]
        if not matches:
            return None
        return _Module(max(matches, key=lambda i: _shared_folders(self.files[i].path, path)))

    def _includes(self, file_id: int) -> dict[int, None]:
        """The file and everything it includes, directly or not."""
        if file_id not in self._include_cache:
            queue, seen = [file_id], {file_id}
            for current in queue:
                for ref in self._imports.get(current, {}).values():
                    module = self._module_of(ref)
                    if (
                        module is not None
                        and module.file_id is not None
                        and module.file_id not in seen
                        and len(seen) < _MAX_INCLUDES
                    ):
                        seen.add(module.file_id)
                        queue.append(module.file_id)
            self._include_cache[file_id] = dict.fromkeys(queue)  # an ordered set
        return self._include_cache[file_id]

    def _c_definition(self, symbol: SymbolNode) -> SymbolNode:
        """The body, when the visible symbol is only a prototype in a header."""
        if not symbol.extra.get("declaration") or self._family(symbol.file_id) != "c":
            return symbol
        bodies = [
            s
            for s in self._qualified.get(("c", symbol.qualified_name), ())
            if not s.extra.get("declaration")
        ]
        return bodies[0] if len(bodies) == 1 else symbol

    def _resolve_c(self, ref: Reference, parts: list[str]) -> _Found:
        if "." in ref.target or "->" in ref.target:
            return None  # through a variable
        if len(parts) == 1:
            cls = self._enclosing_type(ref.source_symbol_id)
            member = self._member(cls, parts[0]) if cls is not None else None
            if member is not None:
                return member
        source = self.symbols.get(ref.source_symbol_id) if ref.source_symbol_id else None
        scope = source.qualified_name if source is not None else ""
        visible = self._includes(ref.file_id)
        while True:  # ns::Class::name, then ns::name, then name
            qualified = "::".join([scope, *parts] if scope else parts)
            found = self._pick(
                [s for s in self._qualified.get(("c", qualified), ()) if s.file_id in visible]
            )
            if found is not None:
                return self._c_definition(found)
            if not scope:
                return None
            scope = scope.rpartition("::")[0]


def _shared_folders(a: str, b: str) -> int:
    count = 0
    for x, y in zip(a.split("/")[:-1], b.split("/")[:-1], strict=False):
        if x != y:
            break
        count += 1
    return count
