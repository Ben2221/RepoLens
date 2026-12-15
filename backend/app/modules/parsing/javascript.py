"""JavaScript / TypeScript adapter (one class, three grammars).

TypeScript's grammar is a superset of JavaScript's, so the same visitor
serves ``javascript`` (also JSX), ``typescript`` and ``tsx``; TS-only node
types simply never occur in JS trees.

Symbols: function declarations, classes, methods, class fields and variables
initialised with a function (``const f = () => ...`` -- the dominant style in
modern JS), and for TS interfaces, type aliases, enums and namespaces.

References: ES imports, re-exports (``export {x} from "y"``), CommonJS
``require("x")`` and dynamic ``import("x")``; calls, ``new`` and JSX elements
(``<Button/>`` runs ``Button``); ``extends`` and ``implements``; and as *uses*
any other mention of a name the file defines or imports (callbacks, types).
"""

from __future__ import annotations

import re
from typing import Any

import tree_sitter as ts
import tree_sitter_javascript as tsjs
import tree_sitter_typescript as tsts

from app.modules.parsing.base import (
    MAX_TYPE_LEN,
    Collector,
    Scope,
    TreeSitterAdapter,
    VariableType,
    leading_comment,
    node_text,
)
from app.modules.parsing.types import ReferenceKind, SymbolKind

_CALLEE_TYPES = frozenset({"identifier", "member_expression"})
_FUNCTION_VALUES = frozenset(
    {"arrow_function", "function_expression", "function", "generator_function"}
)
_CLASS_TYPES = frozenset({"class_declaration", "abstract_class_declaration"})
_SIMPLE = {
    "interface_declaration": SymbolKind.INTERFACE,
    "type_alias_declaration": SymbolKind.TYPE_ALIAS,
    "enum_declaration": SymbolKind.ENUM,
    "internal_module": SymbolKind.NAMESPACE,
}


