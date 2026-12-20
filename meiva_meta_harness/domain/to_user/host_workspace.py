import base64
import hashlib
import mimetypes
import os
import posixpath
import stat
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from heapq import nsmallest
from pathlib import Path
from typing import Annotated, Literal

from pydantic import UUID7, BaseModel, ConfigDict, Field

from base.agents.to_user.models import (
    FileRoot,
    WorkspaceDirEntry,
    WorkspaceDirListing,
    WorkspaceFileResponse,
)
from base.agents.to_user.resources import open_workspace_directory
from meiva_meta_harness.domain.to_user.host_links import (
    LinkedFilePolicy,
    ordinary_component,
    written_path,
)

_FILE_LIMIT = 50 << 20
_TEXT_LIMIT = 1 << 20
_CHUNK_LIMIT = 3 << 20
_ENTRY_LIMIT = 200
_MIME = frozenset(
    {
        "application/pdf",
        "image/gif",
        "image/jpeg",
        "image/png",
        "image/webp",
        "audio/mpeg",
        "audio/ogg",
        "audio/wav",
        "video/mp4",
        "video/webm",
    }
)


class WorkspaceFileChangedError(ValueError):
    pass


class WorkspaceDirectoryError(ValueError):
    pass


class HostWorkspaceRead(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    agent: UUID7
    mode: Literal["list", "content", "raw"]
    path: Annotated[str, Field(max_length=2048)] = ""
    offset: Annotated[int, Field(ge=0, le=_FILE_LIMIT)] = 0
    version: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    source_item_id: Annotated[str, Field(min_length=1, max_length=200)] | None = None

    via: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=2048)]], Field(max_length=8)
    ] = Field(default_factory=list)


class WorkspaceFileChunk(BaseModel):
    content_base64: str
    name: str
    size: int
    content_type: str
    version: str
    next_offset: int | None


def workspace_path(value: str) -> tuple[str, ...]:
    if not value:
        return ()
    parts = tuple(value.split("/"))
    if len(parts) > 48 or any(not _valid_component(part) for part in parts):
        raise ValueError("Workspace path must name a visible relative entry")
    return parts


def _valid_component(value: str) -> bool:
    return ordinary_component(value)


def passive_content_type(name: str) -> str:
    mime, _ = mimetypes.guess_type(name)
    return mime if mime in _MIME else "application/octet-stream"


def _modified(info: os.stat_result) -> datetime:
    return datetime.fromtimestamp(info.st_mtime, UTC)


def _entries(directory: int, parts: tuple[str, ...]) -> Iterator[WorkspaceDirEntry]:
    with os.scandir(directory) as entries:
        for entry in entries:
            if not _valid_component(entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                kind, size = "dir", None
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                kind, size = "file", info.st_size
            else:
                continue
            yield WorkspaceDirEntry(
                name=entry.name,
                path="/".join((*parts, entry.name)),
                kind=kind,
                size=size,
                modified_at=_modified(info),
            )


@contextmanager
def _open_file(
    workspace: Path, parts: tuple[str, ...]
) -> Generator[tuple[int, int, str, os.stat_result]]:
    if not parts:
        raise ValueError("A workspace file path is required")
    with open_workspace_directory(workspace.joinpath(*parts[:-1])) as directory:
        name = parts[-1]
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(handle)
            if stat.S_ISDIR(info.st_mode):
                raise WorkspaceDirectoryError("Directories cannot be opened as a file")
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Workspace entries must be single-link regular files")
            yield directory, handle, name, info
        finally:
            os.close(handle)


def _version(info: os.stat_result) -> str:
    return hashlib.sha256(
        f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}".encode()
    ).hexdigest()


def _assert_unchanged(directory: int, name: str, version: str) -> None:
    try:
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise WorkspaceFileChangedError("The workspace entry changed during the read") from exc
    if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1 or _version(current) != version:
        raise WorkspaceFileChangedError("The workspace entry changed during the read")


def _text(handle: int, size: int) -> str | None:
    if size > _TEXT_LIMIT:
        return None
    data = os.pread(handle, size, 0)
    try:
        return None if b"\x00" in data else data.decode()
    except UnicodeDecodeError:
        return None


