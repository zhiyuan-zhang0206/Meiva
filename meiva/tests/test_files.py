# meiva:note
# Unit tests for `meiva.files.read / write / append / edit / glob / delete`, over real files: each
# test gets an independent `tmp_path`. Relative paths do not depend on the system cwd; by default
# they resolve to the agent workspace (`$MEIVA_HOME/workspaces/<agent_id>`; conftest globally
# binds `_agent_id = 1`), and before an identity is bound to `$HOME`. `~/...` goes through
# expanduser and always points to `$HOME`; absolute paths are unchanged. The shared `workspace`
# fixture pins `_agent_id=1`, points `MEIVA_HOME` at `tmp_path` and returns the resolution base
# `<tmp>/workspaces/1` (created on demand). The `default_home` fixture gives the test a fake OS
# user whose home is a temporary directory, which is how the pre-identity tests choose `$HOME`.
# The commit and cleanup of an atomic write are `base.host.atomic_io`'s contract and are proved
# there; these tests cover what `meiva.files` adds: symlink write-through, permission bits and
# refusals.

import errno
import os
import resource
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
from meiva.sdk_surface import process_context
from meiva.support.context import MeivaContext
from meiva.support.context.identity import AgentIdentity
from meiva.tests.fixtures.pin_agent import pin_agent, pin_no_identity
from meiva.tests.fixtures.workspace import workspace as workspace

_AGENT_UUID = UUID("0190a000-0000-7000-8000-000000000001")

# Permission tests are ineffective when run as root (root bypasses all fs permissions). CI container
# defaults to root, local dev / prod is non-root.
_skip_if_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="root bypasses fs perms — permission tests no-op as root"
)


@pytest.fixture
def no_identity() -> None:
    """Simulate pre-bootstrap process (conftest's global `_agent_id = 1` is removed),
    relative path falls back to `$HOME` resolution."""
    pin_no_identity()


# ── read / write / delete basics ───────────────────────────────────────────


def test_write_then_read_round_trip(tmp_path: Path) -> None:
    p = tmp_path / "hello.txt"
    meiva.files.write(str(p), "\u4f60\u597d world\n")
    assert meiva.files.read(str(p)) == "\u4f60\u597d world\n"


def test_read_returns_full_content(tmp_path: Path) -> None:
    """read does not truncate — large files returned verbatim. The overall stdout
    amount is controlled by exec_node's envelope truncation (exec_output_max_chars)
    managed at a single layer, from the agent's perspective only one layer of truncation."""
    p = tmp_path / "big.txt"
    content = "x" * 25_000
    meiva.files.write(str(p), content)

    got = meiva.files.read(str(p))
    assert got == content
    assert len(got) == 25_000


def test_read_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        meiva.files.read(str(tmp_path / "nope.txt"))


# ── read line ranges (start / end, 1-indexed inclusive) ────────────────────────


def _five_line_file(tmp_path: Path) -> Path:
    p = tmp_path / "lines.txt"
    p.write_text("one\ntwo\nthree\nfour\nfive\n")
    return p


def test_read_start_only(tmp_path: Path) -> None:
    """start=3 → read from line 3 to end, 1-indexed."""
    p = _five_line_file(tmp_path)
    assert meiva.files.read(str(p), start=3) == "three\nfour\nfive\n"


def test_read_end_only(tmp_path: Path) -> None:
    """end=2 → read first 2 lines, inclusive."""
    p = _five_line_file(tmp_path)
    assert meiva.files.read(str(p), end=2) == "one\ntwo\n"


def test_read_start_and_end(tmp_path: Path) -> None:
    p = _five_line_file(tmp_path)
    assert meiva.files.read(str(p), start=2, end=4) == "two\nthree\nfour\n"


def test_read_single_line(tmp_path: Path) -> None:
    """start == end → exactly that line (with newline)."""
    p = _five_line_file(tmp_path)
    assert meiva.files.read(str(p), start=3, end=3) == "three\n"


def test_read_no_range_args_returns_full_file(tmp_path: Path) -> None:
    """Both args None is equivalent to not passing them, takes the original full-content path."""
    p = _five_line_file(tmp_path)
    assert meiva.files.read(str(p)) == meiva.files.read(str(p), start=None, end=None)


