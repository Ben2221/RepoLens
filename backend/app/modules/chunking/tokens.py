"""Provider-independent token estimate.

Why not the provider's tokenizer? Each provider has its own (OpenAI's
cl100k/o200k, Voyage's own), tiktoken downloads its vocabulary at runtime,
and chunk *sizing* does not need exactness: it needs a cheap, deterministic,
offline count that rarely underestimates.

Calibration (2026-12-15, FastAPI repository, 21,916 blocks of 20 lines of
.py/.md/.js/.ts/.yml/.json/.html/.css; real count = tiktoken cl100k_base):
real / estimate had median 0.75, p95 0.92, p99 1.01, max 2.35. So the
estimate is an upper bound for ~99% of blocks; the worst case (2.35x) on a
512-token chunk is ~1,200 real tokens, far below the models' 8k-32k input
limits. Re-run the calibration if the formula changes.
"""

from __future__ import annotations

import math
import re

_TOKEN = re.compile(r"[A-Za-z]+|\d+|\n[ \t]+|[^\x00-\x7f]|[^\sA-Za-z\d]")


def estimate_tokens(text: str) -> int:
    total = 0.0
    for match in _TOKEN.findall(text):
        first = match[0]
        if first.isascii() and first.isalpha():
            total += math.ceil(len(match) / 6)  # long identifiers -> several BPE pieces
        elif first.isdigit():
            total += math.ceil(len(match) / 3)
        elif not first.isascii():
            total += 1.5  # CJK, emoji, accented letters: often 1-3 tokens each
        else:
            total += 1  # punctuation, operators, an indentation run
    return math.ceil(total)
