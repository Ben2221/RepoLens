"""Time-ordered UUIDs (UUIDv7, RFC 9562).

Why not uuid4 for primary keys? Random keys are inserted at random positions
in the B-tree index, so every insert touches a different leaf page: poor cache
locality, page splits, index bloat. UUIDv7 starts with a millisecond timestamp,
so new keys land at the right edge of the index (like a bigserial) while still
being globally unique and not guessable by enumeration.

Python 3.14 adds ``uuid.uuid7``; we target 3.12, so it is implemented here.
"""

from __future__ import annotations

import os
import threading
import time
import uuid

_lock = threading.Lock()
_last_ms = 0
_counter = 0


def uuid7() -> uuid.UUID:
    """Generate a UUIDv7.

    Layout (128 bits):
      48 bits unix_ts_ms | 4 bits version (7) | 12 bits rand_a | 2 bits variant | 62 bits rand_b

    rand_a is used as a per-millisecond counter (RFC 9562 "method 1") so IDs
    generated within the same millisecond by this process stay monotonic.
    """
    global _last_ms, _counter
    with _lock:
        ms = time.time_ns() // 1_000_000
        if ms > _last_ms:
            _last_ms = ms
            _counter = int.from_bytes(os.urandom(2)) & 0x7FF  # random start, leave headroom
        else:
            # Same millisecond (or clock went backwards): keep the last timestamp
            # and bump the counter; on overflow, borrow the next millisecond.
            _counter += 1
            if _counter > 0xFFF:
                _last_ms += 1
                _counter = 0
            ms = _last_ms
        counter = _counter

    rand_b = int.from_bytes(os.urandom(8)) & ((1 << 62) - 1)
    value = (ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76
    value |= counter << 64
    value |= 0b10 << 62
    value |= rand_b
    return uuid.UUID(int=value)
