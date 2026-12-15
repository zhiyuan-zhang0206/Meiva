import hashlib
from datetime import UTC, datetime
from pathlib import Path

from base.agents.to_user.limits import ToUserLimits
from base.agents.to_user.models import (
    DOCUMENT_FILENAME,
    ONGOING_FILENAME,
    OngoingDocument,
    ToUserDocument,
    WorkspaceDocumentKind,
)
from base.agents.to_user.resources import (
    open_workspace_directory,
    read_regular_at,
    read_regular_file,
    resolve_file,
    resource_descriptions,
)


def read_document(
    workspace: Path, *, limits: ToUserLimits, files: list[str] | None = None
) -> ToUserDocument:

    if workspace.is_symlink():
        raise ValueError("To user workspace must not be a symlink")
    path = resolve_file(workspace, files, limits=limits) if files else workspace / DOCUMENT_FILENAME
    if path.suffix.lower() not in (".md", ".markdown"):
        raise ValueError("To user documents must be Markdown")
    empty = ToUserDocument(
        content=None,
        version=None,
        modified_at=None,
        legacy_html=not files and (workspace / "to_user.html").is_file(),
    )
    try:
        raw, info = read_regular_file(path, limits.document_bytes)
    except FileNotFoundError:
        if files:
            raise
        return empty
    content = raw.decode("utf-8")
    if not content.strip():
        return empty
    resources = resource_descriptions(path, content, workspace=workspace, limits=limits)
    revision = hashlib.sha256(raw)
    for href, resource in sorted(resources.items()):
        revision.update(f"\n{href}:{resource.version}".encode())
    return ToUserDocument(
        content=content,
        version=revision.hexdigest(),
        modified_at=datetime.fromtimestamp(info.st_mtime, UTC),
        resources=resources,
    )


def read_ongoing(workspace: Path, *, limits: ToUserLimits) -> OngoingDocument:
    try:
        raw, info = read_regular_file(workspace / ONGOING_FILENAME, limits.document_bytes)
    except FileNotFoundError:
        return OngoingDocument(content=None, version=None, modified_at=None)
    content = raw.decode("utf-8")
    return OngoingDocument(
        content=content if content.strip() else None,
        version=hashlib.sha256(raw).hexdigest(),
        modified_at=datetime.fromtimestamp(info.st_mtime, UTC),
    )


def ensure_document(workspace: Path) -> None:
    path = workspace / DOCUMENT_FILENAME
    if not path.exists():
        path.touch()


def read_workspace_document(
    workspace: Path, kind: WorkspaceDocumentKind, *, max_bytes: int
) -> tuple[str | None, datetime | None]:
    match kind:
        case "to-user":
            name = DOCUMENT_FILENAME
        case "ongoing":
            name = ONGOING_FILENAME
    with open_workspace_directory(workspace) as directory:
        try:
            content, info = read_regular_at(directory, name, max_bytes, single_link=True)
        except FileNotFoundError:
            return None, None
    return content.decode("utf-8"), datetime.fromtimestamp(info.st_mtime, UTC)
