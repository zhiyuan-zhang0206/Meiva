"""Move a staged bundle to its destinations, so that running it again finishes the job."""

import os
import stat
from collections.abc import Mapping
from pathlib import Path

from base.host.atomic_io import fsync_parent

from .manifest import Entry, Manifest, Root
from .staging import destination_path, staged_path
from .tree import file_sha256, walk


class ForeignDestinationError(FileExistsError):
    """A destination holds something this transfer did not put there; it is left as it is."""


class MissingItemError(FileNotFoundError):
    """An item is neither staged nor placed."""


def _entry(relative: str, path: Path, found: os.stat_result) -> Entry | None:
    if stat.S_ISDIR(found.st_mode):
        return Entry(path=relative, kind="directory")
    if stat.S_ISLNK(found.st_mode):
        return Entry(path=relative, kind="link", target=str(path.readlink()))
    if stat.S_ISREG(found.st_mode):
        return Entry(path=relative, kind="file", size=found.st_size, sha256=file_sha256(path))
    return None


def _holds(target: Path, entries: tuple[Entry, ...]) -> bool:
    expected = {entry.path: entry for entry in entries}
    for relative, path, found in walk(target):
        wanted = expected.pop(relative, None)
        if wanted is None or wanted != _entry(relative, path, found):
            return False
    return not expected


def _pending(staged: Path, target: Path, entries: tuple[Entry, ...]) -> bool:
    """Whether this item still has to be placed; refuses a destination that is not its own."""
    here, there = os.path.lexists(staged), os.path.lexists(target)
    if here:
        # A file is placed by a link and an unlink, and a killed Host can stop between them.
        if not there or staged.samefile(target):
            return True
        raise ForeignDestinationError(str(target))
    if not there:
        raise MissingItemError(str(target))
    if not _holds(target, entries):
        raise ForeignDestinationError(str(target))
    return False


def _move(staged: Path, target: Path) -> None:
    if staged.is_dir():
        _ = staged.rename(target)
    else:
        # Unlike a rename, a link never replaces a file.
        if not os.path.lexists(target):
            target.hardlink_to(staged)
        staged.unlink()
    fsync_parent(target)


def place(manifest: Manifest, roots: Mapping[Root, Path]) -> None:
    """Every item is checked before the first one moves, so a refusal changes nothing."""
    pending: list[tuple[Path, Path]] = []
    for index, destination in enumerate(manifest.header.items):
        target = destination_path(destination, roots)
        staged = staged_path(target, manifest.header.transfer_id, index)
        if _pending(staged, target, manifest.entries[index]):
            pending.append((staged, target))
    for staged, target in pending:
        _move(staged, target)
