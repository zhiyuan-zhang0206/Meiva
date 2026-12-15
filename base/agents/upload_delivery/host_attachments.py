import base64
import hashlib
import os
import stat
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from sqlite3 import Blob, Connection
from typing import Annotated, Literal
from uuid import UUID

from pydantic import UUID4, UUID7, BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

from base.agents.to_user.host_workspace import passive_content_type
from base.agents.to_user.resources import open_workspace_directory
from base.agents.upload_delivery.naming import clean_filename
from base.agents.upload_delivery.paths import (
    MAX_AGENT_UPLOAD_BYTES,
    MAX_AGENT_UPLOAD_FILES,
    MAX_UPLOAD_BYTES,
)
from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of

CHUNK_BYTES = 24 << 10
READ_BYTES = 3 << 20
WORKSPACE_REPLY_INSTRUCTION = (
    "To share an existing workspace file in your Chat reply, use a Markdown link such as "
    "[Report](./report.md) or an image such as ![Plot](./plot.png). "
    "Use paths relative to your workspace. Never include its absolute host path."
)
type AttachmentId = UUID4
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type AttachmentIds = Annotated[tuple[AttachmentId, ...], Field(max_length=16)]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_chat_attachments (
    generation INTEGER NOT NULL CHECK (generation >= 0),
    id TEXT NOT NULL,
    name TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size > 0),
    received INTEGER NOT NULL CHECK (received >= 0 AND received <= size),
    data BLOB NOT NULL,
    claimed INTEGER NOT NULL DEFAULT 0 CHECK (claimed IN (0, 1)),
    UNIQUE (generation, id)
) STRICT
"""


class _Wire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class AttachmentChunk(_Wire):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    sha256: Digest
    size: Annotated[int, Field(gt=0, le=MAX_UPLOAD_BYTES)]
    offset: Annotated[int, Field(ge=0, le=MAX_UPLOAD_BYTES)]
    data: Annotated[str, Field(min_length=1, max_length=CHUNK_BYTES * 4 // 3)]


class AttachmentPart(AttachmentChunk):
    agent: UUID7
    id: AttachmentId
    mode: Literal["stage"]


class AttachmentRequest(_Wire):
    agent: UUID7
    id: AttachmentId
    mode: Literal["read", "discard"]
    offset: Annotated[int, Field(ge=0, le=MAX_UPLOAD_BYTES)] = 0


class AttachmentInfo(_Wire):
    id: AttachmentId
    name: Annotated[str, Field(pattern=r"^[^/\\\x00-\x1f]+$")]
    size: Annotated[int, Field(gt=0, le=MAX_UPLOAD_BYTES)]
    content_type: str


class AttachmentWindow(AttachmentInfo):
    data: str
    next_offset: int | None


class AttachmentConflictError(ValueError):
    pass


type _FileRow = tuple[int, str, str, int, int, int]
_ROW: TypeAdapter[_FileRow | None] = TypeAdapter(_FileRow | None)


def _stored(conn: Connection, generation: int, key: UUID) -> _FileRow | None:
    table = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'host_chat_attachments' AND type = 'table'"
        ).fetchone
    )
    if table is None:
        return None
    return _ROW.validate_python(
        conn.execute(
            "SELECT rowid, name, sha256, size, received, claimed "
            "FROM host_chat_attachments WHERE generation = ? AND id = ?",
            (generation, str(key)),
        ).fetchone(),
        strict=True,
    )


def _reserve(conn: Connection, generation: int, part: AttachmentPart, name: str) -> _FileRow:
    row = _stored(conn, generation, part.id)
    if row is not None:
        if row[1:4] != (name, part.sha256, part.size):
            raise AttachmentConflictError("Attachment ID names different bytes")
        return row
    if part.offset != 0:
        raise AttachmentConflictError("Upload must begin at zero")
    totals = object_of(
        conn.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM host_chat_attachments").fetchone
    )
    match totals:
        case (int() as count, int() as size) if (
            count < MAX_AGENT_UPLOAD_FILES and size + part.size <= MAX_AGENT_UPLOAD_BYTES
        ):
            pass
        case _:
            raise ValueError("Workspace upload quota exceeded")
    _ = conn.execute(
        "INSERT INTO host_chat_attachments (generation, id, name, sha256, size, received, data) "
        "VALUES (?, ?, ?, ?, ?, 0, zeroblob(?))",
        (generation, str(part.id), name, part.sha256, part.size, part.size),
    )
    row = _stored(conn, generation, part.id)
    if row is None:
        raise RuntimeError("Attachment storage reservation did not persist")
    return row


def _digest(blob: Blob) -> str:
    blob.seek(0)
    digest = hashlib.sha256()
    while block := blob.read(READ_BYTES):
        digest.update(block)
    return digest.hexdigest()


def stage_attachment(conn: Connection, generation: int, part: AttachmentPart) -> int:
    if not part.name.isprintable():
        raise ValueError("Invalid attachment name")
    name = clean_filename(part.name)
    block = base64.b64decode(part.data, validate=True)
    end = part.offset + len(block)
    if not block or len(block) > CHUNK_BYTES or end > part.size:
        raise ValueError("Invalid attachment window")
    _ = migrate_agent_db(conn)
    _ = conn.execute(_SCHEMA)
    rowid, _, digest, size, reached, _ = _reserve(conn, generation, part, name)
    with conn.blobopen("host_chat_attachments", "data", rowid) as blob:
        blob.seek(part.offset)
        if part.offset < reached:
            if end > reached or blob.read(len(block)) != block:
                raise AttachmentConflictError("Upload window differs from received bytes")
            return reached
        if part.offset != reached:
            raise AttachmentConflictError("Upload window does not follow received bytes")
        blob.write(block)
        if end == size and _digest(blob) != digest:
            raise AttachmentConflictError("Attachment digest is incorrect")
    _ = conn.execute("UPDATE host_chat_attachments SET received = ? WHERE rowid = ?", (end, rowid))
    return end


def _ready(conn: Connection, generation: int, file_id: UUID) -> _FileRow:
    row = _stored(conn, generation, file_id)
    if row is None or row[3] != row[4]:
        raise LookupError("Attachment is unavailable")
    return row


def read_attachment(
    conn: Connection, generation: int, request: AttachmentRequest
) -> AttachmentWindow:
    rowid, name, _, size, _, _ = _ready(conn, generation, request.id)
    if request.offset > size:
        raise ValueError("Attachment window exceeds the file size")
    with conn.blobopen("host_chat_attachments", "data", rowid, readonly=True) as blob:
        blob.seek(request.offset)
        data = blob.read(READ_BYTES)
    end = request.offset + len(data)
    return AttachmentWindow(
        id=request.id,
        name=name,
        size=size,
        content_type=passive_content_type(name),
        data=base64.b64encode(data).decode(),
        next_offset=end if end < size else None,
    )


def discard_attachment(conn: Connection, generation: int, file_id: UUID) -> None:
    row = _stored(conn, generation, file_id)
    if row is None or row[5]:
        return
    _ = conn.execute("DELETE FROM host_chat_attachments WHERE rowid = ? AND claimed = 0", (row[0],))


def _info(file_id: UUID, row: _FileRow) -> AttachmentInfo:
    return AttachmentInfo(
        id=file_id, name=row[1], size=row[3], content_type=passive_content_type(row[1])
    )


def chat_attachment_info(
    conn: Connection, generation: int, ids: AttachmentIds
) -> list[AttachmentInfo]:
    return [_info(file_id, _ready(conn, generation, file_id)) for file_id in ids]


@contextmanager
def _child_directory(directory: int, name: str) -> Generator[int]:
    with suppress(FileExistsError):
        os.mkdir(name, mode=0o700, dir_fd=directory)
    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
    try:
        yield child
    finally:
        os.close(child)


def _same_file(directory: int, name: str, size: int, expected: str) -> bool:
    try:
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return False
    with os.fdopen(handle, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size:
            raise AttachmentConflictError("Workspace upload name is occupied")
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise AttachmentConflictError("Workspace upload content changed")
    return True


def _private_temp(directory: int) -> tuple[str, int]:
    for slot in range(32):
        name = f".meiva-upload-{slot}"
        try:
            fd = os.open(
                name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
            )
        except FileExistsError:
            continue
        return name, fd
    raise AttachmentConflictError("No private assembly slot is available for this upload")


def _copy_to_workspace(directory: int, row: _FileRow, blob: Blob) -> None:
    _, name, digest, size, _, _ = row
    if _same_file(directory, name, size, digest):
        return
    temp, handle = _private_temp(directory)
    try:
        with os.fdopen(handle, "wb") as stream:
            while data := blob.read(READ_BYTES):
                _ = stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    finally:
        os.unlink(temp, dir_fd=directory)
    os.fsync(directory)


def read_claimed_attachment(conn: Connection, generation: int, info: AttachmentInfo) -> bytes:
    row = _ready(conn, generation, info.id)
    if not row[5] or _info(info.id, row) != info:
        raise AttachmentConflictError("The attachment no longer matches the accepted input")
    with conn.blobopen("host_chat_attachments", "data", row[0], readonly=True) as blob:
        data = blob.read(info.size)
    if hashlib.sha256(data).hexdigest() != row[2]:
        raise AttachmentConflictError("The accepted attachment failed its stored digest")
    return data


def attachment_path(file: AttachmentInfo) -> str:
    return f"uploads/{file.id}/{file.name}"


def commit_chat_attachments(
    conn: Connection, generation: int, workspace: Path, ids: AttachmentIds
) -> None:
    files = [(file_id, _ready(conn, generation, file_id)) for file_id in ids]
    with open_workspace_directory(workspace) as root, _child_directory(root, "uploads") as uploads:
        for file_id, row in files:
            with (
                _child_directory(uploads, str(file_id)) as directory,
                conn.blobopen("host_chat_attachments", "data", row[0], readonly=True) as blob,
            ):
                _copy_to_workspace(directory, row, blob)
            _ = conn.execute(
                "UPDATE host_chat_attachments SET claimed = 1 WHERE rowid = ?", (row[0],)
            )


_JSON: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_JSON_VALUE: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)
_ATTACHMENTS: TypeAdapter[list[AttachmentInfo]] = TypeAdapter(list[AttachmentInfo])


def inbound_attachments(payload_json: str | None) -> list[AttachmentInfo]:
    if payload_json is None:
        return []
    payload = _JSON.validate_json(payload_json)
    return _ATTACHMENTS.validate_json(_JSON_VALUE.dump_json(payload.get("attachments", [])))


def with_attachment_note(content: str, payload_json: str | None) -> str:
    files = inbound_attachments(payload_json)
    if not files:
        return content
    listing = "\n".join(f"- {attachment_path(file)}" for file in files)
    return f"Files attached to the user's message (relative to this workspace):\n{listing}\n\n{content}"