def test_read_start_past_eof_returns_empty(tmp_path: Path) -> None:
    """start beyond total lines → returns empty string (mirrors sed -n 'N,$p')."""
    p = _five_line_file(tmp_path)
    assert meiva.files.read(str(p), start=99) == ""


def test_read_end_past_eof_clamps(tmp_path: Path) -> None:
    """end beyond total lines → clamps to the end (mirrors sed)."""
    p = _five_line_file(tmp_path)
    assert meiva.files.read(str(p), start=4, end=99) == "four\nfive\n"


def test_read_last_line_no_trailing_newline(tmp_path: Path) -> None:
    """When the last line has no \\n, range read should preserve the original bytes (no trailing newline)."""
    p = tmp_path / "no_eol.txt"
    p.write_text("a\nb\nc")  # no trailing newline
    assert meiva.files.read(str(p), start=3, end=3) == "c"
    assert meiva.files.read(str(p), start=2) == "b\nc"


def test_read_empty_file(tmp_path: Path) -> None:
    p = tmp_path / "empty.txt"
    p.write_text("")
    assert meiva.files.read(str(p), start=1) == ""
    assert meiva.files.read(str(p), start=1, end=100) == ""


def test_read_start_zero_raises(tmp_path: Path) -> None:
    p = _five_line_file(tmp_path)
    with pytest.raises(ValueError, match="start must be >= 1"):
        meiva.files.read(str(p), start=0)


def test_read_end_zero_raises(tmp_path: Path) -> None:
    p = _five_line_file(tmp_path)
    with pytest.raises(ValueError, match="end must be >= 1"):
        meiva.files.read(str(p), end=0)


def test_read_negative_start_raises(tmp_path: Path) -> None:
    p = _five_line_file(tmp_path)
    with pytest.raises(ValueError, match="start must be >= 1"):
        meiva.files.read(str(p), start=-5)


def test_read_start_after_end_raises(tmp_path: Path) -> None:
    p = _five_line_file(tmp_path)
    with pytest.raises(ValueError, match=r"start \(5\) must be <= end \(3\)"):
        meiva.files.read(str(p), start=5, end=3)


# --- limit (Claude Code-style pagination) ---


def test_read_limit_only(tmp_path: Path) -> None:
    """limit=2 with no start returns the first 2 lines."""
    p = _five_line_file(tmp_path)
    assert meiva.files.read(str(p), limit=2) == "one\ntwo\n"


def test_read_start_and_limit(tmp_path: Path) -> None:
    """start + limit: take `limit` lines starting at `start` (1-indexed)."""
    p = _five_line_file(tmp_path)
    assert meiva.files.read(str(p), start=2, limit=2) == "two\nthree\n"


def test_read_limit_past_eof_clamps(tmp_path: Path) -> None:
    p = _five_line_file(tmp_path)
    assert meiva.files.read(str(p), start=4, limit=100) == "four\nfive\n"


def test_read_limit_zero_raises(tmp_path: Path) -> None:
    p = _five_line_file(tmp_path)
    with pytest.raises(ValueError, match="limit must be >= 1"):
        meiva.files.read(str(p), limit=0)


def test_read_mixing_limit_and_end_raises(tmp_path: Path) -> None:
    p = _five_line_file(tmp_path)
    with pytest.raises(ValueError, match="either `end` or `limit`"):
        meiva.files.read(str(p), end=3, limit=2)


# --- with_line_numbers ---


def test_read_with_line_numbers_full_file(tmp_path: Path) -> None:
    """Full file with line numbers prefixed; width matches highest line no."""
    p = _five_line_file(tmp_path)
    expected = "1: one\n2: two\n3: three\n4: four\n5: five\n"
    assert meiva.files.read(str(p), with_line_numbers=True) == expected


def test_read_with_line_numbers_range(tmp_path: Path) -> None:
    """Line numbers reflect original-file position, not slice index."""
    p = _five_line_file(tmp_path)
    assert (
        meiva.files.read(str(p), start=3, end=5, with_line_numbers=True)
        == "3: three\n4: four\n5: five\n"
    )


