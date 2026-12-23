import os
import threading
from pathlib import Path

import psutil
import pytest

from meiva_meta_harness.domain.to_user.file_hold import FileHold


def _open_here(path: Path) -> bool:
    return any(Path(opened.path) == path for opened in psutil.Process().open_files())


def test_a_released_file_is_closed(tmp_path: Path) -> None:
    path = tmp_path.resolve() / "a"
    _ = path.write_bytes(b"0123456789")
    with FileHold() as file:
        assert file.open(path).st_size == 10
        assert file.read(4, 2)[0] == b"2345"
        assert _open_here(path)
    assert not _open_here(path)
    file.release()
    with pytest.raises(RuntimeError):
        _ = file.read(1, 0)


def test_a_file_released_before_it_is_opened_is_never_opened(tmp_path: Path) -> None:
    path = tmp_path.resolve() / "a"
    _ = path.write_bytes(b"x")
    file = FileHold()
    file.release()
    with pytest.raises(RuntimeError):
        _ = file.open(path)
    assert not _open_here(path)


def test_a_release_during_a_use_waits_for_the_use_to_end(tmp_path: Path) -> None:
    path = tmp_path.resolve() / "a"
    _ = path.write_bytes(b"0123456789")
    file = FileHold()
    _ = file.open(path)
    using, finish = threading.Event(), threading.Event()
    read: list[bytes] = []

    def reader() -> None:
        with file.in_use() as handle:
            using.set()
            assert finish.wait(5)
            read.append(os.pread(handle, 10, 0))

    thread = threading.Thread(target=reader)
    thread.start()
    assert using.wait(5)
    file.release()
    assert _open_here(path)
    finish.set()
    thread.join(5)
    assert read == [b"0123456789"]
    assert not _open_here(path)
