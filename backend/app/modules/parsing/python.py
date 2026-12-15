"""Python adapter.

Symbols: classes, functions, methods (a function whose enclosing symbol is a
class). Decorators are included in the symbol's line range, so a chunk for
``@app.get("/") def handler()`` keeps the route next to the code.

References:
* ``import a.b as c`` / ``from .x import y`` -> one import per imported name,
  with the relative level kept in metadata (resolution needs it).
* calls: the callee as written (``foo``, ``self.repo.save``); calls whose
  callee is itself an expression (``f()()``, ``x[0]()``) are skipped because
  there is no name to resolve.
* inheritance: base classes, excluding keyword arguments (``metaclass=``).
"""

from __future__ import annotations

import tree_sitter as ts
import tree_sitter_python as tspython

from app.modules.parsing.base import Collector, Scope, TreeSitterAdapter, node_text
from app.modules.parsing.types import ReferenceKind, SymbolKind

_CALLEE_TYPES = frozenset({"identifier", "attribute"})


class PythonAdapter(TreeSitterAdapter):
    languages = frozenset({"python"})
    version = 1

    def __init__(self) -> None:
        super().__init__(ts.Language(tspython.language()))

    def visit(self, node: ts.Node, scope: Scope, out: Collector) -> Scope:
        t = node.type
        if t == "class_definition":
            return self._class(node, scope, out)
        if t == "function_definition":
            return self._function(node, scope, out)
        if t == "call":
            fn = node.child_by_field_name("function")
            if fn is not None and fn.type in _CALLEE_TYPES:
                out.add_reference(ReferenceKind.CALL, node_text(fn), node, scope)
        elif t == "import_statement":
            self._import(node, scope, out)
        elif t == "import_from_statement":
            self._import_from(node, scope, out)
        return scope

    # --- definitions ---------------------------------------------------------------

    def _class(self, node: ts.Node, scope: Scope, out: Collector) -> Scope:
        name = node_text(node.child_by_field_name("name"))
        body = node.child_by_field_name("body")
        decorated = _decorated(node)
        idx = out.add_symbol(
            SymbolKind.CLASS,
            name,
            node,
            scope,
            range_node=decorated,
            body=body,
            docstring=_docstring(body),
            metadata=_decorators(decorated),
        )
        bases = node.child_by_field_name("superclasses")
        for base in bases.named_children if bases is not None else []:
            if base.type in _CALLEE_TYPES:
                out.add_reference(ReferenceKind.INHERIT, node_text(base), base, idx)
        return idx

    def _function(self, node: ts.Node, scope: Scope, out: Collector) -> Scope:
        name = node_text(node.child_by_field_name("name"))
        body = node.child_by_field_name("body")
        decorated = _decorated(node)
        meta = _decorators(decorated)
        if node.children and node.children[0].type == "async":
            meta["async"] = True
        kind = SymbolKind.FUNCTION
        if out.in_type(scope):
            kind = SymbolKind.CONSTRUCTOR if name == "__init__" else SymbolKind.METHOD
        return out.add_symbol(
            kind,
            name,
            node,
            scope,
            range_node=decorated,
            body=body,
            docstring=_docstring(body),
            metadata=meta,
        )

    # --- imports -------------------------------------------------------------------

    def _import(self, node: ts.Node, scope: Scope, out: Collector) -> None:
        # import a.b, c as d
        for child in node.named_children:
            module, alias = _name_and_alias(child)
            if module:
                meta = {"module": module, **({"alias": alias} if alias else {})}
                out.add_reference(ReferenceKind.IMPORT, module, child, scope, metadata=meta)

    def _import_from(self, node: ts.Node, scope: Scope, out: Collector) -> None:
        # from ..pkg import a, b as c  /  from x import *
        module_node = node.child_by_field_name("module_name")
        raw_module = node_text(module_node)
        level = len(raw_module) - len(raw_module.lstrip("."))
        module = raw_module.lstrip(".")
        base_meta: dict[str, object] = {"module": module, "level": level}

        names = node.children_by_field_name("name")
        if not names and any(c.type == "wildcard_import" for c in node.named_children):
            out.add_reference(
                ReferenceKind.IMPORT,
                raw_module,
                node,
                scope,
                name="*",
                metadata={**base_meta, "wildcard": True},
            )
            return
        for child in names:
            imported, alias = _name_and_alias(child)
            if not imported:
                continue
            target = f"{raw_module}.{imported}" if module else f"{raw_module}{imported}"
            meta = {**base_meta, **({"alias": alias} if alias else {})}
            out.add_reference(
                ReferenceKind.IMPORT, target, child, scope, name=imported, metadata=meta
            )


def _decorated(node: ts.Node) -> ts.Node:
    parent = node.parent
    return parent if parent is not None and parent.type == "decorated_definition" else node


def _decorators(decorated: ts.Node) -> dict[str, object]:
    if decorated.type != "decorated_definition":
        return {}
    names = [
        node_text(c).lstrip("@").strip() for c in decorated.named_children if c.type == "decorator"
    ]
    return {"decorators": names} if names else {}


def _docstring(body: ts.Node | None) -> str | None:
    if body is None or not body.named_children:
        return None
    first = body.named_children[0]
    if first.type != "expression_statement" or not first.named_children:
        return None
    string = first.named_children[0]
    if string.type != "string":
        return None
    content = [c for c in string.named_children if c.type == "string_content"]
    return node_text(content[0]).strip() if content else None


def _name_and_alias(node: ts.Node) -> tuple[str, str | None]:
    if node.type == "aliased_import":
        return node_text(node.child_by_field_name("name")), node_text(
            node.child_by_field_name("alias")
        )
    if node.type == "dotted_name":
        return node_text(node), None
    return "", None
