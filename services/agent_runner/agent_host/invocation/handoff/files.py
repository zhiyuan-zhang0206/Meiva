import fcntl
import hashlib
import os
import shutil
import stat
import tempfile
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from io import BufferedReader
from pathlib import Path

from base.cluster.authority.peer_contract.trust import canonical_json
from base.host.atomic_io import fsync_parent

from .evidence import HandoffError

_DARWIN_FULLFSYNC = 51


@dataclass(frozen=True, slots=True)
class HandoffTrees:
    workspace: Path
    provider: Path

    def fingerprints(
        self, *, agent_state_dir: Path, durable: bool, darwin: bool
    ) -> tuple[str, str]:
        _require_canonical(self.workspace)
        _require_canonical(self.provider)
        for first, second in (
            (self.workspace, self.provider),
            (self.workspace, agent_state_dir),
            (self.provider, agent_state_dir),
        ):
            if first.is_relative_to(second) or second.is_relative_to(first):
                raise HandoffError("workspace, provider, and agent state trees must be separate")
        return (
            _fingerprint_tree(self.workspace, durable=durable, darwin=darwin, workspace=True),
            _fingerprint_tree(self.provider, durable=durable, darwin=darwin, workspace=False),
        )


def _require_canonical(path: Path) -> None:
    if not path.is_absolute() or path.resolve() != path:
        raise HandoffError(f"handoff requires a canonical absolute path: {path}")


@contextmanager
def _open_file(path: Path) -> Generator[BufferedReader]:
    _require_canonical(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise HandoffError(f"handoff requires a regular unshared file: {path}")
        yield stream


def _flush_file(fd: int, *, darwin: bool) -> None:
    os.fsync(fd)
    if darwin:
        _ = fcntl.fcntl(fd, _DARWIN_FULLFSYNC)


def database_digest(path: Path) -> str:
    with _open_file(path) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def flush_database(path: Path, *, darwin: bool) -> None:
    with _open_file(path) as stream:
        _flush_file(stream.fileno(), darwin=darwin)
    fsync_parent(path)


def copy_database(incoming: Path, target: Path) -> None:
    with _open_file(incoming) as source, target.open("wb") as destination:
        shutil.copyfileobj(source, destination)


@contextmanager
def temporary_database(directory: Path) -> Generator[Path]:
    fd, name = tempfile.mkstemp(prefix=".handoff-", suffix=".db", dir=directory)
    os.close(fd)
    path = Path(name)
    try:
        yield path
    finally:
        for suffix in ("", "-wal", "-shm"):
            with suppress(FileNotFoundError):
                path.with_name(path.name + suffix).unlink()


def _tree_entries(
    directory: Path, *, durable: bool, darwin: bool, workspace: bool
) -> Generator[bytes]:
    for path in sorted(directory.iterdir()):
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise HandoffError(f"handoff does not follow symbolic links: {path}")
        if workspace and path.name == ".git" and not stat.S_ISDIR(mode):
            raise HandoffError(f"handoff requires a self-contained Git workspace: {path}")
        if stat.S_ISDIR(mode):
            yield canonical_json({"dir": path.name, "mode": stat.S_IMODE(mode)})
            yield from _tree_entries(path, durable=durable, darwin=darwin, workspace=workspace)
            yield b"end"
        else:
            with _open_file(path) as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if durable:
                    _flush_file(stream.fileno(), darwin=darwin)
            yield canonical_json({"file": path.name, "mode": stat.S_IMODE(mode), "sha256": digest})
    if durable:
        fsync_parent(directory / ".directory")
        if darwin:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                _ = fcntl.fcntl(fd, _DARWIN_FULLFSYNC)
            finally:
                os.close(fd)


def _fingerprint_tree(directory: Path, *, durable: bool, darwin: bool, workspace: bool) -> str:
    if not directory.is_dir():
        raise HandoffError(f"handoff tree must be a directory: {directory}")
    digest = hashlib.sha256(b"meiva.handoff-tree.v1\n")
    digest.update(canonical_json({"mode": stat.S_IMODE(directory.stat().st_mode)}) + b"\n")
    for entry in _tree_entries(directory, durable=durable, darwin=darwin, workspace=workspace):
        digest.update(entry + b"\n")
    if durable:
        fsync_parent(directory)
    return digest.hexdigest()
