"""What adapters record about names for the code graph: uses, local names, receiver types."""

from __future__ import annotations

import pytest

from app.modules.parsing.python import annotation_name
from app.modules.parsing.types import ParsedReference
from tests.unit.parsing_helpers import parse


def calls(language: str, source: str) -> dict[str, ParsedReference]:
    return {r.target: r for r in parse(language, source).references if r.kind == "call"}


def uses(language: str, source: str) -> set[str]:
    return {r.target for r in parse(language, source).references if r.kind == "use"}


def test_python_uses_are_names_the_file_defines_or_imports() -> None:
    source = """\
import os
from deps import get_db

def handler(db=Depends(get_db), path: os.PathLike = None):
    local = 1
    other(local, key=handler)
    return unknown
"""
    assert uses("python", source) == {"get_db", "os.PathLike", "handler"}


def test_names_hidden_by_parameters_are_not_uses() -> None:
    source = "from a import x\ndef f(x):\n    g(x)\n    x()\n"
    assert uses("python", source) == set()
    assert calls("python", source)["x"].metadata == {"local": True}


def test_typescript_uses_and_jsx_calls() -> None:
    source = """\
import { Button, save, type User } from "./ui";
export const Page = ({ user }: { user: User }) => <Button onClick={save}>{user.name}</Button>;
"""
    result = parse("typescript", source, "page.tsx")
    assert {r.target for r in result.references if r.kind == "use"} == {"User", "save"}
    (button,) = [r for r in result.references if r.kind == "call"]
    assert (button.target, button.metadata) == ("Button", {"jsx": True})


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        ("Repo", "Repo"),
        ("'Repo'", "Repo"),
        ("models.Repo | None", "models.Repo"),
        ("Optional[Repo]", "Repo"),
        ("Annotated[Repo | None, Depends(get[0], x)]", "Repo"),
        ("list[Repo]", "list"),
        ("Repo | Other", None),
        ("Any", None),
        ("Callable[[int], str]", "Callable"),
        ("Optional[" * 5000 + "Repo" + "]" * 5000, None),
    ],
)
def test_annotation_name(annotation: str, expected: str | None) -> None:
    assert annotation_name(annotation) == expected


def test_receiver_types_per_language() -> None:
    python = calls("python", "def f(a: Repo, b):\n    a.save()\n    b.load()\n")
    assert python["a.save"].metadata["receiver"] == "Repo"
    assert "receiver" not in python["b.load"].metadata

    java = calls(
        "java",
        "class A { Repo repo; void f(Other o) {"
        " repo.save(); o.load(); var x = new Box(); x.open(); } }",
    )
    assert {t: r.metadata.get("receiver") for t, r in java.items()} == {
        "repo.save": "Repo",
        "o.load": "Other",
        "Box": None,
        "x.open": "Box",
    }

    cpp = calls(
        "cpp",
        "void f(const Repo& r) { r.save(); std::unique_ptr<Box> b; b->open();"
        " auto p = new Pen(); p->draw(); }",
    )
    assert cpp["r.save"].metadata["receiver"] == "Repo"
    assert cpp["b->open"].metadata["receiver"] == "Box"
    assert cpp["p->draw"].metadata["receiver"] == "Pen"


def test_a_name_used_as_a_type_parameter_is_not_followed() -> None:
    # "factory" is a parameter: what it returns is unknown.
    found = calls("python", "def f(factory):\n    x = factory()\n    x.save()\n")
    assert "receiver" not in found["x.save"].metadata
