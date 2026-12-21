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
from meiva_meta_harness.domain.to_user.host_links import (
    LinkedFilePolicy,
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


def passive_content_type(name: str) -> str:
    mime, _ = mimetypes.guess_type(name)
    return mime if mime in _MIME else "application/octet-stream"


def _modified(info: os.stat_result) -> datetime:
    return datetime.fromtimestamp(info.st_mtime, UTC)


def _entries(
    directory: Path, shown_path: str, *, inside_workspace: bool
) -> Iterator[WorkspaceDirEntry]:
    with os.scandir(directory) as entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=True)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                kind, size = "dir", None
            elif stat.S_ISREG(info.st_mode):
                kind, size = "file", info.st_size
            else:
                continue
            if inside_workspace:
                entry_path = f"{shown_path}/{entry.name}" if shown_path else entry.name
            else:
                entry_path = str(directory / entry.name)
            yield WorkspaceDirEntry(
                name=entry.name,
                path=entry_path,
                kind=kind,
                size=size,
                modified_at=_modified(info),
            )


@contextmanager
def _open_file(target: Path) -> Generator[tuple[Path, int, os.stat_result]]:
    try:
        resolved = target.resolve(strict=True)
    except RuntimeError as exc:
        raise ValueError("The file has an invalid symbolic link") from exc
    handle = os.open(resolved, os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(handle)
        if stat.S_ISDIR(info.st_mode):
            raise WorkspaceDirectoryError("Directories cannot be opened as a file")
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Only regular files can be opened")
        yield resolved, handle, info
    finally:
        os.close(handle)


def _version(info: os.stat_result) -> str:
    return hashlib.sha256(
        f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}".encode()
    ).hexdigest()


def _assert_unchanged(resolved: Path, version: str) -> None:
    try:
        current = resolved.stat()
    except FileNotFoundError as exc:
        raise WorkspaceFileChangedError("The workspace entry changed during the read") from exc
    if not stat.S_ISREG(current.st_mode) or _version(current) != version:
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


def _resolve_href(
    workspace: Path,
    href: str,
    *,
    policy: LinkedFilePolicy | None,
    document: Path | None,
) -> Path:
    if policy is not None:
        return policy.target(workspace, href, document=document)
    raw = written_path(href)
    if raw.startswith("~"):
        raise ValueError("The link must use the host account home")
    base = document.parent if document is not None else workspace
    return Path(posixpath.normpath(base / raw))


def _resolve_target(
    workspace: Path,
    request: HostWorkspaceRead,
    *,
    policy: LinkedFilePolicy | None,
) -> Path:
    document: Path | None = None
    for href in request.via:
        document = _resolve_href(workspace, href, policy=policy, document=document)
    if not request.path:
        return document.parent if document is not None else workspace
    return _resolve_href(workspace, request.path, policy=policy, document=document)


def _file_root(
    effective_workspace: Path, target: Path, policy: LinkedFilePolicy | None
) -> tuple[FileRoot, str, bool]:
    if target.is_relative_to(effective_workspace):
        relative = target.relative_to(effective_workspace).as_posix()
        return (
            FileRoot(kind="workspace", path="", agent_id=None),
            "" if relative == "." else relative,
            True,
        )
    if policy is not None and target.is_relative_to(policy.user_home):
        return FileRoot(kind="home", path=str(policy.user_home), agent_id=None), str(target), False
    return FileRoot(kind="machine", path=target.anchor or "/", agent_id=None), str(target), False


def read_host_workspace(
    workspace: Path, request: HostWorkspaceRead, *, policy: LinkedFilePolicy | None = None
) -> WorkspaceDirListing | WorkspaceFileResponse | WorkspaceFileChunk:
    effective_workspace = workspace if policy is None else policy.target(workspace, ".")
    target = _resolve_target(effective_workspace, request, policy=policy)
    root, shown_path, inside_workspace = _file_root(effective_workspace, target, policy)
    if request.mode == "list":
        try:
            resolved = target.resolve(strict=True)
        except RuntimeError as exc:
            raise ValueError("The file has an invalid symbolic link") from exc
        entries = nsmallest(
            _ENTRY_LIMIT + 1,
            _entries(resolved, shown_path, inside_workspace=inside_workspace),
            key=lambda entry: (entry.kind != "dir", entry.name.casefold(), entry.name),
        )
        if inside_workspace:
            parent = (
                ("/".join(shown_path.split("/")[:-1]) if "/" in shown_path else "")
                if shown_path
                else None
            )
        else:
            parent = None if target.parent == target else str(target.parent)
        return WorkspaceDirListing(
            path=shown_path,
            root=root,
            parent=parent,
            entries=entries[:_ENTRY_LIMIT],
            truncated=len(entries) > _ENTRY_LIMIT,
        )

    return _read_file(target, shown_path, root, request)


def _read_file(
    target: Path,
    shown_path: str,
    root: FileRoot,
    request: HostWorkspaceRead,
) -> WorkspaceFileResponse | WorkspaceFileChunk:
    name = Path(shown_path).name or target.name
    with _open_file(target) as (resolved, handle, info):
        version = _version(info)
        if request.mode == "raw":
            result = _chunk(handle, name, info, request, version)
            _assert_unchanged(resolved, version)
            return result
        content = _text(handle, info.st_size)
        _assert_unchanged(resolved, version)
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
