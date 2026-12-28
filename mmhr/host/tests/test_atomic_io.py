from __future__ import annotations

import dataclasses
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from base.host import atomic_io
from base.host.atomic_io import SYSTEM_FS, AtomicWriter, Fs


def _recording_fs(events: list[str]) -> Fs:

    def replace(source: Path, target: Path) -> None:
        events.append(f"replace {source.name} -> {target.name}")
        SYSTEM_FS.replace(source, target)

    def fsync(fd: int) -> None:
        events.append("fsync parent" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync file")
        SYSTEM_FS.fsync(fd)

    def fchmod(fd: int, mode: int) -> None:
        events.append(f"fchmod {mode:o}")
        SYSTEM_FS.fchmod(fd, mode)

    return Fs(replace=replace, fsync=fsync, fchmod=fchmod)


def test_bytes_are_mode_set_file_synced_committed_then_parent_synced(tmp_path: Path) -> None:
    path = tmp_path / "bytes.bin"
    events: list[str] = []
    AtomicWriter(_recording_fs(events)).write_bytes(
        path, b"\x00payload", mode=0o600, sync_parent=True
    )
    assert events[0] == "fchmod 600"
    assert events[1] == "fsync file"
    assert events[2].startswith("replace .bytes.bin.") and events[2].endswith(".tmp -> bytes.bin")
    assert events[3] == "fsync parent"
    assert path.read_bytes() == b"\x00payload"
    assert path.stat().st_mode & 0o777 == 0o600
    assert sorted(tmp_path.iterdir()) == [path]


def test_a_failed_replace_keeps_the_old_content_and_removes_the_temporary_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.json"
    path.write_bytes(b"old")

    def fail_replace(_source: Path, _target: Path) -> None:
        raise OSError("replace failure")

    writer = AtomicWriter(dataclasses.replace(SYSTEM_FS, replace=fail_replace))
    with pytest.raises(OSError, match="replace failure"):
        writer.write_text(path, "new")
    assert path.read_bytes() == b"old"
    assert sorted(tmp_path.iterdir()) == [path]


def test_a_failed_file_sync_never_commits(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_bytes(b"old")
    events: list[str] = []

    def fail_sync(_fd: int) -> None:
        raise OSError("file sync failure")

    writer = AtomicWriter(
        dataclasses.replace(_recording_fs(events), fsync=fail_sync),
    )
    with pytest.raises(OSError, match="file sync failure"):
        writer.write_bytes(path, b"new")
    assert events == []
    assert path.read_bytes() == b"old"
    assert sorted(tmp_path.iterdir()) == [path]


def test_the_temporary_file_has_its_final_mode_when_it_is_published(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    modes: list[int] = []

    def replace(source: Path, target: Path) -> None:
        modes.append(stat.S_IMODE(source.stat().st_mode))
        SYSTEM_FS.replace(source, target)

    AtomicWriter(dataclasses.replace(SYSTEM_FS, replace=replace)).write_text(
        path, "token", mode=0o600
    )
    assert modes == [0o600]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_concurrent_writers_publish_through_distinct_sibling_temporaries(tmp_path: Path) -> None:
    path = tmp_path / "config.txt"
    barrier = Barrier(2)
    sources: list[Path] = []

    def rendezvous(source: Path, target: Path) -> None:
        sources.append(source)
        barrier.wait(timeout=5)
        SYSTEM_FS.replace(source, target)

    writer = AtomicWriter(dataclasses.replace(SYSTEM_FS, replace=rendezvous))
    values = ["first" * 4096, "second" * 4096]

    def write(value: str) -> None:
        writer.write_text(path, value)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write, values))

    assert path.read_text() in values
    assert len(set(sources)) == 2
    assert all(source.parent == path.parent for source in sources)
    assert all(
        source.name.startswith(f".{path.name}.") and source.suffix == ".tmp" for source in sources
    )
    assert sorted(tmp_path.iterdir()) == [path]


def test_module_functions_write_through_the_real_calls(tmp_path: Path) -> None:
    text = tmp_path / "pointer.pth"
    atomic_io.write_text_atomic(text, "target", mode=0o644, sync_file=False)
    assert text.read_bytes() == b"target"
    assert stat.S_IMODE(text.stat().st_mode) == 0o644
    data = tmp_path / "bytes.bin"
    atomic_io.write_bytes_atomic(data, b"\x00payload", mode=0o600, sync_parent=True)
    assert data.read_bytes() == b"\x00payload"
    assert stat.S_IMODE(data.stat().st_mode) == 0o600
    atomic_io.fsync_parent(data)
    assert sorted(tmp_path.iterdir()) == [data, text]