def test_read_with_line_numbers_width_pads(tmp_path: Path) -> None:
    """For files with >9 lines, line numbers right-pad to the max width."""
    p = tmp_path / "f.txt"
    meiva.files.write(str(p), "".join(f"L{i}\n" for i in range(1, 13)))
    out = meiva.files.read(str(p), start=8, end=12, with_line_numbers=True)
    assert out == " 8: L8\n 9: L9\n10: L10\n11: L11\n12: L12\n"


def test_read_with_line_numbers_start_limit(tmp_path: Path) -> None:
    """with_line_numbers composes with start + limit."""
    p = _five_line_file(tmp_path)
    assert (
        meiva.files.read(str(p), start=3, limit=2, with_line_numbers=True) == "3: three\n4: four\n"
    )


def test_write_creates_missing_parents(tmp_path: Path) -> None:
    """parent dir missing → recursively mkdir then write (aligned with unix `mkdir -p` + write file),
    saving cross-machine hand-offs where the target directory hasn't been created yet causing write failures."""
    target = tmp_path / "a" / "b" / "c" / "f.txt"
    assert not target.parent.exists()
    meiva.files.write(str(target), "x")
    assert target.read_text() == "x"


def test_write_directory_target_raises(tmp_path: Path) -> None:
    """`write(dir, ...)` → `IsADirectoryError` (Path.write_text behavior). Prevents silent overwrite."""
    d = tmp_path / "subdir"
    d.mkdir()
    with pytest.raises(IsADirectoryError):
        meiva.files.write(str(d), "x")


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


def test_write_gives_a_new_file_the_mode_of_any_new_file(tmp_path: Path) -> None:
    reference = tmp_path / "reference.txt"
    reference.write_text("x")
    meiva.files.write(str(tmp_path / "new.txt"), "x")
    assert (tmp_path / "new.txt").stat().st_mode & 0o777 == reference.stat().st_mode & 0o777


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


@pytest.mark.parametrize(
    ("umask", "mode"),
    [(0o000, 0o666), (0o002, 0o664), (0o022, 0o644), (0o027, 0o640), (0o077, 0o600)],
)
def test_write_gives_a_new_file_the_mode_its_umask_gives(
    tmp_path: Path, umask: int, mode: int
) -> None:
    out = tmp_path / "out"
    out.mkdir()

    assert _mode_of_a_file_written_under(umask, out / "new.txt") == mode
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


def test_write_utf8_content_round_trips(tmp_path: Path) -> None:
    target = tmp_path / "u.txt"
    meiva.files.write(str(target), "héllo ✓\nline two\n")
    assert target.read_bytes() == "héllo ✓\nline two\n".encode()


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


def test_delete_missing_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        meiva.files.delete(str(tmp_path / "nope.txt"))


# ── relative path based on workspace behavior ─────────────────────────────────────────


def test_relative_read_resolves_to_workspace(workspace: Path) -> None:
    """`read("foo.txt")` → reads `<workspace>/foo.txt`, unrelated to system cwd."""
    workspace.mkdir(parents=True)
    (workspace / "foo.txt").write_text("ws content")
    assert meiva.files.read("foo.txt") == "ws content"


def test_relative_write_resolves_to_workspace(workspace: Path) -> None:
    """`write("foo.txt", ...)` → writes to `<workspace>/foo.txt` (directory created on demand)."""
    meiva.files.write("hello.txt", "hi")
    assert (workspace / "hello.txt").read_text() == "hi"


def test_relative_delete_resolves_to_workspace(workspace: Path) -> None:
    """`delete("foo.txt")` → deletes `<workspace>/foo.txt`."""
    workspace.mkdir(parents=True)
    (workspace / "rm.txt").write_text("")
    meiva.files.delete("rm.txt")
    assert not (workspace / "rm.txt").exists()


def test_relative_resolves_to_home_before_identity(no_identity: None, default_home: Path) -> None:
    """Identity not bound (pre-bootstrap) → relative path falls back to `$HOME` resolution."""
    (default_home / "foo.txt").write_text("home content")
    assert meiva.files.workspace_base() == default_home
    assert meiva.files.read("foo.txt") == "home content"
    meiva.files.write("out.txt", "hi")
    assert (default_home / "out.txt").read_text() == "hi"


