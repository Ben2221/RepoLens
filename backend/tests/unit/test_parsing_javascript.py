from __future__ import annotations

from tests.unit.parsing_helpers import kinds, parse, refs, source_of, symbols

JS = """\
import React, { useState as useS } from "react";
import * as path from "node:path";
import "./polyfill";
export { a, b as c } from "./reexport";
export * from "./all";
const fs = require("fs");

/** Renders the widget. */
export default class Widget extends React.Component {
  constructor(props) { super(props); }
  static create() { return new Widget({}); }
  get size() { return this.items.length; }
  handle = (event) => { this.props.onChange(event); };
  render() { return helper(this.state); }
}

export const load = async (id) => { const m = await import("./lazy"); return m.get(id); };
function* ids() { yield 1; }
const notAFunction = 42;
"""


def test_js_symbols() -> None:
    result = parse("javascript", JS, "widget.jsx")
    assert result.status == "parsed"
    assert kinds(result) == {
        "Widget": "class",
        "Widget.constructor": "constructor",
        "Widget.create": "method",
        "Widget.size": "method",
        "Widget.handle": "method",  # class field holding an arrow function
        "Widget.render": "method",
        "load": "function",  # const load = async () => ...
        "ids": "function",
    }
    syms = symbols(result)
    assert syms["Widget"].docstring == "Renders the widget."
    assert syms["Widget"].metadata == {"exported": True, "default_export": True}
    assert syms["Widget.create"].metadata == {"static": True}
    assert syms["Widget.size"].metadata == {"get": True}
    assert syms["load"].metadata == {"exported": True}
    # Arrow function range covers the whole declaration statement.
    assert syms["load"].signature is not None
    assert syms["load"].signature.startswith("const load = async (id) =>")


def test_js_imports_cover_es_modules_commonjs_and_dynamic() -> None:
    imports = [(r.name, r.target, r.metadata) for r in refs(parse("javascript", JS), "import")]
    assert imports == [
        ("default", "react", {"module": "react", "alias": "React"}),
        ("useState", "react", {"module": "react", "alias": "useS"}),
        ("*", "node:path", {"module": "node:path", "alias": "path", "wildcard": True}),
        ("polyfill", "./polyfill", {"module": "./polyfill", "side_effect": True}),
        ("a", "./reexport", {"module": "./reexport", "reexport": True}),
        ("b", "./reexport", {"module": "./reexport", "reexport": True, "alias": "c"}),
        ("*", "./all", {"module": "./all", "reexport": True, "wildcard": True}),
        ("default", "fs", {"module": "fs", "require": True, "wildcard": True, "alias": "fs"}),
        ("lazy", "./lazy", {"module": "./lazy", "dynamic": True}),
    ]


def test_js_calls_and_inheritance() -> None:
    result = parse("javascript", JS)
    calls = {
        (r.target, source_of(result, r), bool(r.metadata.get("new"))) for r in refs(result, "call")
    }
    assert ("Widget", "Widget.create", True) in calls
    assert ("this.props.onChange", "Widget.handle", False) in calls
    assert ("helper", "Widget.render", False) in calls
    assert ("m.get", "load", False) in calls
    assert [(r.target, source_of(result, r)) for r in refs(result, "inherit")] == [
        ("React.Component", "Widget")
    ]


TS = """\
export interface Repo<T> extends Base, Disposable {
  find(id: string): T;
}
export type Id = string;
enum Color { Red, Green }
export abstract class SqlRepo<T> extends BaseRepo<T> implements Repo<T>, Closeable {
  private cache = new Map<string, T>();
  constructor(private db: Db) { super(); }
  abstract table(): string;
  find(id: string): T { return this.db.query(id); }
}
namespace Utils { export function slug(s: string) { return s.trim(); } }
"""


def test_typescript_symbols_and_heritage() -> None:
    result = parse("typescript", TS, "repo.ts")
    assert result.status == "parsed"
    assert kinds(result) == {
        "Repo": "interface",
        "Repo.find": "method",
        "Id": "type_alias",
        "Color": "enum",
        "SqlRepo": "class",
        "SqlRepo.constructor": "constructor",
        "SqlRepo.table": "method",
        "SqlRepo.find": "method",
        "Utils": "namespace",
        "Utils.slug": "function",
    }
    syms = symbols(result)
    assert syms["Repo.find"].metadata == {"declaration": True}
    assert syms["SqlRepo.table"].metadata == {"declaration": True}
    inherit = [(r.target, source_of(result, r), r.metadata) for r in refs(result, "inherit")]
    assert inherit == [
        ("Base", "Repo", {}),
        ("Disposable", "Repo", {}),
        ("BaseRepo", "SqlRepo", {}),
        ("Repo", "SqlRepo", {"implements": True}),
        ("Closeable", "SqlRepo", {"implements": True}),
    ]


def test_tsx_uses_the_tsx_grammar() -> None:
    source = "export function App() { return <div className='x'>{items.map(render)}</div>; }\n"
    tsx = parse("typescript", source, "App.tsx")
    assert tsx.status == "parsed"
    assert kinds(tsx) == {"App": "function"}
    assert [r.target for r in refs(tsx, "call")] == ["items.map"]
    # The plain TypeScript grammar cannot read JSX: proof the registry matters.
    assert parse("typescript", source, "App.ts").status == "partial"
