"""Server-side citation validation on a token stream (ADR-012).

The model cites sources by opaque label (``[C3]``, or ``[C1, C3]``). Only
labels that were in its context are passed on; others are removed before the
text reaches the client. ``cited`` is authoritative: clients link a marker
only if its label is listed there (text crafted like ``[C[C9]7]`` can still
leave something that looks like a marker). This proves the *source exists and
was shown to the model*, not that it supports the sentence: that is a quality
question for evaluation.

A marker can be split across stream chunks (``"[C"`` + ``"3]"``). The filter
holds back the shortest tail that could still become a marker; the grammar is
bounded (1-3 digits, at most 10 labels), so the held text is too.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_LABEL = r"C\d{1,3}"
# The optional leading space goes with the marker, so removing it does not
# leave "text ." behind.
_MARKER = re.compile(rf"( ?)\[({_LABEL}(?:, ?{_LABEL}){{0,9}})\]")
_PARTIAL_TAIL = re.compile(rf"(?: ?\[(?:{_LABEL}, ?){{0,9}}(?:C\d{{0,3}})?| )$")


class CitationFilter:
    def __init__(self, allowed: Iterable[str]) -> None:
        self._allowed = frozenset(allowed)
        self._buffer = ""
        self.cited: list[str] = []  # valid labels, in order of first use
        self.invalid = 0  # markers' labels that were not in the context

    def feed(self, text: str) -> str:
        """Add streamed text; return the part that is safe to send now."""
        self._buffer += text
        tail = _PARTIAL_TAIL.search(self._buffer)
        cut = tail.start() if tail else len(self._buffer)
        ready, self._buffer = self._buffer[:cut], self._buffer[cut:]
        return _MARKER.sub(self._replace, ready)

    def finish(self) -> str:
        """End of stream: whatever was held back is ordinary text."""
        rest, self._buffer = self._buffer, ""
        return rest

    def _replace(self, match: re.Match[str]) -> str:
        valid: list[str] = []
        for label in re.findall(_LABEL, match.group(2)):
            if label not in self._allowed:
                self.invalid += 1
                continue
            if label not in valid:
                valid.append(label)
            if label not in self.cited:
                self.cited.append(label)
        if not valid:
            return ""
        return match.group(1) + "".join(f"[{label}]" for label in valid)


def strip_markers(text: str) -> str:
    """Remove markers from an earlier answer before it is sent as history:
    its ``[C1]`` referred to that turn's sources, not to the current ones."""
    return _MARKER.sub("", text)