class JavaScriptAdapter(TreeSitterAdapter):
    version = 2

    def __init__(self, language: ts.Language, languages: frozenset[str]) -> None:
        super().__init__(language)
        self.languages = languages

    @classmethod
    def javascript(cls) -> JavaScriptAdapter:
        return cls(ts.Language(tsjs.language()), frozenset({"javascript"}))

    @classmethod
    def typescript(cls) -> JavaScriptAdapter:
        return cls(ts.Language(tsts.language_typescript()), frozenset({"typescript"}))

    @classmethod
    def tsx(cls) -> JavaScriptAdapter:
        return cls(ts.Language(tsts.language_tsx()), frozenset({"typescript"}))

    def visit(self, node: ts.Node, scope: Scope, out: Collector) -> Scope:
        t = node.type
        if t in ("function_declaration", "generator_function_declaration"):
            return self._def(SymbolKind.FUNCTION, node, scope, out)
        if t in _CLASS_TYPES:
            idx = self._def(SymbolKind.CLASS, node, scope, out)
            if idx is not None and idx != scope:  # a symbol was created
                self._heritage(node, idx, out)
            return idx
        if t in _SIMPLE:
            idx = self._def(_SIMPLE[t], node, scope, out)
            if t == "interface_declaration":
                for clause in node.named_children:
                    if clause.type == "extends_type_clause":
                        for base in clause.named_children:
                            out.add_reference(ReferenceKind.INHERIT, _type_name(base), base, idx)
            return idx
        if t in ("method_definition", "method_signature", "abstract_method_signature"):
            name = node_text(node.child_by_field_name("name"))
            kind = SymbolKind.CONSTRUCTOR if name == "constructor" else SymbolKind.METHOD
            meta: dict[str, Any] = {}
            if t != "method_definition":
                meta["declaration"] = True
            for child in node.children:
                if child.type in ("get", "set", "static", "async"):
                    meta[child.type] = True
            return self._def(kind, node, scope, out, metadata=meta)
        if t in ("field_definition", "public_field_definition"):
            value = node.child_by_field_name("value")
            if value is not None and value.type in _FUNCTION_VALUES:
                name_node = node.child_by_field_name("name") or node.child_by_field_name("property")
                return self._def(
                    SymbolKind.METHOD, node, scope, out, name_node=name_node, body=value
                )
            field = node.child_by_field_name("name") or node.child_by_field_name("property")
            out.add_field_type(node_text(field), scope, _variable_type(node))
        elif t == "assignment_expression":
            left = node.child_by_field_name("left")
            if left is not None and left.type == "member_expression":
                owner, name = node_text(left).rpartition(".")[::2]
                if owner == "this":
                    out.add_field_type(name, scope, _value_type(node.child_by_field_name("right")))
        elif t == "variable_declarator":
            value = node.child_by_field_name("value")
            name_node = node.child_by_field_name("name")
            if (
                value is not None
                and value.type in _FUNCTION_VALUES
                and name_node is not None
                and name_node.type == "identifier"
            ):
                # Range: the whole `const f = ...;` statement when it declares one thing.
                decl = node.parent if node.parent is not None else node
                span = decl if len(decl.named_children) == 1 else node
                return self._def(
                    SymbolKind.FUNCTION,
                    node,
                    scope,
                    out,
                    name_node=name_node,
                    range_node=span,
                    body=value.child_by_field_name("body"),
                )
        elif t == "call_expression":
            self._call(node, scope, out)
        elif t == "new_expression":
            ctor = node.child_by_field_name("constructor")
            if ctor is not None and ctor.type in _CALLEE_TYPES:
                out.add_reference(
                    ReferenceKind.CALL, node_text(ctor), node, scope, metadata={"new": True}
                )
        elif t == "import_statement":
            self._import(node, scope, out)
        elif t == "export_statement" and node.child_by_field_name("source") is not None:
            self._reexport(node, scope, out)
        elif t in ("jsx_opening_element", "jsx_self_closing_element"):
            element = node.child_by_field_name("name")
            # Lower-case names are HTML elements.
            if element is not None and not node_text(element)[:1].islower():
                out.add_reference(
                    ReferenceKind.CALL, node_text(element), node, scope, metadata={"jsx": True}
                )
        elif t in ("identifier", "type_identifier", "shorthand_property_identifier"):
            _mention(node, scope, out)
        elif t == "shorthand_property_identifier_pattern":  # const { a } = ...
            out.add_local(node_text(node), scope)
        return scope

    # --- definitions -----------------------------------------------------------

    def _def(
        self,
        kind: SymbolKind,
        node: ts.Node,
        scope: Scope,
        out: Collector,
        *,
        name_node: ts.Node | None = None,
        range_node: ts.Node | None = None,
        body: ts.Node | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Scope:
        name_node = name_node or node.child_by_field_name("name")
        name = node_text(name_node)
        if not name:
            return scope
        meta = dict(metadata or {})
        span = range_node or node
        doc_anchor = span
        if span.parent is not None and span.parent.type == "export_statement":
            meta["exported"] = True
            if any(c.type == "default" for c in span.parent.children):
                meta["default_export"] = True
            doc_anchor = span.parent
        return out.add_symbol(
            kind,
            name,
            node,
            scope,
            range_node=span,
            body=body if body is not None else node.child_by_field_name("body"),
            docstring=leading_comment(doc_anchor),
            metadata=meta,
        )

    def _heritage(self, node: ts.Node, idx: int, out: Collector) -> None:
        for heritage in node.named_children:
            if heritage.type != "class_heritage":
                continue
            for clause in heritage.named_children:
                if clause.type == "extends_clause":
                    value = clause.child_by_field_name("value")
                    if value is not None:
                        out.add_reference(ReferenceKind.INHERIT, _type_name(value), value, idx)
                elif clause.type == "implements_clause":
                    for iface in clause.named_children:
                        out.add_reference(
                            ReferenceKind.INHERIT,
                            _type_name(iface),
                            iface,
                            idx,
                            metadata={"implements": True},
                        )
                else:  # JavaScript grammar: `extends <expression>` directly
                    out.add_reference(ReferenceKind.INHERIT, node_text(clause), clause, idx)

    # --- references --------------------------------------------------------------

    def _call(self, node: ts.Node, scope: Scope, out: Collector) -> None:
        fn = node.child_by_field_name("function")
        if fn is None:
            return
        if fn.type == "import" or (fn.type == "identifier" and node_text(fn) == "require"):
            module = _first_string_arg(node)
            if module is not None:
                kind = "dynamic" if fn.type == "import" else "require"
                if kind == "require" and _require_names(node, module, scope, out):
                    return
                out.add_reference(
                    ReferenceKind.IMPORT,
                    module,
                    node,
                    scope,
                    metadata={"module": module, kind: True},
                )
            return
        if fn.type in _CALLEE_TYPES:
            out.add_reference(ReferenceKind.CALL, node_text(fn), node, scope)

    def _import(self, node: ts.Node, scope: Scope, out: Collector) -> None:
        module = _string_value(node.child_by_field_name("source"))
        if module is None:
            return
        base: dict[str, Any] = {"module": module}
        clause = next((c for c in node.named_children if c.type == "import_clause"), None)
        if clause is None:  # import "./polyfill"
            out.add_reference(
                ReferenceKind.IMPORT, module, node, scope, metadata={**base, "side_effect": True}
            )
            return
        for part in clause.named_children:
            if part.type == "identifier":  # default import
                out.bind(node_text(part))
                out.add_reference(
                    ReferenceKind.IMPORT,
                    module,
                    part,
                    scope,
                    name="default",
                    metadata={**base, "alias": node_text(part)},
                )
            elif part.type == "namespace_import":  # * as ns
                alias = next((node_text(c) for c in part.named_children), None)
                out.bind(alias or "")
                out.add_reference(
                    ReferenceKind.IMPORT,
                    module,
                    part,
                    scope,
                    name="*",
                    metadata={**base, "alias": alias, "wildcard": True},
                )
            elif part.type == "named_imports":
                for spec in part.named_children:
                    self._specifier(spec, module, base, scope, out)

    def _reexport(self, node: ts.Node, scope: Scope, out: Collector) -> None:
        module = _string_value(node.child_by_field_name("source"))
        if module is None:
            return
        base: dict[str, Any] = {"module": module, "reexport": True}
        clause = next((c for c in node.named_children if c.type == "export_clause"), None)
        if clause is None:  # export * from "x"
            out.add_reference(
                ReferenceKind.IMPORT,
                module,
                node,
                scope,
                name="*",
                metadata={**base, "wildcard": True},
            )
            return
        for spec in clause.named_children:
            self._specifier(spec, module, base, scope, out)

    def _specifier(
        self, spec: ts.Node, module: str, base: dict[str, Any], scope: Scope, out: Collector
    ) -> None:
        if spec.type not in ("import_specifier", "export_specifier"):
            return
        imported = node_text(spec.child_by_field_name("name"))
        alias = spec.child_by_field_name("alias")
        meta = {**base, **({"alias": node_text(alias)} if alias is not None else {})}
        if "reexport" not in base:
            out.bind(node_text(alias) if alias is not None else imported)
        out.add_reference(ReferenceKind.IMPORT, module, spec, scope, name=imported, metadata=meta)


_BINDING_PARENTS = frozenset(
    {"formal_parameters", "rest_pattern", "array_pattern", "object_pattern", "catch_clause"}
)
_NAME_FIELDS = {
    "variable_declarator": "name",
    "function_declaration": "name",
    "function_expression": "name",
    "generator_function_declaration": "name",
    "class_declaration": "name",
    "abstract_class_declaration": "name",
    "interface_declaration": "name",
    "type_alias_declaration": "name",
    "enum_declaration": "name",
    "internal_module": "name",
    "type_parameter": "name",
    "required_parameter": "pattern",
    "optional_parameter": "pattern",
    "arrow_function": "parameter",
    "pair_pattern": "value",
    "object_assignment_pattern": "left",
    "assignment_pattern": "left",
    "for_in_statement": "left",
}
_DECLARES_LOCAL = frozenset(
    {
        "variable_declarator",
        "type_parameter",
        "required_parameter",
        "optional_parameter",
        "arrow_function",
        "pair_pattern",
        "object_assignment_pattern",
        "assignment_pattern",
        "for_in_statement",
    }
)
# Recorded elsewhere (imports, heritage, JSX), or not a mention at all.
_HANDLED_PARENTS = frozenset(
    {
        "import_specifier",
        "import_clause",
        "namespace_import",
        "export_specifier",
        "class_heritage",
        "extends_clause",
        "implements_clause",
        "extends_type_clause",
        "jsx_opening_element",
        "jsx_closing_element",
        "jsx_self_closing_element",
        "labeled_statement",
        "break_statement",
        "continue_statement",
    }
)


def _mention(node: ts.Node, scope: Scope, out: Collector) -> None:
    """Classify one identifier: binds a local name, is recorded already, or is a use."""
    expr, parent = node, node.parent
    while parent is not None and parent.type in ("member_expression", "nested_type_identifier"):
        expr, parent = parent, parent.parent
    if parent is None or parent.type in _HANDLED_PARENTS:
        return
    name = node_text(node)
    if parent.type in _BINDING_PARENTS:
        out.add_local(name, scope)
        out.add_type(name, scope, None)
        return
    field = _NAME_FIELDS.get(parent.type)
    if field is not None and parent.child_by_field_name(field) == expr:
        value = parent.child_by_field_name("value") if field == "name" else None
        is_symbol = value is not None and value.type in _FUNCTION_VALUES
        if parent.type in _DECLARES_LOCAL and not is_symbol:
            out.add_local(name, scope)
            found = _variable_type(parent)
            out.add_type(name, scope, found)
            if any(c.type in ("accessibility_modifier", "readonly") for c in parent.children):
                out.add_field_type(name, scope, found)  # constructor(private repo: Repo)
        return
    if (
        parent.type == "generic_type"
        and parent.parent is not None
        and parent.parent.type in _HANDLED_PARENTS
        and parent.child_by_field_name("name") == expr
    ):
        return  # implements Repo<T>
    if (parent.type == "call_expression" and parent.child_by_field_name("function") == expr) or (
        parent.type == "new_expression" and parent.child_by_field_name("constructor") == expr
    ):
        return
    is_default = parent.type == "export_statement" or (  # export default name;
        parent.type == "assignment_expression"
        and node_text(parent.child_by_field_name("left")) == "module.exports"
        and parent.child_by_field_name("right") == expr
    )
    if is_default and scope is None:
        out.add_reference(
            ReferenceKind.USE, node_text(expr), node, scope, metadata={"default_export": True}
        )
        return
    out.add_use(node_text(expr), node, scope)


_LITERALS = {"array": "Array", "string": "String", "template_string": "String", "regex": "RegExp"}
_TS_TYPE = re.compile(r"^([A-Za-z_$][\w$.]*)\s*(?:<.*>)?$", re.S)


def _variable_type(owner: ts.Node) -> VariableType | None:
    """Type of the name bound by a declaration, a parameter or a class field."""
    annotation = owner.child_by_field_name("type")
    if annotation is not None:
        text = node_text(annotation).removeprefix(":").strip()
        options = [o.strip() for o in text.split("|") if o.strip() not in ("null", "undefined")]
        if len(text) > MAX_TYPE_LEN or len(options) != 1 or "&" in options[0]:
            return None
        if options[0].endswith("[]"):
            return VariableType("Array", declared=True)
        match = _TS_TYPE.match(options[0])
        if match is None or match[1] in ("any", "unknown", "object"):
            return None
        return VariableType(match[1], declared=True)
    if owner.type in ("variable_declarator", "field_definition", "public_field_definition"):
        return _value_type(owner.child_by_field_name("value"))
    return None


def _value_type(value: ts.Node | None) -> VariableType | None:
    if value is None:
        return None
    if value.type in ("new_expression", "call_expression"):
        field = "constructor" if value.type == "new_expression" else "function"
        callee = value.child_by_field_name(field)
        known = callee is not None and callee.type in _CALLEE_TYPES
        return VariableType(node_text(callee)) if known else None
    if value.type == "identifier":
        return VariableType(node_text(value), alias=True)
    literal = _LITERALS.get(value.type)
    return VariableType(literal) if literal else None


def _require_names(call: ts.Node, module: str, scope: Scope, out: Collector) -> bool:
    """``const x = require(m)`` and ``const { a, b: c } = require(m)`` as named imports."""
    declarator = call.parent
    if declarator is None or declarator.type != "variable_declarator":
        return False
    pattern = declarator.child_by_field_name("name")
    if pattern is None:
        return False
    names: list[tuple[str, str]] = []  # (exported name, local name)
    if pattern.type == "identifier":
        names.append(("default", node_text(pattern)))
    elif pattern.type == "object_pattern":
        for part in pattern.named_children:
            if part.type == "shorthand_property_identifier_pattern":
                names.append((node_text(part), node_text(part)))
            elif part.type == "pair_pattern":
                key, value = part.child_by_field_name("key"), part.child_by_field_name("value")
                if value is not None and value.type == "identifier":
                    names.append((node_text(key), node_text(value)))
    for exported, local in names:
        meta: dict[str, Any] = {"module": module, "require": True}
        if exported == "default":
            meta["wildcard"] = True  # the whole module object, or its single export
        if exported != local:
            meta["alias"] = local
        if scope is None:
            out.bind(local)
        out.add_reference(ReferenceKind.IMPORT, module, call, scope, name=exported, metadata=meta)
    return bool(names)


def _type_name(node: ts.Node) -> str:
    """``Repo<T>`` -> ``Repo``: resolution matches the raw type name."""
    return node_text(node).split("<", 1)[0].strip()


def _string_value(node: ts.Node | None) -> str | None:
    if node is None or node.type != "string":
        return None
    return "".join(node_text(c) for c in node.named_children if c.type == "string_fragment")


def _first_string_arg(call: ts.Node) -> str | None:
    args = call.child_by_field_name("arguments")
    if args is None or not args.named_children:
        return None
    return _string_value(args.named_children[0])
