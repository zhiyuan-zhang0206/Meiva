import base64
import fcntl
import hashlib
import os
import stat
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Blob, Connection
from typing import Annotated, Literal
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

from base.agents.to_user.resources import open_regular_at, open_workspace_directory
from base.api_contracts.harness.values import (
    MAX_UPLOAD_BYTES,
    AttachmentId,
    AttachmentInfo,
)
from base.host.boundary.untyped import object_of
from mmhr.domain.to_user.host_workspace import passive_content_type
from mmhr.domain.upload_delivery.naming import clean_filename

# The quota on one agent's stored attachments. Constants, not settings, so no host can tune the
# limit away.
MAX_AGENT_UPLOAD_BYTES = 500 * 1024 * 1024
MAX_AGENT_UPLOAD_FILES = 1000
# The part an upload is sent in, one after another; the browser takes it from the generated
# constants. Its base64 has to fit one user call between Hosts.
# meiva:link ui/web/src/docs/frontend-data-flow/optimistic-send.md
CHUNK_BYTES = 256 << 10
CHUNK_BASE64_CHARS = (CHUNK_BYTES + 2) // 3 * 4
READ_BYTES = 3 << 20

type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type AttachmentIds = Annotated[tuple[AttachmentId, ...], Field(max_length=16)]


class _Wire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class AttachmentChunk(_Wire):
    # As long as a filesystem lets a name be; `clean_filename` shortens it to what is stored.
    name: Annotated[str, Field(min_length=1, max_length=255)]
    sha256: Digest
    size: Annotated[int, Field(gt=0, le=MAX_UPLOAD_BYTES)]
    offset: Annotated[int, Field(ge=0, le=MAX_UPLOAD_BYTES)]
    data: Annotated[str, Field(min_length=1, max_length=CHUNK_BASE64_CHARS)]


class AttachmentPart(AttachmentChunk):
    agent: UUID7
    id: AttachmentId
    mode: Literal["stage"]


class AttachmentRequest(_Wire):
    agent: UUID7
    id: AttachmentId
    mode: Literal["read", "discard"]
    offset: Annotated[int, Field(ge=0, le=MAX_UPLOAD_BYTES)] = 0


class AttachmentWindow(AttachmentInfo):
    data: str
    next_offset: int | None


class AttachmentStaged(_Wire):
    received: Annotated[int, Field(ge=0, le=MAX_UPLOAD_BYTES)]


class AttachmentDiscarded(_Wire):
    discarded: Literal[True] = True


class AttachmentConflictError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class UnavailableAttachment:
    file_id: UUID
    reason: Literal["missing", "incomplete"]
    received: int | None = None
    size: int | None = None


class AttachmentUnavailableError(LookupError):
    def __init__(self, items: tuple[UnavailableAttachment, ...]) -> None:
        super().__init__("Attachment is unavailable")
        self.items = items


type _FileRow = tuple[int, str, str, int, int, int]
_ROW: TypeAdapter[_FileRow | None] = TypeAdapter(_FileRow | None)


def _stored(conn: Connection, key: UUID) -> _FileRow | None:
    return _ROW.validate_python(
        conn.execute(
            "SELECT rowid, name, sha256, size, received, claimed "
            "FROM host_chat_attachments WHERE id = ?",
            (str(key),),
        ).fetchone(),
        strict=True,
    )


def _reserve(conn: Connection, part: AttachmentPart, name: str) -> _FileRow:
    row = _stored(conn, part.id)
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
        "INSERT INTO host_chat_attachments (id, name, sha256, size, received, data) "
        "VALUES (?, ?, ?, ?, 0, zeroblob(?))",
        (str(part.id), name, part.sha256, part.size, part.size),
    )
    row = _stored(conn, part.id)
    if row is None:
        raise RuntimeError("Attachment storage reservation did not persist")
    return row


def _digest(blob: Blob) -> str:
    blob.seek(0)
    digest = hashlib.sha256()
    while block := blob.read(READ_BYTES):
        digest.update(block)
    return digest.hexdigest()


