"""A bundle carries an Agent's files to another Host's paths, unchanged."""

import io
import os
import socket
import sqlite3
import tempfile
import tracemalloc
from collections.abc import Iterator
from pathlib import Path

import pytest

from meiva_meta_harness.agent_host.transfer.manifest import Destination, Root
from meiva_meta_harness.agent_host.transfer.pack import (
    PackItem,
    Size,
    SourceChangedError,
    measure,
    pack,
)
from meiva_meta_harness.agent_host.transfer.place import (
    ForeignDestinationError,
    MissingItemError,
    place,
    withdraw,
)
from meiva_meta_harness.agent_host.transfer.receive import (
    BundleError,
    DestinationExistsError,
    receive,
)
from meiva_meta_harness.agent_host.transfer.snapshot import snapshot
from meiva_meta_harness.agent_host.transfer.staging import discard, read_manifest

TRANSFER = "0123456789abcdef0123456789abcdef"


class _Stream(io.RawIOBase):
    """The pieces of a bundle as the file object a receiver reads."""

    def __init__(self, pieces: Iterator[bytes]) -> None:
        self._pieces = pieces
        self._left = b""

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
        while not self._left:
            piece = next(self._pieces, None)
            if piece is None:
                return 0
            self._left = piece
        size = min(len(buffer), len(self._left))
        buffer[:size], self._left = self._left[:size], self._left[size:]
        return size


def _stream(pieces: Iterator[bytes]) -> io.BufferedReader:
    return io.BufferedReader(_Stream(pieces))


def _source(base: Path) -> tuple[PackItem, PackItem]:
    workspace = base / "workspace"
    (workspace / "a" / "empty").mkdir(parents=True)
    _ = (workspace / "a" / "note.txt").write_text("remember")
    (workspace / "frozen").mkdir()
    _ = (workspace / "frozen" / "module").write_text("cached")
    (workspace / "frozen").chmod(0o500)
    tool = workspace / "tool.sh"
    _ = tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    os.utime(tool, (1_700_000_000.5, 1_700_000_000.5))
    (workspace / "outside").symlink_to("/nowhere/at/all")
    (workspace / "inside").symlink_to("a/note.txt")
    _ = (workspace / ("long-" * 30)).write_bytes(os.urandom(700_000))
    record = base / "session.jsonl"
    _ = record.write_text('{"cwd":"/old/place"}\n')
    return (
        PackItem(workspace, Destination(root=Root.HOST_HOME, path="workspaces/agent")),
        PackItem(record, Destination(root=Root.CLAUDE_HOME, path="projects/new/session.jsonl")),
    )


def _roots(base: Path) -> dict[Root, Path]:
    return {root: base / root.value for root in Root}


def _tree(root: Path) -> dict[str, object]:
    found: dict[str, object] = {}
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        content = (
            str(path.readlink())
            if path.is_symlink()
            else path.read_bytes()
            if path.is_file()
            else None
        )
        found[str(path.relative_to(root))] = (info.st_mode, content)
    return found


def test_files_arrive_as_they_were(tmp_path: Path) -> None:
    items = _source(tmp_path / "source")
    roots, record = _roots(tmp_path / "target"), tmp_path / "record"

    manifest = receive(
        _stream(pack(TRANSFER, items)), transfer_id=TRANSFER, roots=roots, record=record
    )
    workspace = roots[Root.HOST_HOME] / "workspaces" / "agent"
    assert not workspace.exists()
    assert read_manifest(record) == manifest
    place(manifest, roots)

    assert _tree(workspace) == _tree(items[0].source)
    assert (workspace / "tool.sh").stat().st_mtime == 1_700_000_000.5
    session = roots[Root.CLAUDE_HOME] / "projects" / "new" / "session.jsonl"
    assert session.read_bytes() == items[1].source.read_bytes()
    assert measure(item.source for item in items) == Size(files=5, bytes=700_000 + 8 + 10 + 6 + 21)


def test_a_socket_is_left_behind(tmp_path: Path) -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as short:  # a socket path has a low length limit
        source = Path(short) / "s"
        source.mkdir()
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(source / "sock"))
            item = PackItem(source, Destination(root=Root.HOST_HOME, path="w"))
            roots = _roots(tmp_path)
            manifest = receive(
                _stream(pack(TRANSFER, [item])),
                transfer_id=TRANSFER,
                roots=roots,
                record=tmp_path / "record",
            )
    place(manifest, roots)
    assert list((roots[Root.HOST_HOME] / "w").iterdir()) == []


