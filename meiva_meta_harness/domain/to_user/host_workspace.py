import hashlib
import mimetypes
import os
import posixpath
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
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
from base.api_contracts.harness.arp.commands import (
    AUDIO_MIME_TYPES,
    FILE_MIME_TYPES,
    IMAGE_MIME_TYPES,
    VIDEO_MIME_TYPES,
)
from meiva_meta_harness.domain.to_user.file_hold import FileHold
from meiva_meta_harness.domain.to_user.host_links import (
    LinkedFilePolicy,
    written_path,
)

_TEXT_LIMIT = 1 << 20
_ENTRY_LIMIT = 200
_MIME_ALIASES = {
    "audio/x-wav": "audio/wav",
    "audio/x-flac": "audio/flac",
    "audio/x-aac": "audio/aac",
    "audio/mp4a-latm": "audio/mp4",
    "audio/x-m4a": "audio/mp4",
}
_EXT_MIME_FALLBACK = {
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".mov": "video/quicktime",
    ".ogg": "audio/ogg",
}
_MIME = (IMAGE_MIME_TYPES | AUDIO_MIME_TYPES | VIDEO_MIME_TYPES | FILE_MIME_TYPES) - {"audio/x-m4a"}


class WorkspaceFileChangedError(ValueError):
    pass


class WorkspaceDirectoryError(ValueError):
    pass


class HostFileTarget(BaseModel):
    """The one file a request names, as the link that led to it wrote it."""

    model_config = ConfigDict(strict=True, extra="forbid")
    path: Annotated[str, Field(max_length=2048)] = ""
    source_item_id: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    via: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=2048)]], Field(max_length=8)
    ] = Field(default_factory=list)


class HostWorkspaceRead(HostFileTarget):
    agent: UUID7
    mode: Literal["list", "content"]


class FileMediaQuery(HostFileTarget):
    """A file's bytes, with the HTTP conditions the browser sent."""

    range: str | None = None
    if_range: str | None = None
    if_none_match: str | None = None
    # Saved rather than shown: the browser never renders the answer in place of the page.
    download: bool = False
    # The gateway sends "" to bind the entry, then the canonical directory returned
    # by the owner. With a bound root, path is a literal relative resource name.
    site_root: str | None = None


class HostFileMediaRead(FileMediaQuery):
    agent: UUID7


def passive_content_type(
    name: str,
    *,
    guess_type: Callable[[str], tuple[str | None, str | None]] = mimetypes.guess_type,
) -> str:
    mime, compression = guess_type(name)
    if compression is not None:
        # `mime` is the type of what is inside, not of these bytes.
        return "application/octet-stream"
    if mime is None:
        mime = _EXT_MIME_FALLBACK.get(Path(name).suffix.lower())
    canonical = _MIME_ALIASES.get(mime, mime) if mime is not None else None
    return canonical if canonical in _MIME else "application/octet-stream"


def _modified(info: os.stat_result) -> datetime:
    return datetime.fromtimestamp(info.st_mtime, UTC)


def _workspace_path(relative: str) -> str:
    """A path in the workspace as a link has to write it: `~` alone would name the account home."""
    return f"./{relative}" if relative.startswith("~") else relative


def _entries(
    directory: Path, shown_path: str, *, inside_workspace: bool
) -> Iterator[WorkspaceDirEntry]:
    with os.scandir(directory) as entries:
        for entry in entries:
            if inside_workspace:
                entry_path = (
                    f"{shown_path}/{entry.name}" if shown_path else _workspace_path(entry.name)
                )
            else:
                entry_path = str(directory / entry.name)
            try:
                info = entry.stat(follow_symlinks=True)
                # Linux allows a name that is not text. No answer and no link can carry it.
                _ = entry_path.encode()
            except (OSError, UnicodeEncodeError):
                continue
            if stat.S_ISDIR(info.st_mode):
                kind, size = "dir", None
            elif stat.S_ISREG(info.st_mode):
                kind, size = "file", info.st_size
            else:
                continue
            yield WorkspaceDirEntry(
                name=entry.name,
                path=entry_path,
                kind=kind,
                size=size,
                modified_at=_modified(info),
            )


def _canonical(target: Path) -> Path:
    try:
        return target.resolve(strict=True)
    except RuntimeError as exc:
        raise ValueError("The file has an invalid symbolic link") from exc


