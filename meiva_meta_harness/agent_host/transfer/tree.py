"""Walk and hash a directory tree without following symlinks."""

import hashlib
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Final

# How much of a file is held in memory at a time.
CHUNK_BYTES: Final = 256 << 10


def walk(root: Path) -> Iterator[tuple[str, Path, os.stat_result]]:
    """`root` itself (as ""), then everything under it, each directory before its content."""
    pending = [("", root)]
    while pending:
        name, path = pending.pop()
        found = path.lstat()
        yield name, path, found
        if stat.S_ISDIR(found.st_mode):
            children = sorted((child.name for child in path.iterdir()), reverse=True)
            pending += [(f"{name}/{child}" if name else child, path / child) for child in children]


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()