def test_placing_again_finishes_what_a_killed_host_left(tmp_path: Path) -> None:
    items = _source(tmp_path / "source")
    roots, record = _roots(tmp_path / "target"), tmp_path / "record"
    manifest = receive(
        _stream(pack(TRANSFER, items)), transfer_id=TRANSFER, roots=roots, record=record
    )
    session = roots[Root.CLAUDE_HOME] / "projects" / "new" / "session.jsonl"
    staged = session.parent / f".meiva-transfer-{TRANSFER}-1"
    session.hardlink_to(staged)  # killed between the link and the unlink

    place(manifest, roots)
    place(manifest, roots)

    assert session.read_bytes() == items[1].source.read_bytes()
    assert not staged.exists()


@pytest.mark.parametrize("item", ["workspace", "session"])
def test_something_else_at_a_destination_is_never_overwritten(tmp_path: Path, item: str) -> None:
    items = _source(tmp_path / "source")
    roots, record = _roots(tmp_path / "target"), tmp_path / "record"
    manifest = receive(
        _stream(pack(TRANSFER, items)), transfer_id=TRANSFER, roots=roots, record=record
    )
    workspace = roots[Root.HOST_HOME] / "workspaces" / "agent"
    session = roots[Root.CLAUDE_HOME] / "projects" / "new" / "session.jsonl"
    if item == "workspace":
        workspace.mkdir()
        foreign = workspace
    else:
        _ = session.write_text("someone else's")
        foreign = session

    with pytest.raises(ForeignDestinationError):
        place(manifest, roots)

    # Nothing moved, and discarding keeps what was there.
    assert (workspace if item == "session" else session).exists() is False
    discard(record, roots)
    assert foreign.exists()
    assert not record.exists()
    assert not list((tmp_path / "target").rglob(".meiva-transfer-*"))


def test_taking_back_a_bundle_keeps_what_changed_at_its_destination(tmp_path: Path) -> None:
    items = _source(tmp_path / "source")
    roots, record = _roots(tmp_path / "target"), tmp_path / "record"
    manifest = receive(
        _stream(pack(TRANSFER, items)), transfer_id=TRANSFER, roots=roots, record=record
    )
    place(manifest, roots)
    workspace = roots[Root.HOST_HOME] / "workspaces" / "agent"
    session = roots[Root.CLAUDE_HOME] / "projects" / "new" / "session.jsonl"
    _ = session.write_text("written since")

    assert withdraw(manifest, roots) == [session]
    discard(record, roots)

    assert session.read_text() == "written since"
    assert not workspace.exists()
    assert not list((tmp_path / "target").rglob(".meiva-transfer-*"))


def test_a_placed_item_that_changed_or_vanished_is_refused(tmp_path: Path) -> None:
    items = _source(tmp_path / "source")
    roots = _roots(tmp_path / "target")
    manifest = receive(
        _stream(pack(TRANSFER, items)),
        transfer_id=TRANSFER,
        roots=roots,
        record=tmp_path / "record",
    )
    place(manifest, roots)
    session = roots[Root.CLAUDE_HOME] / "projects" / "new" / "session.jsonl"
    _ = session.write_text("changed")
    with pytest.raises(ForeignDestinationError):
        place(manifest, roots)
    session.unlink()
    with pytest.raises(MissingItemError):
        place(manifest, roots)


def test_an_occupied_destination_stages_nothing(tmp_path: Path) -> None:
    items = _source(tmp_path / "source")
    roots, record = _roots(tmp_path / "target"), tmp_path / "record"
    (roots[Root.HOST_HOME] / "workspaces" / "agent").mkdir(parents=True)

    with pytest.raises(DestinationExistsError):
        _ = receive(
            _stream(pack(TRANSFER, items)), transfer_id=TRANSFER, roots=roots, record=record
        )
    assert not record.exists()