def stage_attachment(conn: Connection, part: AttachmentPart) -> int:
    name = clean_filename(part.name)
    block = base64.b64decode(part.data, validate=True)
    end = part.offset + len(block)
    if not block or len(block) > CHUNK_BYTES or end > part.size:
        raise ValueError("Invalid attachment window")
    rowid, _, digest, size, reached, _ = _reserve(conn, part, name)
    with conn.blobopen("host_chat_attachments", "data", rowid) as blob:
        if part.offset > reached:
            raise AttachmentConflictError("Upload window does not follow received bytes")
        # A resumed upload repeats bytes already here, and need not cut them as they were cut.
        repeated = min(end, reached) - part.offset
        blob.seek(part.offset)
        if blob.read(repeated) != block[:repeated]:
            raise AttachmentConflictError("Upload window differs from received bytes")
        if end <= reached:
            return reached
        blob.write(block[repeated:])
        if end == size and _digest(blob) != digest:
            raise AttachmentConflictError("Attachment digest is incorrect")
    _ = conn.execute("UPDATE host_chat_attachments SET received = ? WHERE rowid = ?", (end, rowid))
    return end


def _ready(conn: Connection, file_id: UUID) -> _FileRow:
    row = _stored(conn, file_id)
    if row is None:
        raise AttachmentUnavailableError((UnavailableAttachment(file_id, "missing"),))
    size, received = row[3:5]
    if received != size:
        raise AttachmentUnavailableError(
            (UnavailableAttachment(file_id, "incomplete", received=received, size=size),)
        )
    return row


def read_attachment_with_digest(
    conn: Connection, request: AttachmentRequest
) -> tuple[AttachmentWindow, str]:
    rowid, name, digest, size, _, _ = _ready(conn, request.id)
    if request.offset > size:
        raise ValueError("Attachment window exceeds the file size")
    with conn.blobopen("host_chat_attachments", "data", rowid, readonly=True) as blob:
        blob.seek(request.offset)
        data = blob.read(READ_BYTES)
    end = request.offset + len(data)
    window = AttachmentWindow(
        id=request.id,
        name=name,
        size=size,
        content_type=passive_content_type(name),
        data=base64.b64encode(data).decode(),
        next_offset=end if end < size else None,
    )
    return window, digest


def read_attachment(conn: Connection, request: AttachmentRequest) -> AttachmentWindow:
    window, _ = read_attachment_with_digest(conn, request)
    return window


def discard_attachment(conn: Connection, file_id: UUID) -> None:
    row = _stored(conn, file_id)
    if row is None or row[5]:
        return
    _ = conn.execute("DELETE FROM host_chat_attachments WHERE rowid = ? AND claimed = 0", (row[0],))


@dataclass(frozen=True, slots=True)
class StoredFile:
    """A fully received attachment."""

    id: UUID
    name: str
    sha256: str
    size: int


def attachment_info(file: StoredFile) -> AttachmentInfo:
    return AttachmentInfo(
        id=file.id, name=file.name, size=file.size, content_type=passive_content_type(file.name)
    )


def stored_file(conn: Connection, file_id: UUID) -> StoredFile:
    _, name, digest, size, _, _ = _ready(conn, file_id)
    return StoredFile(file_id, name, digest, size)


def read_stored(conn: Connection, file: StoredFile, offset: int) -> bytes:
    """The next bytes of `file`, at most `READ_BYTES`; none at its end."""
    rowid = _unchanged(conn, file)
    with conn.blobopen("host_chat_attachments", "data", rowid, readonly=True) as blob:
        blob.seek(offset)
        return blob.read(READ_BYTES)


def _unchanged(conn: Connection, file: StoredFile) -> int:
    if stored_file(conn, file.id) != file:
        raise AttachmentConflictError("The attachment was replaced while it was sent")
    return _ready(conn, file.id)[0]


@contextmanager
def _child_directory(directory: int, name: str) -> Generator[int]:
    with suppress(FileExistsError):
        os.mkdir(name, mode=0o700, dir_fd=directory)
    # Also when it was there: the attempt that made it may have ended before this.
    os.fsync(directory)
    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
    try:
        yield child
    finally:
        os.close(child)


