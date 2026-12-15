"""Java adapter.

Qualified names include the package (``com.acme.Order.total``) because that
is how Java code refers to types across files, and it is what import
resolution (Phase 9) will match against.

Records and annotation types are stored as ``class`` / ``interface`` with the
precise Java kind in metadata, so the symbol kind set stays small and
language-neutral.
"""

from __future__ import annotations

from typing import Any

import tree_sitter as ts
import tree_sitter_java as tsjava

from app.modules.parsing.base import (
    Collector,
    Scope,
    TreeSitterAdapter,
    leading_comment,
    node_text,
)
from app.modules.parsing.types import ReferenceKind, SymbolKind

_TYPES = {
    "class_declaration": (SymbolKind.CLASS, None),
    "record_declaration": (SymbolKind.CLASS, "record"),
    "interface_declaration": (SymbolKind.INTERFACE, None),
    "annotation_type_declaration": (SymbolKind.INTERFACE, "annotation"),
    "enum_declaration": (SymbolKind.ENUM, None),
}
_MODIFIER_WORDS = frozenset(
    {"public", "protected", "private", "static", "abstract", "final", "default", "synchronized"}
)


class JavaAdapter(TreeSitterAdapter):
    languages = frozenset({"java"})
    version = 1

    def __init__(self) -> None:
        super().__init__(ts.Language(tsjava.language()))

    def visit(self, node: ts.Node, scope: Scope, out: Collector) -> Scope:
        t = node.type
        if t == "package_declaration":
            name = next((node_text(c) for c in node.named_children if "identifier" in c.type), "")
            out.prefix = name
        elif t in _TYPES:
            kind, java_kind = _TYPES[t]
            meta = _modifiers(node)
            if java_kind:
                meta["java_kind"] = java_kind
            idx = self._def(kind, node, scope, out, meta)
            self._supertypes(node, idx, out)
            return idx
        elif t in ("method_declaration", "constructor_declaration"):
            kind = SymbolKind.CONSTRUCTOR if t == "constructor_declaration" else SymbolKind.METHOD
            meta = _modifiers(node)
            if node.child_by_field_name("body") is None:
                meta["declaration"] = True  # abstract or interface method
            return self._def(kind, node, scope, out, meta)
        elif t == "method_invocation":
            name = node_text(node.child_by_field_name("name"))
            obj = node.child_by_field_name("object")
            target = f"{node_text(obj)}.{name}" if obj is not None else name
            out.add_reference(ReferenceKind.CALL, target, node, scope, name=name)
        elif t == "object_creation_expression":
            type_node = node.child_by_field_name("type")
            if type_node is not None:
                out.add_reference(
                    ReferenceKind.CALL,
                    _strip_generics(node_text(type_node)),
                    node,
                    scope,
                    metadata={"new": True},
                )
        elif t == "import_declaration":
            self._import(node, scope, out)
        return scope

    def _def(
        self, kind: SymbolKind, node: ts.Node, scope: Scope, out: Collector, meta: dict[str, Any]
    ) -> int:
        return out.add_symbol(
            kind,
            node_text(node.child_by_field_name("name")),
            node,
            scope,
            body=node.child_by_field_name("body"),
            docstring=leading_comment(node),
            metadata=meta,
        )

    def _supertypes(self, node: ts.Node, idx: int, out: Collector) -> None:
        superclass = node.child_by_field_name("superclass")
        if superclass is not None:
            for base in superclass.named_children:
                out.add_reference(
                    ReferenceKind.INHERIT, _strip_generics(node_text(base)), base, idx
                )
        for child in node.named_children:
            # `implements X, Y` (classes) and `extends X, Y` (interfaces)
            if child.type in ("super_interfaces", "extends_interfaces"):
                for type_list in child.named_children:
                    for base in type_list.named_children:
                        out.add_reference(
                            ReferenceKind.INHERIT,
                            _strip_generics(node_text(base)),
                            base,
                            idx,
                            metadata={"implements": child.type == "super_interfaces"},
                        )

    def _import(self, node: ts.Node, scope: Scope, out: Collector) -> None:
        path_node = next(
            (c for c in node.named_children if c.type in ("scoped_identifier", "identifier")),
            None,
        )
        if path_node is None:
            return
        path = node_text(path_node)
        meta: dict[str, Any] = {"module": path}
        if any(c.type == "static" for c in node.children):
            meta["static"] = True
        if any(c.type == "asterisk" for c in node.children):
            meta["wildcard"] = True
            out.add_reference(ReferenceKind.IMPORT, path, node, scope, name="*", metadata=meta)
        else:
            out.add_reference(ReferenceKind.IMPORT, path, node, scope, metadata=meta)


def _modifiers(node: ts.Node) -> dict[str, Any]:
    mods = next((c for c in node.named_children if c.type == "modifiers"), None)
    if mods is None:
        return {}
    words = [c.type for c in mods.children if c.type in _MODIFIER_WORDS]
    annotations = [
        node_text(c.child_by_field_name("name"))
        for c in mods.named_children
        if c.type in ("marker_annotation", "annotation")
    ]
    meta: dict[str, Any] = {}
    if words:
        meta["modifiers"] = words
    if annotations:
        meta["annotations"] = annotations
    return meta


def _strip_generics(type_text: str) -> str:
    """``List<String>`` -> ``List``: resolution matches the raw type name."""
    cut = type_text.find("<")
    return type_text[:cut].strip() if cut != -1 else type_text
