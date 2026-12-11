from __future__ import annotations

import os
import shutil
import socket
import stat
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

import loguru
import pytest

from base.host import private_storage
from base.log import logger


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_private_opener_leaves_hard_link_untouched(tmp_path: Path) -> None:
    original = tmp_path / "original"
    _ = original.write_text("original content")
    original.chmod(0o644)
    link = tmp_path / "linked.jsonl"
    link.hardlink_to(original)

    with (
        pytest.raises(OSError, match="unshared file"),
        open(link, "w", opener=private_storage.open_private_file),
    ):
        pytest.fail("the private opener accepted a hard link")

    assert original.read_text() == "original content"
    assert _mode(original) == 0o644


def _format_summary(kwargs: dict[str, object]) -> str:
    return (
        f"private storage convergence skipped {kwargs['n']} node(s) under {kwargs['path']} "
        f"(symlink={kwargs['symlinks']}, foreign_owned={kwargs['foreign_owned']}, "
        f"non_regular={kwargs['non_regular']}, permission_denied={kwargs['permission_denied']}; "
        f"pruned dirs not descended={kwargs['pruned_dirs']}) "
        f"— first: {kwargs['examples']}"
    )


class _Captured:
    def __init__(self, cleanup: Callable[[Callable[[], object]], None]) -> None:
        self.debugs: list[tuple[str, dict[str, object]]] = []
        self.warnings: list[tuple[str, dict[str, object]]] = []
        sink_id = logger.add(self._sink, level="DEBUG")
        cleanup(lambda: logger.remove(sink_id))

    def _sink(self, message: loguru.Message) -> None:
        record = message.record
        extra: dict[str, object] = {
            str(k): v for k, v in record["extra"].items() if k != "agent_id"
        }
        level = record["level"].name
        text = record["message"]
        if level == "DEBUG":
            self.debugs.append((text, extra))
        elif level == "WARNING":
            self.warnings.append((text, extra))


