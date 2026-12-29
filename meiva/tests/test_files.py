# meiva:note
# Unit tests for `meiva.files.read / write / append / edit / glob / delete`, over real files: each
# test gets an independent `tmp_path`. Relative paths do not depend on the system cwd; by default
# they resolve to the workspace registered on the bound identity (conftest globally
# binds agent number 1), and before an identity is bound to `$HOME`. `~/...` goes through
# expanduser and always points to `$HOME`; absolute paths are unchanged. The shared `workspace`
# fixture pins agent number 1 and returns its workspace, under the
# per-test home. The tests of `$HOME` run `_files_child.py` as a fake OS user (`default_home`).
# The commit and cleanup of an atomic write are `base.host.atomic_io`'s contract and are proved
# there; these tests cover what `meiva.files` adds: symlink write-through, permission bits and
# refusals.

import errno
import os
import resource
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import replace
from multiprocessing import get_context
from pathlib import Path
from uuid import UUID

import pytest

import meiva
from meiva.mcps.tests.stub_daemon import CLOSE, Respond, StubDaemon, line
from meiva.mcps.tests.stub_daemon import stub_daemon as stub_daemon
from meiva.sdk_surface.context.process import process_context
from meiva.tests.fixtures.pin_agent import pin_agent
from meiva.tests.fixtures.workspace import workspace as workspace

_AGENT_UUID = UUID("0190a000-0000-7000-8000-000000000001")

# Permission tests are ineffective when run as root (root bypasses all fs permissions). CI container
# defaults to root, local dev / prod is non-root.
_skip_if_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="root bypasses fs perms — permission tests no-op as root"
)


# ── read / write / delete basics ───────────────────────────────────────────


def test_write_then_read_round_trip(tmp_path: Path) -> None:
    p = tmp_path / "hello.txt"
    meiva.files.write(str(p), "\u4f60\u597d world\n")
    assert meiva.files.read(str(p)) == "\u4f60\u597d world\n"


# ── read line ranges (start / end, 1-indexed inclusive) ────────────────────────


def _five_line_file(tmp_path: Path) -> Path:
    p = tmp_path / "lines.txt"
    p.write_text("one\ntwo\nthree\nfour\nfive\n")
    return p


def test_read_start_and_end(tmp_path: Path) -> None:
    p = _five_line_file(tmp_path)
    assert meiva.files.read(str(p), start=2, end=4) == "two\nthree\nfour\n"


def test_read_start_zero_raises(tmp_path: Path) -> None:
    p = _five_line_file(tmp_path)
    with pytest.raises(ValueError, match="start must be >= 1"):
        meiva.files.read(str(p), start=0)


# --- limit (Claude Code-style pagination) ---


def test_read_start_and_limit(tmp_path: Path) -> None:
    """start + limit: take `limit` lines starting at `start` (1-indexed)."""
    p = _five_line_file(tmp_path)
    assert meiva.files.read(str(p), start=2, limit=2) == "two\nthree\n"


def test_read_mixing_limit_and_end_raises(tmp_path: Path) -> None:
    p = _five_line_file(tmp_path)
    with pytest.raises(ValueError, match="either `end` or `limit`"):
        meiva.files.read(str(p), end=3, limit=2)


# --- with_line_numbers ---


def test_read_with_line_numbers_range(tmp_path: Path) -> None:
    """Line numbers reflect original-file position, not slice index."""
    p = _five_line_file(tmp_path)
    assert (
        meiva.files.read(str(p), start=3, end=5, with_line_numbers=True)
        == "3: three\n4: four\n5: five\n"
    )


def test_write_creates_missing_parents(tmp_path: Path) -> None:
    """parent dir missing → recursively mkdir then write (aligned with unix `mkdir -p` + write file),
    saving cross-machine hand-offs where the target directory hasn't been created yet causing write failures."""
    target = tmp_path / "a" / "b" / "c" / "f.txt"
    assert not target.parent.exists()
    meiva.files.write(str(target), "x")
    assert target.read_text() == "x"


def _leftovers(directory: Path) -> list[str]:
    return sorted(entry.name for entry in directory.iterdir())


def test_write_replaces_an_existing_file_in_one_step(tmp_path: Path) -> None:
    """The new content is built beside the target and renamed over it: a reader holding the old
    file open keeps the old bytes (a new inode took its name) and no temporary file is left."""
    target = tmp_path / "f.txt"
    target.write_text("old content")
    with target.open(encoding="utf-8") as reader:
        meiva.files.write(str(target), "new content")
        assert reader.read() == "old content"
    assert target.read_text() == "new content"
    assert _leftovers(tmp_path) == ["f.txt"]


