"""Test helpers: build GitHub-style tarballs in memory."""

from __future__ import annotations

import io
import tarfile
from dataclasses import dataclass


@dataclass
class Member:
    name: str
    data: bytes = b""
    kind: str = "file"  # file | dir | symlink | hardlink | fifo
    target: str = ""


def make_tarball(
    files: dict[str, bytes] | None = None,
    *,
    top: str = "octo-demo-abc1234",
    extra: list[Member] | None = None,
) -> bytes:
    """gzip tarball with GitHub's layout: everything under one top-level directory."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        top_info = tarfile.TarInfo(top)
        top_info.type = tarfile.DIRTYPE
        tar.addfile(top_info)
        for path, data in (files or {}).items():
            info = tarfile.TarInfo(f"{top}/{path}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for m in extra or []:
            info = tarfile.TarInfo(m.name)
            if m.kind == "file":
                info.size = len(m.data)
                tar.addfile(info, io.BytesIO(m.data))
                continue
            info.type = {
                "dir": tarfile.DIRTYPE,
                "symlink": tarfile.SYMTYPE,
                "hardlink": tarfile.LNKTYPE,
                "fifo": tarfile.FIFOTYPE,
            }[m.kind]
            info.linkname = m.target
            tar.addfile(info)
    return buf.getvalue()
