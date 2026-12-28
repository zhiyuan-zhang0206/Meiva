from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

from base.native_process.loaded_commit import RELEASE_RECORD
from meiva_meta_harness.host_root.archive import build_release_archive

_REPO_ROOT = Path(__file__).resolve().parents[3]
_HOOK_SOURCE = _REPO_ROOT / "packaging" / "package_files.py"
_PACKAGE_DIRS = ("mh", "sdk", "mmh")


def _failing_git_env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "no-git-bin"
    bin_dir.mkdir(exist_ok=True)
    shim = bin_dir / "git"
    _ = shim.write_text("#!/bin/sh\necho 'git must not be called' >&2\nexit 99\n", encoding="utf-8")
    shim.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    return env


def _build_wheel(
    source_root: Path, pkg: str, out_dir: Path, *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "hatchling", "build", "-t", "wheel", "-d", str(out_dir)],
        cwd=source_root / "packaging" / pkg,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _wheel_payload_entries(out_dir: Path) -> tuple[Path, set[str]]:
    wheels = list(out_dir.glob("*.whl"))
    assert len(wheels) == 1, f"expected 1 wheel in {out_dir}, got {wheels}"
    with zipfile.ZipFile(wheels[0]) as zf:
        entries = {name for name in zf.namelist() if ".dist-info/" not in name}
    return wheels[0], entries


def _write_minimal_mh_source(root: Path) -> None:
    (root / "meiva_harness").mkdir(parents=True)
    _ = (root / "meiva_harness" / "tracked.py").write_text("x = 1\n", encoding="utf-8")
    _ = (root / "LICENSE").write_text("Apache-2.0\n", encoding="utf-8")
    pkg_dir = root / "packaging" / "mh"
    pkg_dir.mkdir(parents=True)
    _ = shutil.copy2(_HOOK_SOURCE, root / "packaging" / "package_files.py")
    _ = (pkg_dir / "pyproject.toml").write_text(
        "[project]\n"
        'name = "meiva-harness"\n'
        'version = "1.0.0"\n'
        'requires-python = ">=3.12"\n'
        "[build-system]\n"
        'requires = ["hatchling"]\n'
        'build-backend = "hatchling.build"\n'
        "[tool.hatch.build.targets.wheel]\n"
        "bypass-selection = true\n"
        "[tool.hatch.build.hooks.custom]\n"
        'path = "../package_files.py"\n'
        'roots = ["meiva_harness"]\n',
        encoding="utf-8",
    )


def test_release_archive_builds_identical_wheels_without_git(tmp_path: Path) -> None:
    archive_path = tmp_path / "release.tar.gz"
    _ = build_release_archive(_REPO_ROOT, "HEAD", archive_path)
    source_root = tmp_path / "extracted"
    with tarfile.open(archive_path, "r:gz") as archive:
        archive.extractall(source_root, filter="data")
    assert not (source_root / ".git").exists()
    assert (source_root / RELEASE_RECORD).is_file()

    # Copy the working-tree build hook so pre-merge runs exercise the fix on HEAD's archive.
    _ = shutil.copy2(_HOOK_SOURCE, source_root / "packaging" / "package_files.py")

    # Generated Python bytecode and macOS metadata must not leak when walking the archive.
    cache_dir = source_root / "meiva_harness" / "__pycache__"
    cache_dir.mkdir(parents=True)
    _ = (cache_dir / "junk.pyc").write_bytes(b"pyc")
    _ = (source_root / "meiva_harness" / "junk.pyc").write_bytes(b"pyc")
    _ = (source_root / "meiva_harness" / "junk.pyo").write_bytes(b"pyo")
    _ = (source_root / "meiva_harness" / ".DS_Store").write_bytes(b"ds")

    no_git_env = _failing_git_env(tmp_path)
    for pkg in _PACKAGE_DIRS:
        git_out = tmp_path / f"git-{pkg}"
        git_res = _build_wheel(_REPO_ROOT, pkg, git_out)
        assert git_res.returncode == 0, git_res.stderr
        _, git_entries = _wheel_payload_entries(git_out)

        arch_out = tmp_path / f"archive-{pkg}"
        arch_res = _build_wheel(source_root, pkg, arch_out, env=no_git_env)
        assert arch_res.returncode == 0, arch_res.stderr
        arch_wheel, arch_entries = _wheel_payload_entries(arch_out)

        assert arch_entries == git_entries, f"wheel payload mismatch for packaging/{pkg}"
        if pkg == "sdk":
            assert RELEASE_RECORD in arch_entries
            with zipfile.ZipFile(arch_wheel) as zf:
                assert zf.read(RELEASE_RECORD) == (source_root / RELEASE_RECORD).read_bytes()