def test_write_keeps_the_permission_bits_of_an_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "script.sh"
    target.write_text("#!/bin/sh\n")
    target.chmod(0o750)
    meiva.files.write(str(target), "#!/bin/sh\necho hi\n")
    assert target.stat().st_mode & 0o777 == 0o750


# meiva:note
# Write a new file through `meiva.files.write` while this process runs under `umask`, which is put
# back afterwards; the umask is the operating system's own setting, not a name the test replaces.
def _mode_of_a_file_written_under(umask: int, target: Path) -> int:
    previous = os.umask(umask)
    try:
        meiva.files.write(str(target), "x")
    finally:
        os.umask(previous)
    return target.stat().st_mode & 0o777


def test_write_gives_a_new_file_the_mode_its_umask_gives(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()

    assert _mode_of_a_file_written_under(0o077, out / "new.txt") == 0o600
    assert _leftovers(out) == ["new.txt"]


def test_concurrent_writers_of_new_files_in_one_directory_leave_only_their_files(
    tmp_path: Path,
) -> None:
    names = [f"file-{index}.txt" for index in range(32)]

    def write_one(name: str) -> None:
        meiva.files.write(str(tmp_path / name), name)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(write_one, names))

    assert _leftovers(tmp_path) == sorted(names)
    assert all((tmp_path / name).read_text() == name for name in names)


@_skip_if_root
def test_write_refuses_a_read_only_file_and_leaves_it_alone(tmp_path: Path) -> None:
    target = tmp_path / "ro.txt"
    target.write_text("keep")
    target.chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            meiva.files.write(str(target), "overwrite")
        assert target.read_text() == "keep"
        assert _leftovers(tmp_path) == ["ro.txt"]
    finally:
        target.chmod(0o644)


def test_write_through_a_symlink_updates_the_file_it_points_at(tmp_path: Path) -> None:
    real = tmp_path / "real.txt"
    real.write_text("old")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    meiva.files.write(str(link), "new")
    assert link.is_symlink() and real.read_text() == "new"
    assert _leftovers(tmp_path) == ["link.txt", "real.txt"]


def test_delete_directory_target_raises(tmp_path: Path) -> None:
    """`delete(dir)` should not silently delete a dir — but the specific exception IsADirectoryError
    (Linux) vs PermissionError (macOS) is inconsistent across OS (POSIX unlink(2) EISDIR vs EPERM).
    `OSError` is the parent of both; catching that is sufficient — the core invariant is "do not
    silently delete dir"."""
    d = tmp_path / "subdir"
    d.mkdir()
    with pytest.raises(OSError):
        meiva.files.delete(str(d))
    assert d.exists()  # confirm dir was not deleted


def test_delete_removes_file(tmp_path: Path) -> None:
    p = tmp_path / "rm.txt"
    meiva.files.write(str(p), "x")
    assert p.exists()
    meiva.files.delete(str(p))
    assert not p.exists()


# ── relative path based on workspace behavior ─────────────────────────────────────────


def test_relative_write_resolves_to_workspace(workspace: Path) -> None:
    """`write("foo.txt", ...)` → writes to `<workspace>/foo.txt` (directory created on demand)."""
    meiva.files.write("hello.txt", "hi")
    assert (workspace / "hello.txt").read_text() == "hi"


