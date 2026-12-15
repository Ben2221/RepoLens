"""Query analysis: which parts of a search query look like code identifiers.

The symbol retriever only runs on identifiers. Feeding it ordinary words
("where", "token") would match hundreds of short symbol names by trigram
similarity and add noise to the fusion, so a word counts as an identifier only
when it carries a code signal:

* ``snake_case`` / ``SCREAMING_CASE`` (an underscore),
* ``camelCase`` / ``PascalCase`` (an inner capital: ``getUser``, ``APIRouter``),
* dotted access (``APIRouter.add_api_route``) or a trailing call (``Depends()``),
* backticks around it (``` `router` ```),
* or the whole query is a single word (a "go to symbol" query).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MAX_IDENTIFIERS = 5

_BACKTICK = re.compile(r"`([^`]{1,200})`")
_CANDIDATE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*(\(\))?")
_INNER_CAPITAL = re.compile(r"[a-z0-9][A-Z]|[A-Z]{2}[a-z]")


@dataclass(frozen=True, slots=True)
class Identifier:
    """``qualified`` as written (``APIRouter.add_api_route``); ``name`` is its
    last segment, which is what ``code_symbols.name`` stores."""

    qualified: str
    name: str


@dataclass(frozen=True, slots=True)
class QueryAnalysis:
    text: str
    identifiers: tuple[Identifier, ...]


def _looks_like_code(token: str, called: bool) -> bool:
    return called or "_" in token or "." in token or bool(_INNER_CAPITAL.search(token))


def analyze_query(query: str) -> QueryAnalysis:
    text = " ".join(query.split())
    found: list[str] = [
        m.strip() for m in _BACKTICK.findall(text) if _CANDIDATE.fullmatch(m.strip())
    ]
    matches = list(_CANDIDATE.finditer(text))
    single_word = len(matches) == 1 and matches[0].group(0) == text.rstrip("?")
    for m in matches:
        token = m.group(0).removesuffix("()")
        if single_word or _looks_like_code(token, m.group(1) is not None):
            found.append(token)

    identifiers: list[Identifier] = []
    seen: set[str] = set()
    for raw in found:
        token = raw.removesuffix("()").strip(".")
        name = token.rsplit(".", 1)[-1]
        if len(name) < 2 or token.lower() in seen:
            continue
        seen.add(token.lower())
        identifiers.append(Identifier(qualified=token, name=name))
        if len(identifiers) == MAX_IDENTIFIERS:
            break
    return QueryAnalysis(text=text, identifiers=tuple(identifiers))
