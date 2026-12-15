from __future__ import annotations

from tests.unit.parsing_helpers import kinds, parse, refs, source_of, symbols

JAVA = """\
package com.acme.orders;

import java.util.List;
import static java.util.Map.*;

/**
 * An order.
 */
@Entity
public class Order extends BaseEntity<Long> implements Serializable, Comparable<Order> {
    public Order() { super(); }

    @Override
    public int compareTo(Order other) { return Integer.compare(total(), other.total()); }

    private int total() { return items.stream().count(); }

    abstract void audit();

    interface Visitor extends Base {}
    enum Status { OPEN, CLOSED; boolean done() { return this == CLOSED; } }
    record Line(String sku, int qty) {}
    void build() { new LineItem<>(1); }
}
"""


def test_java_symbols_are_package_qualified() -> None:
    result = parse("java", JAVA)
    assert result.status == "parsed"
    p = "com.acme.orders"
    assert kinds(result) == {
        f"{p}.Order": "class",
        f"{p}.Order.Order": "constructor",
        f"{p}.Order.compareTo": "method",
        f"{p}.Order.total": "method",
        f"{p}.Order.audit": "method",
        f"{p}.Order.Visitor": "interface",
        f"{p}.Order.Status": "enum",
        f"{p}.Order.Status.done": "method",
        f"{p}.Order.Line": "class",
        f"{p}.Order.build": "method",
    }
    syms = symbols(result)
    order = syms[f"{p}.Order"]
    assert order.docstring == "An order."
    assert order.metadata == {"modifiers": ["public"], "annotations": ["Entity"]}
    assert syms[f"{p}.Order.compareTo"].metadata == {
        "modifiers": ["public"],
        "annotations": ["Override"],
    }
    assert syms[f"{p}.Order.audit"].metadata["declaration"] is True
    assert syms[f"{p}.Order.Line"].metadata == {"java_kind": "record"}


def test_java_references() -> None:
    result = parse("java", JAVA)
    assert [(r.name, r.target, r.metadata) for r in refs(result, "import")] == [
        ("List", "java.util.List", {"module": "java.util.List"}),
        ("*", "java.util.Map", {"module": "java.util.Map", "static": True, "wildcard": True}),
    ]
    inherit = [(r.target, r.metadata) for r in refs(result, "inherit")]
    assert inherit == [
        ("BaseEntity", {}),
        ("Serializable", {"implements": True}),
        ("Comparable", {"implements": True}),
        ("Base", {"implements": False}),
    ]
    calls = {(r.name, r.target, source_of(result, r)) for r in refs(result, "call")}
    m = "com.acme.orders.Order"
    assert ("compare", "Integer.compare", f"{m}.compareTo") in calls
    assert ("total", "other.total", f"{m}.compareTo") in calls
    assert ("count", "items.stream().count", f"{m}.total") in calls
    assert ("LineItem", "LineItem", f"{m}.build") in calls  # new, generics stripped


CPP = """\
#include <vector>
#include "util/strings.h"
#define MAX(a, b) ((a) > (b) ? (a) : (b))

namespace store {

/// A shelf of items.
template <typename T>
class Shelf : public Container<T>, private NonCopyable {
public:
    Shelf();
    ~Shelf();
    void add(const T& item);
    int size() const { return count(items_); }
    static Shelf* make();
};

template <typename T>
void Shelf<T>::add(const T& item) { items_.push_back(item); std::sort(a, b); log::info("x"); }

struct Point { int x; int y; };
enum class Kind { A, B };
using Id = long;
bool operator<(const Point& a, const Point& b);

}  // namespace store

int main() { auto* s = new store::Shelf<int>(); s->add(1); int local(); return 0; }
"""


def test_cpp_symbols() -> None:
    result = parse("cpp", CPP, "shelf.hpp")
    assert result.status == "parsed"
    assert kinds(result) == {
        "MAX": "macro",
        "store": "namespace",
        "store::Shelf": "class",
        "store::Shelf::Shelf": "constructor",
        "store::Shelf::~Shelf": "method",
        "store::Shelf::add": "method",
        "store::Shelf::size": "method",
        "store::Shelf::make": "method",
        "store::Point": "struct",
        "store::Kind": "enum",
        "store::Id": "type_alias",
        "store::operator<": "function",
        "main": "function",  # `int local();` inside a body is not a symbol
    }
    syms = symbols(result)
    shelf = syms["store::Shelf"]
    assert shelf.docstring == "A shelf of items."
    assert shelf.metadata == {"template": True}
    assert shelf.start_line == 8  # range starts at `template <...>`
    assert syms["store::Shelf::size"].metadata == {}
    assert syms["store::Shelf::make"].metadata == {"declaration": True}
    assert syms["store::Shelf::~Shelf"].metadata == {"declaration": True, "destructor": True}


def test_cpp_out_of_line_definition_is_a_method_of_its_class() -> None:
    result = parse("cpp", CPP)
    defs = [s for s in result.symbols if s.name == "add" and not s.metadata.get("declaration")]
    assert len(defs) == 1
    assert defs[0].kind == "method"
    assert defs[0].qualified_name == "store::Shelf::add"
    assert defs[0].metadata == {"template": True}


def test_cpp_references() -> None:
    result = parse("cpp", CPP)
    assert [(r.name, r.target, r.metadata) for r in refs(result, "import")] == [
        ("vector", "vector", {"module": "vector", "system": True}),
        ("strings.h", "util/strings.h", {"module": "util/strings.h", "system": False}),
    ]
    assert [r.target for r in refs(result, "inherit")] == ["Container", "NonCopyable"]
    calls = {(r.name, r.target, source_of(result, r)) for r in refs(result, "call")}
    assert ("push_back", "items_.push_back", "store::Shelf::add") in calls
    assert ("sort", "std::sort", "store::Shelf::add") in calls
    assert ("info", "log::info", "store::Shelf::add") in calls
    assert ("count", "count", "store::Shelf::size") in calls
    assert ("Shelf", "store::Shelf", "main") in calls  # new, template args stripped
    assert ("add", "s->add", "main") in calls


def test_c_uses_the_c_grammar() -> None:
    source = (
        "#include <stdio.h>\n"
        "typedef struct { int a; } Pair;\n"
        "struct Node { struct Node *next; };\n"
        "static int add(int a, int b) { return a + b; }\n"
        "int *find(struct Node *n);\n"
        'int main(void) { printf("%d", add(1, 2)); return 0; }\n'
    )
    result = parse("c", source, "main.c")
    assert result.status == "parsed"
    assert kinds(result) == {
        "Pair": "type_alias",
        "Node": "struct",
        "add": "function",
        "find": "function",  # prototype behind a pointer declarator
        "main": "function",
    }
    assert symbols(result)["find"].metadata == {"declaration": True}
    assert {r.target for r in refs(result, "call")} == {"printf", "add"}
