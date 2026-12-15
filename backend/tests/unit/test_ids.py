import time

from app.shared.ids import uuid7


def test_version_and_variant_bits() -> None:
    u = uuid7()
    assert u.version == 7
    assert (u.int >> 62) & 0b11 == 0b10  # RFC 4122/9562 variant


def test_embeds_current_unix_ms() -> None:
    before = time.time_ns() // 1_000_000
    u = uuid7()
    after = time.time_ns() // 1_000_000
    ts = u.int >> 80
    assert before <= ts <= after + 1


def test_monotonic_within_process() -> None:
    ids = [uuid7() for _ in range(10_000)]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)