def test_converge_skips_foreign_nodes(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    target = tmp_path / "tree"
    ours_dir = target / "ours"
    ours_dir.mkdir(parents=True)
    ours_dir.chmod(0o755)
    cap = _Captured(request.addfinalizer)
    skips = private_storage.SkipReport()
    private_storage.converge_child(ours_dir, skips, euid=os.geteuid())

    foreign_file = ours_dir / "secret"
    foreign_file.write_bytes(b"secret")
    foreign_file.chmod(0o400)
    foreign_dir = target / "foreign"
    foreign_dir.mkdir()
    foreign_dir.chmod(0o500)
    foreign_euid = os.geteuid() + 1
    private_storage.converge_child(foreign_file, skips, euid=foreign_euid)
    private_storage.converge_child(foreign_dir, skips, euid=foreign_euid)
    private_storage.report_skips(target, skips)

    assert _mode(foreign_file) == 0o400
    assert _mode(foreign_dir) == 0o500
    assert _mode(ours_dir) == 0o700
    assert {(message, str(kwargs["path"])) for message, kwargs in cap.debugs} == {
        (
            f"private storage convergence skipped foreign-owned path {foreign_file}",
            str(foreign_file),
        ),
        (f"private storage convergence skipped foreign-owned path {foreign_dir}", str(foreign_dir)),
    }
    assert len(cap.warnings) == 1
    message, kwargs = cap.warnings[0]
    assert message == _format_summary(kwargs)
    assert kwargs["n"] == 2
    assert kwargs["foreign_owned"] == 2
    assert kwargs["symlinks"] == 0
    assert kwargs["non_regular"] == 0
    assert kwargs["pruned_dirs"] == 0
    examples = str(kwargs["examples"])
    assert str(foreign_file) in examples and str(foreign_dir) in examples


# meiva:note
# Linux gives a file's owner no way to make its own chmod fail, so the refusal is made with
# the macOS user-immutable flag, which answers `chmod` with EPERM.
# The subject exists only on a macOS host, hence the `requires_host` mark on its tests.
def _make_chmod_refuse(path: Path, request: pytest.FixtureRequest) -> None:
    subprocess.run(["chflags", "uchg", str(path)], check=True)  # noqa: S603
    request.addfinalizer(
        lambda: subprocess.run(["chflags", "nouchg", str(path)], check=True)  # noqa: S603
    )


@pytest.mark.requires_host("darwin")
def test_converge_skips_a_node_the_os_refuses_to_chmod(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    guarded = tree / "Bundle.app"
    guarded.mkdir(parents=True)
    guarded.chmod(0o755)
    sibling = tree / "sibling"
    sibling.mkdir()
    sibling.chmod(0o755)
    _make_chmod_refuse(guarded, request)
    cap = _Captured(request.addfinalizer)

    private_storage.converge_private_tree(tree, euid=os.geteuid())

    assert _mode(guarded) == 0o755
    assert _mode(sibling) == 0o700
    assert _mode(tree) == 0o700
    assert [message for message, _ in cap.debugs] == [
        f"private storage convergence skipped permission-denied path {guarded}"
    ]
    assert len(cap.warnings) == 1
    message, kwargs = cap.warnings[0]
    assert message == _format_summary(kwargs)
    assert kwargs["n"] == 1
    assert kwargs["permission_denied"] == 1
    assert f"{guarded} (permission-denied)" in str(kwargs["examples"])


@pytest.mark.requires_host("darwin")
def test_converge_still_raises_when_the_tree_root_refuses_chmod(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    tree.chmod(0o755)
    _make_chmod_refuse(tree, request)

    with pytest.raises(PermissionError):
        private_storage.converge_private_tree(tree, euid=os.geteuid())


def test_private_file_repairs_mode_drift(tmp_path: Path) -> None:
    target = tmp_path / "secret"
    target.write_bytes(b"secret")
    target.chmod(0o644)

    private_storage.ensure_private_file(target)

    assert target.read_bytes() == b"secret"
    assert _mode(target) == 0o600


def test_private_file_preserves_owner_execute_permission(tmp_path: Path) -> None:
    target = tmp_path / "hook"
    target.write_text("#!/bin/sh\nexit 0\n")
    target.chmod(0o744)

    private_storage.ensure_private_file(target)

    assert _mode(target) == 0o700


def test_private_tree_recursively_repairs_existing_mode_drift(tmp_path: Path) -> None:
    root = tmp_path / "private"
    nested = root / "agent" / "artifacts"
    nested.mkdir(parents=True)
    payload = nested / "result.txt"
    payload.write_text("secret")
    for directory in (root, root / "agent", nested):
        directory.chmod(0o755)
    payload.chmod(0o644)

    assert private_storage.converge_private_tree(root, euid=os.geteuid()) == root

    assert _mode(root) == 0o700
    assert _mode(root / "agent") == 0o700
    assert _mode(nested) == 0o700
    assert _mode(payload) == 0o600


def test_private_tree_skips_nested_symlink(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    root = tmp_path / "private"
    root.mkdir()
    target = tmp_path / "outside"
    target.mkdir()
    target.chmod(0o755)
    link = root / "link"
    link.symlink_to(target, target_is_directory=True)
    cap = _Captured(request.addfinalizer)

    assert private_storage.converge_private_tree(root, euid=os.geteuid()) == root

    assert link.is_symlink()
    assert _mode(target) == 0o755
    assert cap.debugs == [
        (f"private storage convergence skipped symlink {link}", {"path": link}),
    ]
    expected_kwargs: dict[str, object] = {
        "n": 1,
        "path": root,
        "symlinks": 1,
        "foreign_owned": 0,
        "non_regular": 0,
        "permission_denied": 0,
        "pruned_dirs": 0,
        "examples": f"{link} (symlink)",
    }
    assert cap.warnings == [
        (
            _format_summary(expected_kwargs),
            expected_kwargs,
        )
    ]


def test_private_write_replaces_existing_content_without_permissive_intermediate(
    tmp_path: Path,
) -> None:
    target = tmp_path / "secret"
    target.write_bytes(b"old")
    target.chmod(0o644)

    private_storage.write_private_bytes(target, b"new")

    assert target.read_bytes() == b"new"
    assert _mode(target) == 0o600
    assert list(tmp_path.glob(".*.tmp")) == []


def test_private_write_cleans_up_temp_file_when_replace_fails(
    tmp_path: Path,
) -> None:
    existing = tmp_path / "secret"
    existing.write_bytes(b"old-complete")
    with pytest.raises(FileExistsError):
        private_storage.create_private_bytes(existing, b"new-complete")
    assert existing.read_bytes() == b"old-complete"
    assert list(tmp_path.glob(".*.tmp")) == []

    directory_target = tmp_path / "dir-target"
    directory_target.mkdir()
    with pytest.raises(IsADirectoryError):
        private_storage.write_private_bytes(directory_target, b"new-complete")
    assert directory_target.is_dir()
    assert list(tmp_path.glob(".*.tmp")) == []


def test_converge_skips_foreign_owned_root(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    root = tmp_path / "private"
    root.mkdir()
    root.chmod(0o755)
    child = root / "secret"
    child.write_bytes(b"secret")
    child.chmod(0o644)
    cap = _Captured(request.addfinalizer)

    assert private_storage.converge_private_tree(root, euid=os.geteuid() + 1) == root

    assert _mode(root) == 0o755
    assert _mode(child) == 0o644
    assert cap.warnings == [
        (f"private storage convergence skipped foreign-owned path {root}", {"path": root})
    ]
    assert cap.debugs == []


def test_private_tree_skips_live_unix_socket(request: pytest.FixtureRequest) -> None:
    root = Path(tempfile.mkdtemp(prefix="meiva-converge-", dir="/tmp"))
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        root.chmod(0o755)
        payload = root / "result.txt"
        payload.write_text("secret")
        payload.chmod(0o644)
        socket_path = root / "app.sock"
        server.bind(str(socket_path))
        cap = _Captured(request.addfinalizer)

        assert private_storage.converge_private_tree(root, euid=os.geteuid()) == root

        assert stat.S_ISSOCK(socket_path.lstat().st_mode)
        assert _mode(root) == 0o700
        assert _mode(payload) == 0o600
        assert cap.debugs == [
            (
                f"private storage convergence skipped non-regular file {socket_path}",
                {"path": socket_path},
            ),
        ]
        expected_kwargs: dict[str, object] = {
            "n": 1,
            "path": root,
            "symlinks": 0,
            "foreign_owned": 0,
            "non_regular": 1,
            "permission_denied": 0,
            "pruned_dirs": 0,
            "examples": f"{socket_path} (non-regular)",
        }
        assert cap.warnings == [
            (
                _format_summary(expected_kwargs),
                expected_kwargs,
            )
        ]
    finally:
        server.close()
        shutil.rmtree(root)


def test_private_tree_skips_fifo(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    root = tmp_path / "private"
    root.mkdir()
    fifo = root / "queue"
    os.mkfifo(fifo)
    cap = _Captured(request.addfinalizer)

    assert private_storage.converge_private_tree(root, euid=os.geteuid()) == root

    assert stat.S_ISFIFO(fifo.lstat().st_mode)
    assert _mode(root) == 0o700
    assert cap.debugs == [
        (f"private storage convergence skipped non-regular file {fifo}", {"path": fifo}),
    ]
    expected_kwargs: dict[str, object] = {
        "n": 1,
        "path": root,
        "symlinks": 0,
        "foreign_owned": 0,
        "non_regular": 1,
        "permission_denied": 0,
        "pruned_dirs": 0,
        "examples": f"{fifo} (non-regular)",
    }
    assert cap.warnings == [
        (
            _format_summary(expected_kwargs),
            expected_kwargs,
        )
    ]


def test_converge_does_not_descend_node_modules(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    root = tmp_path / "private"
    modules = root / "pkg" / "node_modules"
    inner = modules / "dep"
    inner.mkdir(parents=True)
    payload = inner / "index.js"
    payload.write_bytes(b"module.exports = {};\n")
    payload.chmod(0o644)
    (inner / "linked").symlink_to(inner / "index.js")
    fifo = inner / "queue"
    os.mkfifo(fifo)
    top = root / "keep.txt"
    top.write_bytes(b"secret")
    top.chmod(0o644)
    cap = _Captured(request.addfinalizer)

    assert private_storage.converge_private_tree(root, euid=os.geteuid()) == root

    assert _mode(modules) == 0o700
    assert _mode(payload) == 0o644
    assert _mode(top) == 0o600
    assert cap.debugs == []
    assert cap.warnings == []
    assert private_storage.scan_non_regular_nodes(root, euid=os.geteuid()) == []


@pytest.mark.parametrize(
    "dirname",
    [".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".next"],
)
def test_converge_prunes_virtualenv_and_tool_cache_subtrees_after_sealing_root(
    request: pytest.FixtureRequest, tmp_path: Path, dirname: str
) -> None:
    root = tmp_path / "tree"
    pruned = root / "agent-1" / dirname
    inner = pruned / "nested"
    inner.mkdir(parents=True)
    pruned.chmod(0o755)
    wheel_file = inner / "artifact.py"
    wheel_file.write_text("x = 1\n")
    wheel_file.chmod(0o644)
    (inner / "python").symlink_to(wheel_file)
    os.mkfifo(inner / "pipe")
    cap = _Captured(request.addfinalizer)

    assert private_storage.converge_private_tree(root, euid=os.geteuid()) == root

    assert _mode(root) == 0o700
    assert _mode(root / "agent-1") == 0o700
    assert _mode(pruned) == 0o700
    assert _mode(wheel_file) == 0o644
    assert cap.debugs == []
    assert cap.warnings == []
    assert private_storage.scan_non_regular_nodes(root, euid=os.geteuid()) == []


def test_converge_workspaces_never_descends_into_workspace_internals(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    root = tmp_path / "workspaces"
    agent_ws = root / "agent-1"
    sub_dir = agent_ws / "large_repo"
    sub_dir.mkdir(parents=True)
    agent_ws.chmod(0o755)
    sub_dir.chmod(0o755)
    file_in_sub = sub_dir / "code.py"
    file_in_sub.write_text("print('hi')\n")
    file_in_sub.chmod(0o644)
    cap = _Captured(request.addfinalizer)

    assert private_storage.converge_private_tree(root, euid=os.geteuid()) == root

    assert _mode(root) == 0o700
    assert _mode(agent_ws) == 0o700
    assert _mode(sub_dir) == 0o755
    assert _mode(file_in_sub) == 0o644
    assert cap.debugs == []
    assert cap.warnings == []
    assert private_storage.scan_non_regular_nodes(root, euid=os.geteuid()) == []


def test_symlinked_pruned_dirname_is_still_skipped_without_following(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    root = tmp_path / "workspaces"
    root.mkdir()
    outside = tmp_path / "shared-venv"
    outside.mkdir()
    outside.chmod(0o755)
    link = root / ".venv"
    link.symlink_to(outside, target_is_directory=True)
    cap = _Captured(request.addfinalizer)

    assert private_storage.converge_private_tree(root, euid=os.geteuid()) == root

    assert link.is_symlink()
    assert _mode(outside) == 0o755
    assert len(cap.warnings) == 1
    assert cap.warnings[0][1]["symlinks"] == 1
    assert cap.warnings[0][1]["pruned_dirs"] == 0


def test_summary_caps_examples_and_counts_every_skip(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    root = tmp_path / "private"
    root.mkdir()
    links: list[Path] = []
    for index in reversed(range(5)):
        link = root / f"link{index}"
        link.symlink_to(tmp_path / "missing-target")
        links.append(link)
    links.sort()
    cap = _Captured(request.addfinalizer)

    assert private_storage.converge_private_tree(root, euid=os.geteuid()) == root

    assert len(cap.warnings) == 1
    message, kwargs = cap.warnings[0]
    assert message == _format_summary(kwargs)
    assert kwargs["n"] == 5
    assert kwargs["symlinks"] == 5
    assert kwargs["examples"] == (
        f"{links[0]} (symlink); {links[1]} (symlink); {links[2]} (symlink); …"
    )


def test_scan_non_regular_nodes_matches_what_converge_skips(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    root = tmp_path / "private"
    nested = root / "agent"
    nested.mkdir(parents=True)
    (nested / "result.txt").write_text("secret")
    fifo = nested / "queue"
    os.mkfifo(fifo)
    target = tmp_path / "outside"
    target.mkdir()
    (root / "link").symlink_to(target, target_is_directory=True)

    assert private_storage.scan_non_regular_nodes(root, euid=os.geteuid()) == [fifo]

    cap = _Captured(request.addfinalizer)
    assert private_storage.converge_private_tree(root, euid=os.geteuid()) == root
    assert (
        f"private storage convergence skipped non-regular file {fifo}",
        {"path": fifo},
    ) in cap.debugs
    assert len(cap.warnings) == 1
    assert cap.warnings[0][1]["symlinks"] == 1
    assert cap.warnings[0][1]["non_regular"] == 1
    assert cap.warnings[0][1]["n"] == 2


def test_scan_non_regular_nodes_missing_root_is_empty(tmp_path: Path) -> None:
    assert private_storage.scan_non_regular_nodes(tmp_path / "absent", euid=os.geteuid()) == []


def test_scan_non_regular_nodes_does_not_follow_a_symlinked_root(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    os.mkfifo(target / "queue")
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)

    assert private_storage.scan_non_regular_nodes(link, euid=os.geteuid()) == []


def test_private_tree_root_problem_matches_converges_refusals(tmp_path: Path) -> None:
    root = tmp_path / "root"
    assert private_storage.private_tree_root_problem(root, euid=os.geteuid()) is None

    root.write_text("file")
    assert (
        private_storage.private_tree_root_problem(root, euid=os.geteuid()) == "is not a directory"
    )

    root.unlink()
    target = tmp_path / "target"
    target.mkdir()
    root.symlink_to(target, target_is_directory=True)
    assert private_storage.private_tree_root_problem(root, euid=os.geteuid()) == "is a symlink"


def test_private_file_problem_matches_the_writer_refusal(tmp_path: Path) -> None:
    path = tmp_path / "marker"
    assert private_storage.private_file_problem(path) is None

    path.symlink_to(tmp_path / "elsewhere")
    assert private_storage.private_file_problem(path) == "is a symlink"


def test_private_file_problem_sees_a_fifo(tmp_path: Path) -> None:
    path = tmp_path / "marker"
    os.mkfifo(path)
    assert private_storage.private_file_problem(path) == "is not a regular file"


@pytest.mark.requires_host("darwin")
def test_converge_leaves_already_private_nodes_untouched_without_chmod(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    nested = tree / "agent"
    nested.mkdir(parents=True)
    tree.chmod(0o700)
    nested.chmod(0o700)
    secret = nested / "secret.txt"
    secret.write_text("already-private")
    secret.chmod(0o600)
    _make_chmod_refuse(nested, request)
    _make_chmod_refuse(secret, request)
    cap = _Captured(request.addfinalizer)

    private_storage.converge_private_tree(tree, euid=os.geteuid())

    assert _mode(nested) == 0o700
    assert _mode(secret) == 0o600
    assert cap.debugs == []
    assert cap.warnings == []