def _chunk(
    handle: int, name: str, info: os.stat_result, request: HostWorkspaceRead, version: str
) -> WorkspaceFileChunk:
    if info.st_size > _FILE_LIMIT or request.offset > info.st_size:
        raise ValueError("Workspace download exceeds the file window")
    if (request.offset or request.version is not None) and request.version != version:
        raise WorkspaceFileChangedError("The workspace entry changed after the previous window")
    block = os.pread(handle, min(_CHUNK_LIMIT, info.st_size - request.offset), request.offset)
    end = request.offset + len(block)
    return WorkspaceFileChunk(
        content_base64=base64.b64encode(block).decode(),
        name=name,
        size=info.st_size,
        content_type=passive_content_type(name),
        version=version,
        next_offset=end if end < info.st_size else None,
    )


def normalized_workspace_path(workspace: Path, href: str) -> tuple[str, ...]:
    supplied = written_path(href) if href else ""
    clean = Path(posixpath.normpath(supplied))
    if clean.is_absolute():
        clean = clean.relative_to(workspace)
    return workspace_path("/".join(clean.parts))


def read_host_workspace(
    workspace: Path, request: HostWorkspaceRead, *, policy: LinkedFilePolicy | None = None
) -> WorkspaceDirListing | WorkspaceFileResponse | WorkspaceFileChunk:
    if request.source_item_id is not None or request.via:
        raise ValueError("A linked file requires its verified message")
    parts = normalized_workspace_path(workspace, request.path)
    relative = "/".join(parts)
    root = FileRoot(kind="workspace", path="", agent_id=None)
    target = workspace.joinpath(*parts)
    if request.mode == "list":
        if policy is not None:
            policy.require_ordinary(target)
        with open_workspace_directory(target) as directory:
            entries = nsmallest(
                _ENTRY_LIMIT + 1,
                _entries(directory, parts),
                key=lambda entry: (entry.kind != "dir", entry.name.casefold(), entry.name),
            )
        return WorkspaceDirListing(
            path=relative,
            root=root,
            parent="/".join(parts[:-1]) if parts else None,
            entries=entries[:_ENTRY_LIMIT],
            truncated=len(entries) > _ENTRY_LIMIT,
        )

    if policy is not None:
        resolved = policy.resolved_target(target)
        parts = workspace_path(resolved.relative_to(workspace).as_posix())
    return _read_file(workspace, parts, relative, root, request)


def read_host_linked_file(
    workspace: Path,
    policy: LinkedFilePolicy,
    target: Path,
    request: HostWorkspaceRead,
    *,
    alias: int | None,
) -> WorkspaceFileResponse | WorkspaceFileChunk:
    if request.source_item_id is None or request.mode == "list":
        raise ValueError("A linked file does not grant directory access")
    if target.is_relative_to(workspace):
        root = FileRoot(kind="workspace", path=str(workspace), agent_id=alias)
    elif target.is_relative_to(policy.user_home):
        root = FileRoot(kind="home", path=str(policy.user_home), agent_id=None)
    else:
        root = FileRoot(kind="machine", path=target.anchor, agent_id=None)
    resolved = policy.resolved_target(target)
    return _read_file(Path(resolved.anchor), resolved.parts[1:], str(target), root, request)


def _read_file(
    workspace: Path,
    parts: tuple[str, ...],
    shown_path: str,
    root: FileRoot,
    request: HostWorkspaceRead,
) -> WorkspaceFileResponse | WorkspaceFileChunk:
    name = Path(shown_path).name
    with _open_file(workspace, parts) as (directory, handle, entry, info):
        version = _version(info)
        if request.mode == "raw":
            result = _chunk(handle, name, info, request, version)
            _assert_unchanged(directory, entry, version)
            return result
        content = _text(handle, info.st_size)
        _assert_unchanged(directory, entry, version)
        return WorkspaceFileResponse(
            path=shown_path,
            root=root,
            name=name,
            extension=Path(name).suffix.lower(),
            content=content or "",
            size=info.st_size,
            binary=content is None,
            modified_at=_modified(info),
        )