def test_without_git_and_without_release_record_fails_closed(tmp_path: Path) -> None:
    source = tmp_path / "uninitialized"
    _write_minimal_mh_source(source)

    res = _build_wheel(source, "mh", tmp_path / "out", env=_failing_git_env(tmp_path))
    assert res.returncode != 0
    assert ".git" in res.stderr
    assert RELEASE_RECORD in res.stderr


def test_git_checkout_still_excludes_untracked_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_minimal_mh_source(repo)
    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.name", "Meiva Test"],
        ["git", "config", "user.email", "test@meiva.invalid"],
        ["git", "add", "."],
        ["git", "commit", "-m", "initial"],
    ):
        _ = subprocess.run(cmd, cwd=repo, check=True, capture_output=True)  # noqa: S603

    _ = (repo / "meiva_harness" / "untracked.py").write_text("y = 2\n", encoding="utf-8")
    _ = (repo / RELEASE_RECORD).write_text(
        json.dumps(
            {
                "schema": "meiva-source-release/v1",
                "commit": "a" * 40,
                "code_version": 1,
                "committed_at": "2026-12-21T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    out_dir = tmp_path / "out"
    res = _build_wheel(repo, "mh", out_dir)
    assert res.returncode == 0, res.stderr
    _, entries = _wheel_payload_entries(out_dir)
    assert entries == {"meiva_harness/tracked.py", "meiva_harness/LICENSE"}


def test_cargo_toml_excluded_while_runtime_toml_is_included(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_minimal_mh_source(repo)
    crate = repo / "meiva_harness" / "rust_sample"
    crate.mkdir(parents=True)
    _ = (crate / "Cargo.toml").write_text('[package]\nname = "sample"\n', encoding="utf-8")
    _ = (crate / "runtime.toml").write_text("enabled = true\n", encoding="utf-8")
    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.name", "Meiva Test"],
        ["git", "config", "user.email", "test@meiva.invalid"],
        ["git", "add", "."],
        ["git", "commit", "-m", "initial"],
    ):
        _ = subprocess.run(cmd, cwd=repo, check=True, capture_output=True)  # noqa: S603

    git_out = tmp_path / "git-out"
    git_res = _build_wheel(repo, "mh", git_out)
    assert git_res.returncode == 0, git_res.stderr
    _, git_entries = _wheel_payload_entries(git_out)
    assert "meiva_harness/rust_sample/Cargo.toml" not in git_entries
    assert "meiva_harness/rust_sample/runtime.toml" in git_entries

    shutil.rmtree(repo / ".git")
    _ = (repo / RELEASE_RECORD).write_text(
        json.dumps(
            {
                "schema": "meiva-source-release/v1",
                "commit": "a" * 40,
                "code_version": 1,
                "committed_at": "2026-12-21T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    arch_out = tmp_path / "arch-out"
    arch_res = _build_wheel(repo, "mh", arch_out, env=_failing_git_env(tmp_path))
    assert arch_res.returncode == 0, arch_res.stderr
    _, arch_entries = _wheel_payload_entries(arch_out)
    assert arch_entries == git_entries


def test_packaging_pycache_does_not_break_uv_workspace(tmp_path: Path) -> None:
    archive_path = tmp_path / "release.tar.gz"
    _ = build_release_archive(_REPO_ROOT, "HEAD", archive_path)
    source_root = tmp_path / "extracted"
    with tarfile.open(archive_path, "r:gz") as archive:
        archive.extractall(source_root, filter="data")
    # Copy the working-tree manifest so pre-merge runs exercise the fix on HEAD's archive.
    _ = shutil.copy2(_REPO_ROOT / "pyproject.toml", source_root / "pyproject.toml")

    cache_dir = source_root / "packaging" / "__pycache__"
    cache_dir.mkdir(parents=True)
    _ = (cache_dir / "package_files.cpython-312.pyc").write_bytes(b"pyc")

    env = _failing_git_env(tmp_path)
    uv_cache = tmp_path / "uv-cache"
    uv_cache.mkdir()
    env["UV_CACHE_DIR"] = str(uv_cache)
    uv_bin = shutil.which("uv", path=env["PATH"])
    assert uv_bin is not None, "uv executable is required"
    # `uv tree --frozen --offline` validates `[tool.uv.workspace].members` against `uv.lock`
    # without fetching metadata for platform-specific direct wheel URLs (unlike `uv lock --check`).
    res = subprocess.run(  # noqa: S603
        [uv_bin, "tree", "--frozen", "--offline", "--no-config", "--project", str(source_root)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
