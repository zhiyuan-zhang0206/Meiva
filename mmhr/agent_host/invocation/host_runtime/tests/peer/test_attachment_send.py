"""A message with files: what is on disk and in the database when a step fails."""

import base64
import fcntl
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from sqlite3 import IntegrityError
from threading import Lock
from uuid import UUID

import pytest

from base.host.boundary.untyped import object_of
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.user_views.user_attachments import (
    AttachedReceipt,
    UserAttachments,
)
from mmhr.domain.inbox.host_write import OriginPrincipal
from mmhr.domain.peer_contract.tests.ids import AGENT
from mmhr.domain.upload_delivery.host_attachments import (
    CHUNK_BYTES,
    READ_BYTES,
    AttachmentConflictError,
    AttachmentPart,
    AttachmentUnavailableError,
    UnavailableAttachment,
    discard_attachment,
    read_stored,
    stage_attachment,
    stored_file,
)

from ..host_fixture import fixture_host

_FILE = UUID("0190a000-0000-4000-9000-00000000f007")
_DATA = b"an attached file" * (READ_BYTES // 16) + b"and its last block"


def _stage(writes: HostLocalWrites, data: bytes = _DATA) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for offset in range(0, len(data), CHUNK_BYTES):
            part = AttachmentPart(
                agent=AGENT,
                id=_FILE,
                mode="stage",
                name="notes.txt",
                sha256=sha256(data).hexdigest(),
                size=len(data),
                offset=offset,
                data=base64.b64encode(data[offset : offset + CHUNK_BYTES]).decode(),
            )
            _ = stage_attachment(conn, part)


async def _send(
    writes: HostLocalWrites, workspace: Path, ids: tuple[UUID, ...] = (_FILE,)
) -> AttachedReceipt:
    async def no_quote(_quote: object) -> bool:
        return False

    sender = UserAttachments(writes, OriginPrincipal("user"), AGENT, workspace)
    body = {
        "agent": str(AGENT),
        "mode": "send",
        "content": "Read it",
        "operation_key": "send",
        "attachment_ids": [str(file_id) for file_id in ids],
    }
    sent = await sender.apply(json.dumps(body).encode(), check_quote=no_quote)
    assert isinstance(sent, AttachedReceipt)
    return sent


def _accepted(writes: HostLocalWrites) -> object:
    """How many messages the Agent has, and how many files they keep."""
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return object_of(
            conn.execute(
                "SELECT (SELECT COUNT(*) FROM host_inbox), "
                "(SELECT SUM(claimed) FROM host_chat_attachments)"
            ).fetchone
        )


def _host(tmp_path: Path) -> tuple[HostLocalWrites, Path, Path]:
    writes, workspace = fixture_host(tmp_path), tmp_path.resolve() / "workspace"
    workspace.mkdir()
    _stage(writes)
    return writes, workspace, workspace / "uploads" / str(_FILE)


@dataclass
class _WatchedGate:
    """The Host's `commit_gate`; it compares the workspace before and after each hold."""

    workspace: Path
    lock: Lock = field(default_factory=Lock)
    seen: list[dict[str, int]] = field(default_factory=list[dict[str, int]])
    changed: bool = False

    def _files(self) -> dict[str, int]:
        found = (path for path in self.workspace.rglob("*") if path.is_file())
        return {path.name: path.stat().st_size for path in found}

    def __enter__(self) -> None:
        _ = self.lock.acquire()
        self.seen.append(self._files())

    def __exit__(self, *_error: object) -> None:
        self.changed |= self.seen[-1] != self._files()
        self.lock.release()


def test_a_resumed_upload_continues_although_it_cuts_the_file_elsewhere(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)

    def stage(data: bytes) -> int:
        part = AttachmentPart(
            agent=AGENT,
            id=_FILE,
            mode="stage",
            name="notes.txt",
            sha256=sha256(_DATA).hexdigest(),
            size=len(_DATA),
            offset=0,
            data=base64.b64encode(data).decode(),
        )
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            return stage_attachment(conn, part)

    assert stage(_DATA[:1000]) == 1000
    with pytest.raises(AttachmentConflictError, match="differs"):
        _ = stage(b"x" * CHUNK_BYTES)
    assert stage(_DATA[:CHUNK_BYTES]) == CHUNK_BYTES


async def test_send_reports_every_missing_or_incomplete_attachment(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    missing = UUID("0190a000-0000-4000-9000-00000000f008")
    part = AttachmentPart(
        agent=AGENT,
        id=_FILE,
        mode="stage",
        name="notes.txt",
        sha256=sha256(b"abc").hexdigest(),
        size=3,
        offset=0,
        data=base64.b64encode(b"a").decode(),
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        assert stage_attachment(conn, part) == 1

    with pytest.raises(AttachmentUnavailableError, match="Attachment is unavailable") as error:
        _ = await _send(writes, tmp_path, (missing, _FILE))

    assert isinstance(error.value, LookupError)
    assert error.value.items == (
        UnavailableAttachment(missing, "missing"),
        UnavailableAttachment(_FILE, "incomplete", received=1, size=3),
    )
    assert _accepted(writes) == (0, 0)
    assert not (tmp_path / "uploads").exists()


async def test_no_file_is_written_while_other_database_reads_wait(tmp_path: Path) -> None:
    writes, workspace, directory = _host(tmp_path)
    gate = _WatchedGate(workspace)
    writes = replace(writes, node=replace(writes.node, commit_gate=gate))
    assert (await _send(writes, workspace)).result.inserted
    assert not gate.changed
    assert {".meiva-upload-0": READ_BYTES} in gate.seen, "the gate is free between two blocks"
    assert (directory / "notes.txt").read_bytes() == _DATA
    assert gate.seen[-1] == {"notes.txt": len(_DATA)}, "the file is there before the message is"
    assert _accepted(writes) == (1, 1)


async def test_a_message_that_was_not_accepted_leaves_files_that_the_next_try_uses(
    tmp_path: Path,
) -> None:
    writes, workspace, directory = _host(tmp_path)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            "CREATE TRIGGER refused BEFORE UPDATE OF claimed ON host_chat_attachments "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
    with pytest.raises(IntegrityError, match="refused"):
        _ = await _send(writes, workspace)
    assert _accepted(writes) == (0, 0)
    left = (directory / "notes.txt").stat()
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("DROP TRIGGER refused")
    assert (await _send(writes, workspace)).result.inserted
    assert _accepted(writes) == (1, 1)
    assert os.path.samestat((directory / "notes.txt").stat(), left)


async def test_no_message_is_accepted_without_its_files(tmp_path: Path) -> None:
    writes, workspace, directory = _host(tmp_path)
    _ = (workspace / "uploads").write_text("in the way")
    with pytest.raises(OSError):
        _ = await _send(writes, workspace)
    assert _accepted(writes) == (0, 0)
    (workspace / "uploads").unlink()
    assert (await _send(writes, workspace)).result.inserted
    assert _accepted(writes) == (1, 1)
    assert (directory / "notes.txt").read_bytes() == _DATA


def _killed_while_writing(directory: Path) -> None:
    for number in range(32):
        _ = (directory / f".meiva-upload-{number}").write_bytes(_DATA[:7])


def _killed_before_the_second_name_went(directory: Path) -> None:
    _ = (directory / "notes.txt").write_bytes(_DATA)
    os.link(directory / "notes.txt", directory / ".meiva-upload-0")


@pytest.mark.parametrize("leave", [_killed_while_writing, _killed_before_the_second_name_went])
async def test_a_copy_that_was_killed_does_not_stop_the_next_one(
    tmp_path: Path, leave: Callable[[Path], None]
) -> None:
    writes, workspace, directory = _host(tmp_path)
    directory.mkdir(parents=True)
    leave(directory)
    assert (await _send(writes, workspace)).result.inserted
    placed = directory / "notes.txt"
    assert placed.read_bytes() == _DATA and placed.stat().st_nlink == 1
    assert list(directory.iterdir()) == [placed]


def _open_handles(root: Path) -> int:
    """Count open FDs referencing paths under `root` to ignore unrelated process activity."""
    prefix = f"{root.resolve()}{os.sep}"
    proc_fd = Path("/proc/self/fd")
    if proc_fd.is_dir():
        count = 0
        for entry in proc_fd.iterdir():
            try:
                target = str(entry.readlink())
            except OSError:
                continue
            if target.startswith(prefix):
                count += 1
        return count
    f_getpath = getattr(fcntl, "F_GETPATH", None)
    if not isinstance(f_getpath, int):
        raise TypeError("platform exposes no open-FD path inspection")
    count = 0
    for entry in Path("/dev/fd").iterdir():
        try:
            raw = fcntl.fcntl(int(entry.name), f_getpath, bytes(1024))
        except (OSError, ValueError):
            continue
        target = raw.split(b"\0", 1)[0].decode("utf-8", errors="surrogateescape")
        if target.startswith(prefix):
            count += 1
    return count


async def test_a_directory_with_the_name_of_the_file_leaves_no_open_handle(tmp_path: Path) -> None:
    writes, workspace, directory = _host(tmp_path)
    (directory / "notes.txt").mkdir(parents=True)
    with pytest.raises(IsADirectoryError):
        _ = await _send(writes, workspace)
    before = _open_handles(tmp_path)
    for _ in range(10):
        with pytest.raises(IsADirectoryError):
            _ = await _send(writes, workspace)
    assert _open_handles(tmp_path) == before
    assert _accepted(writes) == (0, 0)


async def test_a_repeated_send_leaves_the_file_as_the_agent_has_it(tmp_path: Path) -> None:
    writes, workspace, directory = _host(tmp_path)
    first = await _send(writes, workspace)
    _ = (directory / "notes.txt").write_text("the Agent's edit")
    again = await _send(writes, workspace)
    assert again.result.receipt == first.result.receipt and not again.result.inserted
    assert (directory / "notes.txt").read_text() == "the Agent's edit"


def test_a_file_replaced_during_the_copy_is_not_read(tmp_path: Path) -> None:
    writes, _, _ = _host(tmp_path)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        file = stored_file(conn, _FILE)
        discard_attachment(conn, _FILE)
    _stage(writes, b"other bytes")
    with (
        writes.local_turn_transaction(AGENT, write=False) as (conn, _),
        pytest.raises(AttachmentConflictError, match="replaced"),
    ):
        _ = read_stored(conn, file, 0)
