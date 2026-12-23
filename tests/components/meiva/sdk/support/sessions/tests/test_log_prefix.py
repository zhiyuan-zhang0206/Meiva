import os
from pathlib import Path

from meiva_meta_harness.pty_sessions import log_writer


def test_existing_log_is_unchanged_and_appends(tmp_path: Path) -> None:
    content = b"legacy banner\n"
    path = tmp_path / "session.log"
    path.write_bytes(content)
    fd, created = log_writer.open_session_log(path, "one", pid=42)
    try:
        assert not created
        assert path.read_bytes() == content
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, b"next output\n")
        assert path.read_bytes() == content + b"next output\n"
    finally:
        os.close(fd)
