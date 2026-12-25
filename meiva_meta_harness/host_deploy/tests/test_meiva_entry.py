from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from meiva_meta_harness.host_deploy.fs_ops import atomic_symlink
from meiva_meta_harness.host_deploy.meiva_entry import (
    path_entry_link,
    point_path_entry,
    write_release_entry,
)


def _release(root: Path, name: str, marker: str) -> Path:
    release = root / "releases" / name
    console = release / ".venv/bin/meiva"
    console.parent.mkdir(parents=True)
    console.write_text(f"#!{sys.executable} -I\nprint({marker!r})\n", encoding="utf-8")
    console.chmod(0o700)
    _ = write_release_entry(release)
    return release


def test_the_entry_runs_its_own_release_through_the_path_link_and_follows_current(
    tmp_path: Path,
) -> None:
    host, user = tmp_path / "host", tmp_path / "user"
    first, second = _release(host, "rel-a", "release-a"), _release(host, "rel-b", "release-b")
    current = host / "current"
    link = path_entry_link(user)
    link.parent.mkdir(parents=True)
    link.write_text("#!/old/source/.venv/bin/python\n")  # the retired entry being replaced

    def run() -> str:
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        return subprocess.run(  # noqa: S603
            [str(link)], capture_output=True, text=True, check=True, env=env, cwd=tmp_path
        ).stdout.strip()

    atomic_symlink(current, first)
    assert point_path_entry(user, current) == link
    assert link.is_symlink() and run() == "release-a"

    atomic_symlink(current, second)
    assert run() == "release-b"  # no second link write: the PATH entry moves with `current`
    atomic_symlink(current, first)
    assert run() == "release-a"  # any switch of `current` moves it


def test_writing_the_entry_is_idempotent_and_executable(tmp_path: Path) -> None:
    release = _release(tmp_path, "rel", "release")
    script = write_release_entry(release)
    assert write_release_entry(release) == script
    assert os.access(script, os.X_OK)


def test_the_launcher_leaves_the_callers_working_directory_alone(tmp_path: Path) -> None:
    host, user, work = tmp_path / "host", tmp_path / "user", tmp_path / "elsewhere"
    release = _release(host, "rel-a", "unused")
    (release / ".venv/bin/meiva").write_text(
        f"#!{sys.executable} -I\nimport os\nprint(os.getcwd())\n", encoding="utf-8"
    )
    work.mkdir()
    atomic_symlink(host / "current", release)
    link = point_path_entry(user, host / "current")
    out = subprocess.run(  # noqa: S603
        [str(link)], capture_output=True, text=True, check=True, cwd=work
    ).stdout.strip()
    assert Path(out).resolve() == work.resolve()


# meiva:note
# `python -c` puts the working directory first on `sys.path`; without `-P` a `meiva_meta_harness/cli/` package in the
# caller's directory (a source checkout) would run instead of the release's own CLI.
def test_a_cli_package_in_the_working_directory_does_not_shadow_the_release(
    tmp_path: Path,
) -> None:
    host, user, checkout = tmp_path / "host", tmp_path / "user", tmp_path / "checkout"
    release = _release(host, "rel-a", "release-a")
    (checkout / "meiva_meta_harness" / "cli").mkdir(parents=True)
    (checkout / "meiva_meta_harness" / "cli" / "__init__.py").write_text("")
    (checkout / "meiva_meta_harness" / "cli" / "main.py").write_text(
        "def entry():\n    print('checkout')\n    return 0\n"
    )
    atomic_symlink(host / "current", release)
    link = point_path_entry(user, host / "current")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    out = subprocess.run(  # noqa: S603
        [str(link)], capture_output=True, text=True, check=True, cwd=checkout, env=env
    ).stdout.strip()
    assert out == "release-a"


def test_write_release_entry_prefers_staged_rust_meiva_binary(tmp_path: Path) -> None:
    release = _release(tmp_path, "rel-rust", "python-fallback")
    assert (release / "bin/meiva").readlink() == Path("../.venv/bin/meiva")

    rust_bin = release / "rust-bin/meiva"
    rust_bin.parent.mkdir(parents=True)
    _ = rust_bin.write_text("#!/bin/sh\necho rust\n", encoding="utf-8")
    rust_bin.chmod(0o755)
    entry = write_release_entry(release)
    assert entry == release / "bin/meiva"
    assert entry.readlink() == Path("../rust-bin/meiva")