def _open_regular(
    target: Path, file: FileHold, *, root: Path | None = None
) -> tuple[Path, os.stat_result]:
    resolved = _canonical(target)
    if root is not None and not resolved.is_relative_to(root):
        raise PermissionError("The file is outside this site")
    info = file.open(resolved, confined=root is not None)
    if stat.S_ISDIR(info.st_mode):
        raise WorkspaceDirectoryError("Directories cannot be opened as a file")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Only regular files can be opened")
    return resolved, info


def file_version(info: os.stat_result) -> str:
    return hashlib.sha256(
        f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}".encode()
    ).hexdigest()


def _assert_unchanged(resolved: Path, version: str) -> None:
    try:
        current = resolved.stat()
    except FileNotFoundError as exc:
        raise WorkspaceFileChangedError("The workspace entry changed during the read") from exc
    if not stat.S_ISREG(current.st_mode) or file_version(current) != version:
        raise WorkspaceFileChangedError("The workspace entry changed during the read")


def _text(file: FileHold, size: int) -> str | None:
    if size > _TEXT_LIMIT:
        return None
    data, _ = file.read(size, 0)
    try:
        return None if b"\x00" in data else data.decode()
    except UnicodeDecodeError:
        return None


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
    request: HostFileTarget,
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
            "" if relative == "." else _workspace_path(relative),
            True,
        )
    if policy is not None and target.is_relative_to(policy.user_home):
        return FileRoot(kind="home", path=str(policy.user_home), agent_id=None), str(target), False
    return FileRoot(kind="machine", path=target.anchor or "/", agent_id=None), str(target), False


def read_host_workspace(
    workspace: Path, request: HostWorkspaceRead, *, policy: LinkedFilePolicy | None = None
) -> WorkspaceDirListing | WorkspaceFileResponse:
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
            above = shown_path.rpartition("/")[0]
            parent = (above if above != "." else "") if shown_path else None
        else:
            parent = None if target.parent == target else str(target.parent)
        return WorkspaceDirListing(
            path=shown_path,
            root=root,
            parent=parent,
            entries=entries[:_ENTRY_LIMIT],
            truncated=len(entries) > _ENTRY_LIMIT,
        )

    return _read_file(target, shown_path, root)


def _read_file(target: Path, shown_path: str, root: FileRoot) -> WorkspaceFileResponse:
    name = Path(shown_path).name or target.name
    with FileHold() as file:
        resolved, info = _open_regular(target, file)
        version = file_version(info)
        content = _text(file, info.st_size)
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


def resolve_host_file_path(
    workspace: Path,
    href: str,
    *,
    policy: LinkedFilePolicy | None = None,
) -> Path:
    """Resolve a Markdown/UI local file reference with the exact workspace link policy."""
    effective_workspace = workspace if policy is None else policy.target(workspace, ".")
    return _resolve_href(effective_workspace, href, policy=policy, document=None)


def watched_path(
    workspace: Path, request: HostFileTarget, *, policy: LinkedFilePolicy | None = None
) -> Path | None:
    """The real path whose changes show in what reading `request` returns, also while the file
    is not there; None for one that cannot be read."""
    try:
        effective_workspace = workspace if policy is None else policy.target(workspace, ".")
        target = _resolve_target(effective_workspace, request, policy=policy)
        try:
            with FileHold() as file:
                return _open_regular(target, file)[0]
        except FileNotFoundError:
            return target.resolve()
    except (OSError, ValueError, RuntimeError):
        return None


@dataclass(frozen=True, slots=True)
class OpenedFile:
    """An open regular file, in the hold of whoever asked for it."""

    file: FileHold
    path: str
    size: int
    version: str
    site_root: Path | None = None

    @property
    def name(self) -> str:
        return Path(self.path).name


def open_host_file(
    workspace: Path,
    request: HostFileTarget,
    file: FileHold,
    *,
    policy: LinkedFilePolicy | None = None,
) -> OpenedFile:
    bound = request.site_root if isinstance(request, FileMediaQuery) else None
    root = None
    if bound:
        # A directory alias may have changed since issuance. Never resolve the
        # bound root again or replay the original link chain for a resource.
        root = Path(bound)
        shown_path = request.path
        target = root / shown_path
    else:
        effective_workspace = workspace if policy is None else policy.target(workspace, ".")
        target = _resolve_target(effective_workspace, request, policy=policy)
        _, shown_path, inside = _file_root(effective_workspace, target, policy)
        if bound == "":
            root = _canonical(effective_workspace if inside else target.parent)
            if not inside:
                shown_path = str(root / target.name)
    _, info = _open_regular(target, file, root=root)
    return OpenedFile(file, shown_path, info.st_size, file_version(info), root)
