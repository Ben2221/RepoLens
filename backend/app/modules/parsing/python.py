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
* uses: any other mention of a name the file defines or imports, such as
  ``Depends(get_db)``, ``except AppError`` or ``user: User``.
"""

from __future__ import annotations

import re

import tree_sitter as ts
import tree_sitter_python as tspython

from app.modules.parsing.base import (
    MAX_TYPE_LEN,
    Collector,
    Scope,
    TreeSitterAdapter,
    VariableType,
    node_text,
)
from app.modules.parsing.types import ReferenceKind, SymbolKind

_CALLEE_TYPES = frozenset({"identifier", "attribute"})


class PythonAdapter(TreeSitterAdapter):
    languages = frozenset({"python"})
    version = 2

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
        elif t == "identifier":
            _mention(node, scope, out)
        elif t == "assignment":
            left = node.child_by_field_name("left")
            if left is not None and left.type == "attribute":
                owner, name = node_text(left).rpartition(".")[::2]
                if owner == "self" and not _is_none(node):
                    out.add_field_type(name, scope, _variable_type(node))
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
                out.bind(alias or module.split(".")[0])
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
            out.bind(alias or imported)
            out.add_reference(
                ReferenceKind.IMPORT, target, child, scope, name=imported, metadata=meta
            )


_PATTERNS = frozenset({"pattern_list", "tuple_pattern", "list_pattern", "list_splat_pattern"})
_PARAMETERS = frozenset({"parameters", "lambda_parameters", "typed_parameter", "as_pattern_target"})
_LEFT_SIDE = frozenset(
    {"assignment", "augmented_assignment", "for_statement", "for_in_clause", "named_expression"}
)
_NOT_A_MENTION = frozenset({"dotted_name", "aliased_import", "global_statement"})


def _mention(node: ts.Node, scope: Scope, out: Collector) -> None:
    """Classify one identifier: binds a local name, is recorded already, or is a use."""
    expr = node
    parent = node.parent
    while parent is not None and parent.type == "attribute":
        if parent.child_by_field_name("object") != expr:
            return  # the "b" of a.b: handled at "a"
        expr, parent = parent, parent.parent
    if parent is None or parent.type in _NOT_A_MENTION:
        return
    name = node_text(node)
    if expr == node:
        target: ts.Node = node
        owner: ts.Node | None = parent
        while owner is not None and (
            owner.type in _PATTERNS or owner.type == "dictionary_splat_pattern"
        ):
            target, owner = owner, owner.parent
        if owner is not None:
            if owner.type in _PARAMETERS or (
                owner.type in ("default_parameter", "typed_default_parameter")
                and owner.child_by_field_name("name") == target
            ):
                out.add_local(name, scope)
                out.add_type(name, scope, _variable_type(owner) if target == node else None)
                return
            if owner.type in _LEFT_SIDE and target in (
                owner.child_by_field_name("left"),
                owner.child_by_field_name("name"),
            ):
                out.add_local(name, scope)
                if owner.type == "assignment" and target == node:
                    if not _is_none(owner):
                        out.add_type(name, scope, _variable_type(owner))
                elif owner.type != "augmented_assignment":
                    out.add_type(name, scope, None)
                return
    if (
        parent.type in ("function_definition", "class_definition", "keyword_argument")
        and parent.child_by_field_name("name") == expr
    ):
        return
    if parent.type == "call" and parent.child_by_field_name("function") == expr:
        return  # recorded as a call
    if (
        parent.type == "argument_list"
        and parent.parent is not None
        and parent.parent.type == "class_definition"
    ):
        return  # recorded as a base class
    out.add_use(node_text(expr), node, scope)


_LITERALS = {
    "list": "list",
    "list_comprehension": "list",
    "dictionary": "dict",
    "dictionary_comprehension": "dict",
    "set": "set",
    "set_comprehension": "set",
    "tuple": "tuple",
    "string": "str",
    "concatenated_string": "str",
}


def _is_none(assignment: ts.Node) -> bool:
    """``x = None`` says nothing: the interesting value comes later."""
    right = assignment.child_by_field_name("right")
    return (
        right is not None
        and right.type == "none"
        and assignment.child_by_field_name("type") is None
    )


def _variable_type(owner: ts.Node) -> VariableType | None:
    """Type of the name bound by an assignment, a parameter or ``with ... as name``."""
    annotation = owner.child_by_field_name("type")
    if annotation is not None:
        name = annotation_name(node_text(annotation))
        # list parameters: *args: Foo is a tuple of Foo
        if name is None or any(c.type.endswith("splat_pattern") for c in owner.children):
            return None
        return VariableType(name, declared=True)
    if owner.type == "assignment":
        return _value_type(owner.child_by_field_name("right"))
    if owner.type == "as_pattern_target" and owner.parent is not None:
        pattern = owner.parent
        value = pattern.named_children[0]
        if pattern.parent is not None and pattern.parent.type == "except_clause":
            return VariableType(node_text(value)) if value.type in _CALLEE_TYPES else None
        # "with Client() as c": __enter__ nearly always returns the object itself.
        return _value_type(value)
    return None


def _value_type(value: ts.Node | None) -> VariableType | None:
    if value is None:
        return None
    if value.type == "call":
        fn = value.child_by_field_name("function")
        return VariableType(node_text(fn)) if fn is not None and fn.type in _CALLEE_TYPES else None
    if value.type == "identifier":
        return VariableType(node_text(value), alias=True)
    literal = _LITERALS.get(value.type)
    return VariableType(literal) if literal else None


_WRAPPER = re.compile(r"^(?:typing\.|t\.)?(?:Optional|Annotated|Final|ClassVar)\[(.*)\]$", re.S)
_TYPE = re.compile(r"^([A-Za-z_][\w.]*)\s*(?:\[.*\])?$", re.S)


def annotation_name(text: str) -> str | None:
    """The class behind an annotation: ``Annotated[Repo | None, ...]`` -> ``Repo``."""
    if len(text) > MAX_TYPE_LEN:
        return None  # also bounds the recursion
    text = text.strip().strip("\"'").strip()
    wrapped = _WRAPPER.match(text)
    if wrapped:
        return annotation_name(_split_top(wrapped[1], ",")[0])
    options = [o for o in _split_top(text, "|") if o.strip() != "None"]
    if len(options) != 1:
        return None
    match = _TYPE.match(options[0].strip())
    return match[1] if match and match[1] not in ("Any", "object", "Union") else None


def _split_top(text: str, separator: str) -> list[str]:
    """Split, ignoring separators inside brackets."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        elif ch == separator and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    return [*parts, text[start:]]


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
