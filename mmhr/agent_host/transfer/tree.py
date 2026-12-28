"""Walk and hash a directory tree without following symlinks."""

import hashlib
import os
import stat
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Final, Protocol

# How much of a file is held in memory at a time.
CHUNK_BYTES: Final = 256 << 10


class Tree(Protocol):
    """`walk`, as something that only counts takes it."""

    def __call__(
        self, root: Path, *, missing_ok: bool
    ) -> Iterable[tuple[str, Path, os.stat_result]]: ...


def walk(
    root: Path, *, skip: tuple[str, ...] = (), missing_ok: bool = False
) -> Iterator[tuple[str, Path, os.stat_result]]:
    """`root` itself (as ""), then everything under it, each directory before its content.

    Names ending in one of `skip` are not looked at. With `missing_ok`, what is removed after its
    directory was listed is left out; without it, that raises and names the path."""
    pending = [("", root)]
    while pending:
        name, path = pending.pop()
        try:
            found = path.lstat()
            children = _children(path, skip) if stat.S_ISDIR(found.st_mode) else []
        except FileNotFoundError:
            if missing_ok:
                continue
            raise
        yield name, path, found
        pending += [(f"{name}/{child}" if name else child, path / child) for child in children]


def _children(directory: Path, skip: tuple[str, ...]) -> list[str]:
    """The names in `directory`, last first, as `walk` takes them from the end."""
    names = (child.name for child in directory.iterdir())
    return sorted((name for name in names if not name.endswith(skip)), reverse=True)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()