def _same_file(directory: int, name: str, size: int, expected: str) -> bool:
    try:
        found = open_regular_at(directory, name)
    except FileNotFoundError:
        return False
    with found as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size:
            raise AttachmentConflictError("Workspace upload name is occupied")
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise AttachmentConflictError("Workspace upload content changed")
    return True


_TEMP_PREFIX = ".meiva-upload-"
_TEMP_NAME = f"{_TEMP_PREFIX}0"


def _drop_leftovers(directory: int) -> None:
    """Remove what killed attempts left under a temporary name: a part of the file, or a second
    name of the finished one. The caller holds the lock of the directory, so no running attempt
    owns such a name."""
    with os.scandir(directory) as entries:
        leftovers = [entry.name for entry in entries if entry.name.startswith(_TEMP_PREFIX)]
    for name in leftovers:
        os.unlink(name, dir_fd=directory)


def _copy_to(directory: int, file: StoredFile, read: Callable[[StoredFile, int], bytes]) -> None:
    _drop_leftovers(directory)
    if _same_file(directory, file.name, file.size, file.sha256):
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    handle = os.open(_TEMP_NAME, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(handle, "wb") as stream:
            while data := read(file, stream.tell()):
                _ = stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(
            _TEMP_NAME,
            file.name,
            src_dir_fd=directory,
            dst_dir_fd=directory,
            follow_symlinks=False,
        )
    finally:
        os.unlink(_TEMP_NAME, dir_fd=directory)


# meiva:note
# The files are on disk before the message that names them is committed, so a message never names a
# file that a crash can still lose. A crash between the two leaves files without a message: sending
# again finds them complete and commits, and without that nothing names them. `read` takes the lock
# of the database for one block at a time, never while a file is written. Two attempts to send the
# same file go one after the other; the lock of a killed one ends with it.
def copy_to_workspace(
    workspace: Path, files: Sequence[StoredFile], read: Callable[[StoredFile, int], bytes]
) -> None:
    with open_workspace_directory(workspace) as root, _child_directory(root, "uploads") as uploads:
        for file in files:
            with _child_directory(uploads, str(file.id)) as directory:
                fcntl.flock(directory, fcntl.LOCK_EX)
                _copy_to(directory, file, read)
                os.fsync(directory)


def read_claimed_attachment(conn: Connection, info: AttachmentInfo) -> bytes:
    row, file = _ready(conn, info.id), stored_file(conn, info.id)
    if not row[5] or attachment_info(file) != info:
        raise AttachmentConflictError("The attachment no longer matches the accepted input")
    with conn.blobopen("host_chat_attachments", "data", row[0], readonly=True) as blob:
        data = blob.read(info.size)
    if hashlib.sha256(data).hexdigest() != file.sha256:
        raise AttachmentConflictError("The accepted attachment failed its stored digest")
    return data


def attachment_path(file: AttachmentInfo) -> str:
    return f"uploads/{file.id}/{file.name}"


def claim_chat_attachments(conn: Connection, files: Sequence[StoredFile]) -> None:
    """Keep these files for the message this transaction accepts."""
    for file in files:
        rowid = _unchanged(conn, file)
        _ = conn.execute("UPDATE host_chat_attachments SET claimed = 1 WHERE rowid = ?", (rowid,))


_JSON: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_JSON_VALUE: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)
_ATTACHMENTS: TypeAdapter[list[AttachmentInfo]] = TypeAdapter(list[AttachmentInfo])


def inbound_attachments(payload_json: str | None) -> list[AttachmentInfo]:
    if payload_json is None:
        return []
    payload = _JSON.validate_json(payload_json)
    return _ATTACHMENTS.validate_json(_JSON_VALUE.dump_json(payload.get("attachments", [])))


def attachment_notice(files: Sequence[AttachmentInfo]) -> str | None:
    if not files:
        return None
    listing = "\n".join(f"- {attachment_path(file)}" for file in files)
    return f"Files attached to the user's message (relative to this workspace):\n{listing}"
