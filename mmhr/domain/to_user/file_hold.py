"""The one owner of an open file that worker threads open and read."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Self


class FileHold:
    """Holds one file from before it is opened until it is released and nobody uses it.

    A cancelled request leaves its worker thread running, perhaps still opening or reading the
    file. So the hold exists before the file is opened, and the handle is closed by whichever ends
    last: the release, which never waits, or the use in progress. After a release no use starts.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._handle: int | None = None
        self._uses = 0
        self._released = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.release()

    def release(self) -> None:
        with self._lock:
            self._released = True
            self._close_if_unused()

    def open(self, path: Path, *, confined: bool = False) -> os.stat_result:
        with self._use():
            if self._handle is not None:
                raise RuntimeError("the hold already has a file")
            flags = os.O_RDONLY | os.O_NONBLOCK
            self._handle = _open_resolved(path, flags) if confined else os.open(path, flags)
            return os.fstat(self._handle)

    def read(self, size: int, offset: int) -> tuple[bytes, os.stat_result]:
        """The bytes, and the state of the file right after they were read."""
        with self.in_use() as handle:
            return os.pread(handle, size, offset), os.fstat(handle)

    @contextmanager
    def in_use(self) -> Generator[int]:
        with self._use():
            if self._handle is None:
                raise RuntimeError("the hold has no file yet")
            yield self._handle

    @contextmanager
    def _use(self) -> Generator[None]:
        with self._lock:
            if self._released:
                raise RuntimeError("the file was released")
            self._uses += 1
        try:
            yield
        finally:
            with self._lock:
                self._uses -= 1
                self._close_if_unused()

    def _close_if_unused(self) -> None:
        if self._released and not self._uses and self._handle is not None:
            handle, self._handle = self._handle, None
            os.close(handle)


def _open_resolved(path: Path, flags: int) -> int:
    # A confined read checked the canonical path. Do not follow a replacement symlink
    # in any component between that check and the open, even on a writable workspace.
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, directory)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, directory, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, flags | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)
