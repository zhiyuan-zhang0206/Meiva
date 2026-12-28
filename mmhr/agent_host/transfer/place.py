"""Move a staged bundle to its destinations, so that running it again finishes the job, or take
back what was moved."""

import os
import stat
from collections.abc import Iterator, Mapping
from enum import Enum, auto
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


class _State(Enum):
    """Where an item is, told by its staged copy and its destination."""

    UNPLACED = auto()
    LINKED = auto()
    """A file is placed by a link and an unlink, and a killed Host can stop between them."""
    PLACED = auto()
    FOREIGN = auto()
    """Still staged, and something else is at the destination."""
    CHANGED = auto()
    """No longer staged, and the destination does not hold what was sent."""
    MISSING = auto()


def _state(staged: Path, target: Path, entries: tuple[Entry, ...]) -> _State:
    here, there = os.path.lexists(staged), os.path.lexists(target)
    if here:
        if not there:
            return _State.UNPLACED
        # Of the entries themselves: a symlink at the destination may lead anywhere, or nowhere.
        linked = os.path.samestat(staged.lstat(), target.lstat())
        return _State.LINKED if linked else _State.FOREIGN
    if not there:
        return _State.MISSING
    return _State.PLACED if _holds(target, entries) else _State.CHANGED


def _items(
    manifest: Manifest, roots: Mapping[Root, Path]
) -> Iterator[tuple[Path, Path, tuple[Entry, ...]]]:
    """Each item's staged path, destination and content."""
    for index, destination in enumerate(manifest.header.items):
        target = destination_path(destination, roots)
        staged = staged_path(target, manifest.header.transfer_id, index)
        yield staged, target, manifest.entries[index]


def _pending(staged: Path, target: Path, entries: tuple[Entry, ...]) -> bool:
    """Whether this item still has to be placed; refuses a destination that is not its own."""
    match _state(staged, target, entries):
        case _State.UNPLACED | _State.LINKED:
            return True
        case _State.PLACED:
            return False
        case _State.FOREIGN | _State.CHANGED:
            raise ForeignDestinationError(str(target))
        case _State.MISSING:
            raise MissingItemError(str(target))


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
    pending = [
        (staged, target)
        for staged, target, entries in _items(manifest, roots)
        if _pending(staged, target, entries)
    ]
    for staged, target in pending:
        _move(staged, target)


def withdraw(manifest: Manifest, roots: Mapping[Root, Path]) -> list[Path]:
    """Take what `place` moved back off its destinations, for `discard` to remove; safe to run
    again after a killed Host. A destination that changed since is left, and returned."""
    left: list[Path] = []
    for staged, target, entries in _items(manifest, roots):
        match _state(staged, target, entries):
            case _State.LINKED:
                target.unlink()
                fsync_parent(target)
            case _State.PLACED:
                # One rename: a half removed directory would no longer be known as sent.
                _ = target.rename(staged)
                fsync_parent(target)
            case _State.CHANGED:
                left.append(target)
            case _State.UNPLACED | _State.FOREIGN | _State.MISSING:
                pass
    return left
