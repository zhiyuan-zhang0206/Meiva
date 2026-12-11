from collections.abc import Callable
from hashlib import file_digest, sha256
from os import fsync
from pathlib import Path
from stat import S_ISREG
from typing import BinaryIO
from uuid import UUID

from base.host.atomic_io import fsync_parent
from ops.agent_transfer.errors import (
    WorkspaceTransferConflictError,
    WorkspaceTransferCorruptError,
    WorkspaceTransferTooLargeError,
)
from ops.rpc_schemas.transfer import (
    HISTORY_FILE_BYTES,
    HISTORY_PART_BYTES,
    HistoricalFile,
    HistoryFileKind,
    HistoryPartRequest,
)

type FetchHistoryPart = Callable[[HistoryPartRequest], bytes]


def fsync_through(path: Path, root: Path) -> None:
    _ = path.relative_to(root)
    for child in (path, *path.parents):
        if child == root:
            return
        fsync_parent(child)


def _stamp(path: Path) -> tuple[int, int, int, int, int]:
    stat = path.stat()
    if not S_ISREG(stat.st_mode):
        raise WorkspaceTransferConflictError("Historical content must be a regular file")
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def describe_history_file(path: Path) -> HistoricalFile:
    stamp = _stamp(path)
    size = stamp[2]
    if size > HISTORY_FILE_BYTES:
        raise WorkspaceTransferTooLargeError(
            f"Historical file is {size} bytes, over the {HISTORY_FILE_BYTES}-byte copy limit"
        )
    total = sha256()
    parts: list[str] = []
    with path.open("rb") as stream:
        remaining = size
        while remaining:
            part = stream.read(min(remaining, HISTORY_PART_BYTES))
            if not part:
                raise WorkspaceTransferConflictError("Historical file shrank during export")
            total.update(part)
            parts.append(sha256(part).hexdigest())
            remaining -= len(part)
    if _stamp(path) != stamp:
        raise WorkspaceTransferConflictError("Historical file changed during export")
    return HistoricalFile(size=size, sha256=total.hexdigest(), parts=tuple(parts))


def _verify_part(part: bytes, request: HistoryPartRequest) -> None:
    if len(part) != request.size or sha256(part).hexdigest() != request.sha256:
        raise WorkspaceTransferCorruptError(f"Historical file part {request.index} changed")


def export_history_part(path: Path, request: HistoryPartRequest) -> bytes:
    _ = _stamp(path)
    with path.open("rb") as stream:
        _ = stream.seek(request.index * HISTORY_PART_BYTES)
        part = stream.read(request.size)
    _verify_part(part, request)
    return part


def _verified_prefix(
    stream: BinaryIO, binding: UUID, kind: HistoryFileKind, file: HistoricalFile
) -> int:
    _ = stream.seek(0)
    for index, _ in enumerate(file.parts):
        request = file.part(binding, kind, index)
        part = stream.read(request.size)
        if len(part) != request.size or sha256(part).hexdigest() != request.sha256:
            _ = stream.seek(index * HISTORY_PART_BYTES)
            _ = stream.truncate()
            return index
    if stream.read(1):
        _ = stream.truncate(file.size)
    return len(file.parts)


def _sealed_prefix(path: Path, file: HistoricalFile) -> bool:
    if not path.exists() or path.stat().st_mode & 0o222:
        return False
    with path.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != file.sha256:
            raise WorkspaceTransferCorruptError("Read-only staged history does not match its hash")
    return True


def receive_history_file(
    path: Path,
    binding: UUID,
    kind: HistoryFileKind,
    file: HistoricalFile,
    fetch: FetchHistoryPart,
) -> None:
    if _sealed_prefix(path, file):
        return
    with path.open("a+b") as stream:
        start = _verified_prefix(stream, binding, kind, file)
        for index in range(start, len(file.parts)):
            request = file.part(binding, kind, index)
            part = fetch(request)
            _verify_part(part, request)
            _ = stream.write(part)
            stream.flush()
        fsync(stream.fileno())
        _ = stream.seek(0)
        if file_digest(stream, "sha256").hexdigest() != file.sha256:
            raise WorkspaceTransferCorruptError("Historical file does not match the manifest hash")