# meiva:note
# The relative-path base is the workspace under the home the bound context carries, not the home
# the process environment names: the two differ here, so reading the environment would fail.
def test_the_workspace_base_follows_the_home_the_context_carries(
    unit_home: Path, tmp_path: Path
) -> None:
    carried = tmp_path / "carried-home"
    pin_agent(5, meiva_home=carried)
    assert unit_home != carried
    assert meiva.files.workspace_base() == carried / "workspaces" / "5"
    meiva.files.write("note.txt", "hi")
    assert (carried / "workspaces" / "5" / "note.txt").read_text() == "hi"
    assert meiva.files.agent_workspace(7) == carried / "workspaces" / "7"


# meiva:note
# `agent_workspace` is the SDK's internal exit to the workspace directory, not a capability of the
# agent: the names `meiva.files` exports to the agent must never include it.
def test_agent_workspace_is_not_exported_to_the_agent() -> None:
    assert "agent_workspace" not in meiva.files.__all_for_meiva__


# meiva:note
# The base for a context sits under the two homes that context carries, whatever the process
# environment names: with an identity it is that agent's workspace, before one the user's home.
def test_the_workspace_base_of_a_context_follows_the_homes_it_carries(tmp_path: Path) -> None:
    meiva_home, user_home = tmp_path / "meiva", tmp_path / "user"
    identity = AgentIdentity(agent_id=7, owns_loop=True)
    agent = MeivaContext(identity=identity, meiva_home=meiva_home, user_home=user_home)
    assert meiva.files.workspace_base_for(agent) == meiva_home / "workspaces" / "7"
    bare = MeivaContext(meiva_home=meiva_home, user_home=user_home)
    assert meiva.files.workspace_base_for(bare) == user_home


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
    """`~/foo.txt` goes through expanduser → `$HOME/foo.txt` — tilde always points to home,
    unaffected by workspace resolution."""
    (default_home / "tilde.txt").write_text("via tilde")
    assert meiva.files.read("~/tilde.txt") == "via tilde"