def test_a_bundle_cut_short_or_altered_is_not_staged(tmp_path: Path) -> None:
    items = _source(tmp_path / "source")
    bundle = b"".join(pack(TRANSFER, items))
    altered = bundle.replace(b"remember", b"forgot!!")
    for number, body in enumerate((bundle[: len(bundle) // 2], altered)):
        roots, record = _roots(tmp_path / f"target-{number}"), tmp_path / f"record-{number}"
        with pytest.raises(BundleError):
            _ = receive(io.BytesIO(body), transfer_id=TRANSFER, roots=roots, record=record)
        assert read_manifest(record) is None
        discard(record, roots)
        assert not list((tmp_path / f"target-{number}").rglob(".meiva-transfer-*"))


def test_a_file_that_grows_while_packed_fails(tmp_path: Path) -> None:
    source = tmp_path / "file"
    _ = source.write_bytes(b"x" * 600_000)
    pieces = pack(TRANSFER, [PackItem(source, Destination(root=Root.HOST_HOME, path="f"))])
    with pytest.raises(SourceChangedError):
        for number, _piece in enumerate(pieces):
            if number == 2:  # inside the file
                with source.open("ab") as handle:
                    _ = handle.write(b"more")


def test_memory_stays_far_below_the_bundle(tmp_path: Path) -> None:
    source = tmp_path / "big"
    with source.open("wb") as handle:
        _ = handle.truncate(64 << 20)
    item = PackItem(source, Destination(root=Root.HOST_HOME, path="big"))
    tracemalloc.start()
    try:
        _ = receive(
            _stream(pack(TRANSFER, [item])),
            transfer_id=TRANSFER,
            roots=_roots(tmp_path / "target"),
            record=tmp_path / "record",
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 << 20


def test_a_snapshot_holds_what_is_still_in_the_wal(tmp_path: Path) -> None:
    source = tmp_path / "state"
    source.mkdir()
    _ = (source / "other.json").write_text("{}")
    conn = sqlite3.connect(source / "agent.db", autocommit=True)
    try:
        _ = conn.execute("PRAGMA journal_mode=WAL")
        _ = conn.execute("CREATE TABLE t (v TEXT)")
        _ = conn.execute("INSERT INTO t VALUES ('in the wal')")
        assert (source / "agent.db-wal").stat().st_size > 0
        snapshot(source, tmp_path / "copy")
    finally:
        conn.close()
    assert sorted(path.name for path in (tmp_path / "copy").iterdir()) == ["agent.db", "other.json"]
    copy = sqlite3.connect(tmp_path / "copy" / "agent.db")
    try:
        assert copy.execute("SELECT v FROM t").fetchall() == [("in the wal",)]
    finally:
        copy.close()


def test_a_symlink_to_a_name_that_is_not_utf8_arrives(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    old = Path(os.fsdecode(b"old-\xff"))
    (source / "link").symlink_to(old)
    item = PackItem(source, Destination(root=Root.HOST_HOME, path="w"))
    roots, record = _roots(tmp_path / "target"), tmp_path / "record"
    _ = receive(_stream(pack(TRANSFER, [item])), transfer_id=TRANSFER, roots=roots, record=record)
    manifest = read_manifest(record)
    assert manifest is not None
    place(manifest, roots)
    # Placed already, and known as what was sent.
    place(manifest, roots)
    assert (roots[Root.HOST_HOME] / "w" / "link").readlink() == old


def test_a_dangling_symlink_at_a_destination_is_foreign(tmp_path: Path) -> None:
    items = _source(tmp_path / "source")
    roots = _roots(tmp_path / "target")
    manifest = receive(
        _stream(pack(TRANSFER, items)),
        transfer_id=TRANSFER,
        roots=roots,
        record=tmp_path / "record",
    )
    link = roots[Root.HOST_HOME] / "workspaces" / "agent"
    link.symlink_to("/nowhere/at/all")
    with pytest.raises(ForeignDestinationError):
        place(manifest, roots)
    assert withdraw(manifest, roots) == []
    assert link.is_symlink()


def test_a_snapshot_leaves_sockets_and_pipes_behind(tmp_path: Path) -> None:
    source = tmp_path / "state"
    source.mkdir()
    os.mkfifo(source / "pipe")
    _ = (source / "kept.json").write_text("{}")
    snapshot(source, tmp_path / "copy")
    assert [path.name for path in (tmp_path / "copy").iterdir()] == ["kept.json"]