# meiva:note
# `meiva.files` in a process that no agent identity is bound in, whose `$HOME` is `user_home`.
def _as_user(user_home: Path, scenario: str) -> str:
    result = subprocess.run(  # noqa: S603 — fixed argv, sys.executable owns the child
        [sys.executable, str(Path(__file__).with_name("_files_child.py")), scenario],
        cwd=Path(__file__).resolve().parents[2],
        env={
            "PATH": os.defpath,
            "HOME": str(user_home),
            "MEIVA_HOME": str(user_home / ".meiva"),
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_relative_resolves_to_home_before_identity(default_home: Path) -> None:
    """Identity not bound (pre-bootstrap) → relative path falls back to `$HOME` resolution."""
    (default_home / "foo.txt").write_text("home content")
    assert _as_user(default_home, "relative") == f"{default_home}\nhome content"
    assert (default_home / "out.txt").read_text() == "hi"


# meiva:note
# A Host names the Agent's workspace, which need not be the numbered directory under the Meiva home.
# `meiva.files` and `meiva.self.attach` read the base through different doors and must agree, or an
# Agent could not attach a file it just wrote by its relative name.
def test_both_workspace_bases_are_the_one_the_host_names(
    tmp_path: Path, stub_daemon: Callable[[Respond], StubDaemon]
) -> None:
    workspace = tmp_path / "host-workspace"
    host = stub_daemon(
        lambda _request: [
            line({"result": "identity", "agent": str(_AGENT_UUID), "workspace": str(workspace)}),
            CLOSE,
        ]
    )
    pin_agent(7)
    bound = replace(process_context.current_context(), environ={"MEIVA_HOST_SDK_SOCKET": host.path})
    process_context.unbind_context()
    process_context.bind_context(bound)
    assert meiva.files.workspace_base() == workspace
    assert meiva.files.workspace_base_for(bound) == workspace


def test_tilde_expanduser(default_home: Path) -> None:
    """`~/foo.txt` goes through expanduser → `$HOME/foo.txt`."""
    (default_home / "tilde.txt").write_text("via tilde")
    assert _as_user(default_home, "tilde") == "via tilde"


# ── nested / binary / dir-target ─────────────────────────────────────────


def test_read_binary_raises_unicode_decode_error(tmp_path: Path) -> None:
    """Binary file not utf-8, read should raise `UnicodeDecodeError` instead of silently
    returning replacement chars — the agent clearly knows "this is not text"."""
    p = tmp_path / "binary.bin"
    p.write_bytes(b"\xff\xfe\x00\x01\x02non-utf-8")
    with pytest.raises(UnicodeDecodeError):
        meiva.files.read(str(p))


# ── append ───────────────────────────────────────────────────────────────


def test_append_to_existing_file(tmp_path: Path) -> None:
    """append does not overwrite; content is added to the end."""
    p = tmp_path / "log.txt"
    meiva.files.write(str(p), "line1\n")
    meiva.files.append(str(p), "line2\n")
    meiva.files.append(str(p), "line3\n")
    assert meiva.files.read(str(p)) == "line1\nline2\nline3\n"


# ── edit ────────────────────────────────────────────────────────────────


def test_edit_single_replace(tmp_path: Path) -> None:
    """edit replaces a single occurrence of old, other content unchanged."""
    p = tmp_path / "code.py"
    meiva.files.write(str(p), "x = 1\ny = 2\nz = 3\n")
    meiva.files.edit(str(p), "y = 2", "y = 200")
    assert meiva.files.read(str(p)) == "x = 1\ny = 200\nz = 3\n"


# meiva:note
# Run in a child process that may not grow any file past 1024 bytes. The kernel then fails the
# write part way through with `EFBIG`, as a full disk would; the limit is the child's own, so
# nothing else in the test process is affected.
def _edit_past_a_file_size_limit(target: str) -> None:
    resource.setrlimit(resource.RLIMIT_FSIZE, (1024, 1024))
    meiva.files.edit(target, "old", "x" * 4096)


def test_an_edit_that_fails_part_way_leaves_the_file_as_it_was(tmp_path: Path) -> None:
    target = tmp_path / "f.txt"
    target.write_text("old")

    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        failure = pool.submit(_edit_past_a_file_size_limit, str(target)).exception()

    assert isinstance(failure, OSError) and failure.errno == errno.EFBIG, failure
    assert target.read_text() == "old"
    assert _leftovers(tmp_path) == ["f.txt"]


def test_edit_old_not_found_raises(tmp_path: Path) -> None:
    """old not found → ValueError (fail-fast, no silent no-op)."""
    p = tmp_path / "f.txt"
    meiva.files.write(str(p), "hello\n")
    with pytest.raises(ValueError, match="old not found"):
        meiva.files.edit(str(p), "nonexistent", "new")
    assert meiva.files.read(str(p)) == "hello\n"  # file unchanged


def test_edit_multi_match_without_replace_all_raises(tmp_path: Path) -> None:
    """old appears multiple times, replace_all=False → ValueError (requires explicit)."""
    p = tmp_path / "f.txt"
    meiva.files.write(str(p), "x\nx\nx\n")
    with pytest.raises(ValueError, match="appears 3 times"):
        meiva.files.edit(str(p), "x", "y")
    assert meiva.files.read(str(p)) == "x\nx\nx\n"  # file unchanged


def test_edit_replace_all(tmp_path: Path) -> None:
    """replace_all=True replaces all occurrences."""
    p = tmp_path / "f.txt"
    meiva.files.write(str(p), "x\nx\nx\n")
    meiva.files.edit(str(p), "x", "y", replace_all=True)
    assert meiva.files.read(str(p)) == "y\ny\ny\n"


# ── glob ────────────────────────────────────────────────────────────────


def test_glob_recursive(workspace: Path) -> None:
    """`**` recursive: lists matching files in subdirectories."""
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "x.md").write_text("")
    sub = workspace / "sub"
    sub.mkdir()
    (sub / "y.md").write_text("")
    nested = sub / "deep"
    nested.mkdir()
    (nested / "z.md").write_text("")
    got = meiva.files.glob("**/*.md")
    names = [p.name for p in got]
    assert "x.md" in names
    assert "y.md" in names
    assert "z.md" in names


# ── PermissionError (cross-function) ──────────────────────────────────────────────