def test_system_cwd_does_not_affect_relative_path(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Relative path always goes to workspace, independent of system cwd.

    Differential test: `<workspace>/config.txt` and `other_cwd/config.txt` have different content,
    switch system cwd to `other_cwd`, verify `read("config.txt")` gets the workspace copy.
    """
    workspace.mkdir(parents=True)
    (workspace / "config.txt").write_text("from-workspace")

    other_cwd = tmp_path / "other"
    other_cwd.mkdir()
    (other_cwd / "config.txt").write_text("from-other-cwd")

    monkeypatch.chdir(other_cwd)  # system cwd = other_cwd
    assert meiva.files.read("config.txt") == "from-workspace"


def test_absolute_path_unaffected_by_workspace(workspace: Path, tmp_path: Path) -> None:
    """Absolute paths are unchanged — passing `/full/path` reads that path, unrelated to workspace."""
    p = tmp_path / "abs.txt"
    p.write_text("abs content")
    assert meiva.files.read(str(p)) == "abs content"
    assert not (workspace / "abs.txt").exists()


# ── nested / binary / dir-target ─────────────────────────────────────────


def test_nested_relative_path_resolves_to_workspace(workspace: Path) -> None:
    """Nested relative path: `sub/foo.txt` → `<workspace>/sub/foo.txt`."""
    (workspace / "sub").mkdir(parents=True)
    (workspace / "sub" / "foo.txt").write_text("nested")
    assert meiva.files.read("sub/foo.txt") == "nested"


def test_nested_relative_missing_parent_creates_tree(workspace: Path) -> None:
    """When parent dir of a nested relative path (`<workspace>/sub`) does not exist, `write` recursively
    creates `<workspace>/sub` then writes — relative path also uses auto-mkdir."""
    # intentionally do not pre-create workspace itself, write recursively creates it too
    meiva.files.write("sub/foo.txt", "x")
    assert (workspace / "sub" / "foo.txt").read_text() == "x"


def test_read_binary_raises_unicode_decode_error(tmp_path: Path) -> None:
    """Binary file not utf-8, read should raise `UnicodeDecodeError` instead of silently
    returning replacement chars — the agent clearly knows "this is not text"."""
    p = tmp_path / "binary.bin"
    p.write_bytes(b"\xff\xfe\x00\x01\x02non-utf-8")
    with pytest.raises(UnicodeDecodeError):
        meiva.files.read(str(p))


def test_read_directory_raises(tmp_path: Path) -> None:
    """`read(dir)` → `IsADirectoryError` (Path.read_text behavior, clearly documented)."""
    d = tmp_path / "subdir"
    d.mkdir()
    with pytest.raises(IsADirectoryError):
        meiva.files.read(str(d))


# ── append ───────────────────────────────────────────────────────────────


def test_append_to_existing_file(tmp_path: Path) -> None:
    """append does not overwrite; content is added to the end."""
    p = tmp_path / "log.txt"
    meiva.files.write(str(p), "line1\n")
    meiva.files.append(str(p), "line2\n")
    meiva.files.append(str(p), "line3\n")
    assert meiva.files.read(str(p)) == "line1\nline2\nline3\n"


def test_append_auto_creates_file(tmp_path: Path) -> None:
    """Aligned with unix `>>` behavior: file doesn't exist → auto-create then append. Consistent
    with write behavior (both auto-create file)."""
    p = tmp_path / "new.txt"
    assert not p.exists()
    meiva.files.append(str(p), "first content\n")
    assert meiva.files.read(str(p)) == "first content\n"


def test_append_creates_missing_parents(tmp_path: Path) -> None:
    """parent dir missing → recursively mkdir then append (consistent with write, both auto-mkdir)."""
    target = tmp_path / "a" / "b" / "c" / "log.txt"
    assert not target.parent.exists()
    meiva.files.append(str(target), "x")
    assert target.read_text() == "x"


def test_append_directory_target_raises(tmp_path: Path) -> None:
    """`append(dir, ...)` → IsADirectoryError (open("a", <dir>) behavior)."""
    d = tmp_path / "subdir"
    d.mkdir()
    with pytest.raises(IsADirectoryError):
        meiva.files.append(str(d), "x")


def test_append_relative_resolves_to_workspace(workspace: Path) -> None:
    """`append("foo.txt", ...)` → writes to `<workspace>/foo.txt`."""
    meiva.files.write("hello.txt", "hi\n")
    meiva.files.append("hello.txt", "more\n")
    assert (workspace / "hello.txt").read_text() == "hi\nmore\n"


def test_append_utf8_encoding(tmp_path: Path) -> None:
    """append uses utf-8 (consistent with read/write)."""
    p = tmp_path / "cn.txt"
    meiva.files.write(str(p), "\u4f60\u597d")
    meiva.files.append(str(p), " \u4e16\u754c")
    assert meiva.files.read(str(p)) == "\u4f60\u597d \u4e16\u754c"


# ── edit ────────────────────────────────────────────────────────────────


def test_edit_single_replace(tmp_path: Path) -> None:
    """edit replaces a single occurrence of old, other content unchanged."""
    p = tmp_path / "code.py"
    meiva.files.write(str(p), "x = 1\ny = 2\nz = 3\n")
    meiva.files.edit(str(p), "y = 2", "y = 200")
    assert meiva.files.read(str(p)) == "x = 1\ny = 200\nz = 3\n"


def test_edit_keeps_the_permission_bits_of_the_file(tmp_path: Path) -> None:
    target = tmp_path / "script.sh"
    target.write_text("#!/bin/sh\n")
    target.chmod(0o750)
    meiva.files.edit(str(target), "sh", "bash")
    assert target.stat().st_mode & 0o777 == 0o750


def test_edit_through_a_symlink_updates_the_file_it_points_at(tmp_path: Path) -> None:
    real = tmp_path / "real.txt"
    real.write_text("old")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    meiva.files.edit(str(link), "old", "new")
    assert link.is_symlink() and real.read_text() == "new"
    assert _leftovers(tmp_path) == ["link.txt", "real.txt"]


def test_edit_writes_utf8_and_keeps_newlines(tmp_path: Path) -> None:
    target = tmp_path / "u.txt"
    target.write_bytes("héllo\n\nold ✓\n".encode())
    meiva.files.edit(str(target), "old", "néw")
    assert target.read_bytes() == "héllo\n\nnéw ✓\n".encode()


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


def test_edit_multiline_replace(tmp_path: Path) -> None:
    """edit supports multiline old / new."""
    p = tmp_path / "code.py"
    meiva.files.write(str(p), "before\nfoo\nbar\nafter\n")
    meiva.files.edit(str(p), "foo\nbar", "BAZ")
    assert meiva.files.read(str(p)) == "before\nBAZ\nafter\n"


def test_edit_old_not_found_raises(tmp_path: Path) -> None:
    """old not found → ValueError (fail-fast, no silent no-op)."""
    p = tmp_path / "f.txt"
    meiva.files.write(str(p), "hello\n")
    with pytest.raises(ValueError, match="old not found"):
        meiva.files.edit(str(p), "nonexistent", "new")
    assert meiva.files.read(str(p)) == "hello\n"  # file unchanged


def test_edit_old_not_found_includes_fuzzy_hint(tmp_path: Path) -> None:
    """Near-miss (whitespace drift) → error message includes closest match + diff."""
    p = tmp_path / "f.txt"
    meiva.files.write(
        str(p),
        "def foo():\n    return self._cache[key]\n\n\ndef bar():\n    return None\n",
    )
    # `old` differs from the file by extra spaces inside `[ key ]`
    with pytest.raises(ValueError) as excinfo:
        meiva.files.edit(
            str(p),
            old="def foo():\n    return self._cache[ key ]\n",
            new="def foo():\n    return self._cache.get(key)\n",
        )
    msg = str(excinfo.value)
    assert "old not found" in msg
    assert "Closest match at lines" in msg
    # Diff should mention the actual line's whitespace
    assert "[key]" in msg


def test_edit_old_not_found_no_hint_when_nothing_close(tmp_path: Path) -> None:
    """No remotely-similar window → error stays clean (no misleading hint)."""
    p = tmp_path / "f.txt"
    meiva.files.write(str(p), "completely unrelated content\n")
    with pytest.raises(ValueError) as excinfo:
        meiva.files.edit(str(p), old="from xyz import abc\nresult = abc()\n", new="x")
    assert "Closest match" not in str(excinfo.value)


def test_edit_old_not_found_old_longer_than_file(tmp_path: Path) -> None:
    """`old` larger than the file → no hint (no possible window)."""
    p = tmp_path / "f.txt"
    meiva.files.write(str(p), "one line\n")
    with pytest.raises(ValueError) as excinfo:
        meiva.files.edit(str(p), old="line A\nline B\nline C\n", new="x")
    assert "Closest match" not in str(excinfo.value)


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


def test_edit_replace_all_zero_match_still_raises(tmp_path: Path) -> None:
    """replace_all=True but old appears 0 times → still raise (fail-fast)."""
    p = tmp_path / "f.txt"
    meiva.files.write(str(p), "hello\n")
    with pytest.raises(ValueError, match="old not found"):
        meiva.files.edit(str(p), "missing", "new", replace_all=True)


def test_edit_missing_file_raises(tmp_path: Path) -> None:
    """edit on non-existent file → FileNotFoundError."""
    with pytest.raises(FileNotFoundError):
        meiva.files.edit(str(tmp_path / "nope.txt"), "a", "b")


def test_edit_directory_target_raises(tmp_path: Path) -> None:
    """`edit(dir, ...)` → IsADirectoryError (read_text on dir)."""
    d = tmp_path / "subdir"
    d.mkdir()
    with pytest.raises(IsADirectoryError):
        meiva.files.edit(str(d), "a", "b")


def test_edit_relative_resolves_to_workspace(workspace: Path) -> None:
    """`edit("foo.txt", ...)` → edits `<workspace>/foo.txt`."""
    meiva.files.write("f.txt", "alpha\n")
    meiva.files.edit("f.txt", "alpha", "beta")
    assert (workspace / "f.txt").read_text() == "beta\n"


# ── glob ────────────────────────────────────────────────────────────────


def test_glob_basic_star(workspace: Path) -> None:
    """`glob("*.txt")` lists all .txt files under workspace."""
    workspace.mkdir(parents=True)
    (workspace / "a.txt").write_text("")
    (workspace / "b.txt").write_text("")
    (workspace / "c.md").write_text("")
    got = meiva.files.glob("*.txt")
    assert [p.name for p in got] == ["a.txt", "b.txt"]


def test_glob_recursive(workspace: Path) -> None:
    """`**` recursive: lists matching files in subdirectories."""
    workspace.mkdir(parents=True)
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


def test_glob_no_match_returns_empty(workspace: Path) -> None:
    """pattern doesn't match → returns empty list, no exception thrown (unlike read/write, glob tolerates empty)."""
    assert meiva.files.glob("*.nonexistent") == []


def test_glob_absolute_pattern(tmp_path: Path) -> None:
    """Absolute path pattern does not go through $HOME."""
    (tmp_path / "a.txt").write_text("")
    (tmp_path / "b.txt").write_text("")
    got = meiva.files.glob(str(tmp_path / "*.txt"))
    assert sorted(p.name for p in got) == ["a.txt", "b.txt"]


def test_glob_returns_sorted_paths(workspace: Path) -> None:
    """Returned list is lexicographically sorted (deterministic)."""
    workspace.mkdir(parents=True)
    for name in ["zebra.md", "alpha.md", "midnight.md"]:
        (workspace / name).write_text("")
    got = meiva.files.glob("*.md")
    assert [p.name for p in got] == ["alpha.md", "midnight.md", "zebra.md"]


def test_glob_returns_path_objects(workspace: Path) -> None:
    """Returns `Path` not str — agent can use .name / .parent / .suffix / pass to read."""
    workspace.mkdir(parents=True)
    (workspace / "x.txt").write_text("content")
    got = meiva.files.glob("x.txt")
    assert len(got) == 1
    assert isinstance(got[0], Path)
    assert got[0].is_absolute()
    assert meiva.files.read(str(got[0])) == "content"


# ── PermissionError (cross-function) ──────────────────────────────────────────────


@_skip_if_root
def test_read_permission_denied_raises(tmp_path: Path) -> None:
    """file mode 000 → PermissionError."""
    p = tmp_path / "locked.txt"
    p.write_text("secret")
    p.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            meiva.files.read(str(p))
    finally:
        p.chmod(0o644)


@_skip_if_root
def test_write_permission_denied_raises(tmp_path: Path) -> None:
    """parent dir with no write permission → PermissionError. Uses a readonly parent dir instead
    of chmod file (Path.write_text's overwrite path first unlinks then opens, triggering permission
    at different times)."""
    d = tmp_path / "readonly_dir"
    d.mkdir()
    d.chmod(0o555)
    try:
        with pytest.raises(PermissionError):
            meiva.files.write(str(d / "new.txt"), "x")
    finally:
        d.chmod(0o755)


@_skip_if_root
def test_append_permission_denied_raises(tmp_path: Path) -> None:
    """parent dir with no write permission → PermissionError (append on new file needs create perm)."""
    d = tmp_path / "readonly_dir"
    d.mkdir()
    d.chmod(0o555)
    try:
        with pytest.raises(PermissionError):
            meiva.files.append(str(d / "new.txt"), "x")
    finally:
        d.chmod(0o755)


@_skip_if_root
def test_edit_permission_denied_raises(tmp_path: Path) -> None:
    """edit write stage with file lacking write permission → PermissionError (file mode 0o444)."""
    p = tmp_path / "f.txt"
    p.write_text("hello")
    p.chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            meiva.files.edit(str(p), "hello", "world")
    finally:
        p.chmod(0o644)


@_skip_if_root
def test_delete_permission_denied_raises(tmp_path: Path) -> None:
    """parent dir with no write permission → PermissionError (unlink needs parent w)."""
    d = tmp_path / "readonly_dir"
    d.mkdir()
    target = d / "victim.txt"
    target.write_text("x")
    d.chmod(0o555)
    try:
        with pytest.raises(PermissionError):
            meiva.files.delete(str(target))
    finally:
        d.chmod(0o755)
