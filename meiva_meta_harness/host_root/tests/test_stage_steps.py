"""The default staging steps: a failed check leaves no release and switches nothing."""

from __future__ import annotations

import json
import os
import plistlib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from base.paths import harness_root
from meiva_meta_harness.host_deploy import (
    HostLayout,
    atomic_symlink,
)
from meiva_meta_harness.host_root.bridges import bridge_releases_dir
from meiva_meta_harness.host_root.config import RootConfig, load_root_config
from meiva_meta_harness.host_root.staging import (
    StagePruneSummary,
    default_stage_steps,
    run_default_prune_steps,
)

_SHA = "a" * 40


def _config(tmp_path: Path) -> RootConfig:
    host, data = tmp_path / "host", tmp_path / "data"
    host.mkdir()
    _ = (host / "host.json").write_text(
        json.dumps(
            {
                "node": "test",
                "cluster": "test",
                "meiva_harness_executable": str(harness_root(data) / "current/bin/meiva-harness"),
                "deploy": {
                    "python_bin": "/local/python",
                    "uv_bin": "/local/uv",
                    "host_label": "meiva.host.test",
                    "meiva_home": str(data),
                    "host": {"browser_session_db": str(host / "browser.sqlite3")},
                },
            }
        )
    )
    return load_root_config(host, user_home=tmp_path)


class _Build:
    """Stands in for uv and the staged interpreter."""

    def __init__(self, *, reported_sha: str = _SHA, failing: str = "") -> None:
        self.reported_sha = reported_sha
        self.failing = failing

    def __call__(
        self,
        argv: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        assert env is not None
        if self.failing and self.failing in " ".join(argv):
            return 1, "Invalid config field"
        if "sync" in argv:
            assert operation == DeployOperation.UV_PNPM
            venv = Path(env["UV_PROJECT_ENVIRONMENT"])
            (venv / "bin").mkdir(parents=True)
            (venv / "pyvenv.cfg").touch()
            (venv / "bin/python").touch()
            return 0, ""
        if "--version" in argv:
            return 0, f"Meiva Harness ARP 2 ({self.reported_sha})"
        return 0, ReleaseRecord(_SHA, 1, "2026-12-20T00:00:00Z").to_json()


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    record = ReleaseRecord(_SHA, 1, "2026-12-20T00:00:00Z")
    _ = (source / RELEASE_RECORD).write_text(record.to_json())
    return source


@pytest.mark.parametrize("reported_sha", [_SHA, "b" * 40])
def test_harness_stage_keeps_only_a_release_that_reports_its_commit(
    tmp_path: Path, reported_sha: str
) -> None:
    config = _config(tmp_path)
    release = harness_root(config.meiva_home) / "releases" / _SHA
    stage = default_stage_steps().stage_harness
    build = _Build(reported_sha=reported_sha)

    if reported_sha == _SHA:
        assert stage(_source(tmp_path), _SHA, config, build) == release
        assert release.is_dir()
    else:
        with pytest.raises(ValueError, match="MH version preflight failed"):
            _ = stage(_source(tmp_path), _SHA, config, build)
        assert not release.exists()
    assert not (harness_root(config.meiva_home) / "current").exists()


def test_host_stage_removes_a_release_that_fails_preflight(tmp_path: Path) -> None:
    config = _config(tmp_path)

    with pytest.raises(RuntimeError, match="Release preflight failed"):
        _ = default_stage_steps().stage_host(
            _source(tmp_path), "rel-bad", _SHA, config, _Build(failing="read_bootstrap_config")
        )

    assert not (config.host_home / "releases" / "rel-bad").exists()
    assert not (config.host_home / "current").exists()


@pytest.mark.parametrize("ours", [False, True])
def test_the_web_server_is_built_for_the_one_this_host_has_installed(
    tmp_path: Path, ours: bool
) -> None:
    config = _config(tmp_path)
    script = f"{config.host_home}/bin/web_entry.py" if ours else "/other/bin/web_entry.py"
    arguments = ["/old/interpreter", script, "--home", str(config.host_home)]
    config.agents_dir.mkdir(parents=True)
    _ = (config.agents_dir / "meiva.web.test.plist").write_bytes(
        plistlib.dumps({"Label": "meiva.web.test", "ProgramArguments": arguments})
    )
    build = default_stage_steps().stage_web_pools
    if ours:
        # As far as it gets without Node in `host.json`.
        with pytest.raises(ValueError, match="web deployment requires node_bin and pnpm_bin"):
            build(_source(tmp_path), config, _Build())
    else:
        build(_source(tmp_path), config, _Build())


_T0 = datetime(2026, 12, 25, 8, 0, 0, tzinfo=UTC)
_OBJ = TypeAdapter(dict[str, object])


def _config_with_keep(tmp_path: Path, *, keep_releases: int) -> RootConfig:
    host, data = tmp_path / "host", tmp_path / "data"
    host.mkdir(parents=True, exist_ok=True)
    _ = (host / "host.json").write_text(
        json.dumps(
            {
                "node": "host-a",
                "cluster": "test",
                "meiva_harness_executable": str(harness_root(data) / "current/bin/meiva-harness"),
                "deploy": {
                    "python_bin": "/local/python",
                    "uv_bin": "/local/uv",
                    "host_label": "meiva.host.host-a",
                    "meiva_home": str(data),
                    "keep_releases": keep_releases,
                    "host": {"browser_session_db": str(host / "browser.sqlite3")},
                },
            }
        )
    )
    return load_root_config(host, user_home=tmp_path)


def _seed_host_release(
    layout: HostLayout,
    rel: str,
    sha: str,
    *,
    pool: str,
    rust_pool: str | None = None,
    mtime: int,
) -> Path:
    rel_dir = layout.releases_dir / rel
    rel_dir.mkdir(parents=True, exist_ok=True)
    _ = (rel_dir / RELEASE_RECORD).write_text(
        ReleaseRecord(sha, 1, _T0.isoformat()).to_json(), encoding="utf-8"
    )
    modules = layout.host_home / "shared" / "node_modules" / pool / "node_modules"
    modules.mkdir(parents=True, exist_ok=True)
    web = rel_dir / "ui" / "web"
    web.mkdir(parents=True, exist_ok=True)
    (web / "node_modules").symlink_to(modules)
    if rust_pool is not None:
        rust_bin = layout.host_home / "shared" / "rust-builds" / rust_pool / "bin"
        rust_bin.mkdir(parents=True, exist_ok=True)
        _ = (rel_dir / ".meiva-rust-build").write_text(rust_pool, encoding="utf-8")
    os.utime(rel_dir, (mtime, mtime))
    return rel_dir


def _seed_online_prune_world(
    config: RootConfig,
    layout: HostLayout,
    *,
    sha_unused: str,
    sha_old: str,
    sha_prev: str,
    sha_cur: str,
) -> tuple[Path, Path, Path, Path]:
    _ = _seed_host_release(
        layout, "rel-old", sha_old, pool="pool-old", rust_pool="rust-old", mtime=1
    )
    prev_dir = _seed_host_release(
        layout, "rel-prev", sha_prev, pool="pool-prev", rust_pool="rust-prev", mtime=2
    )
    cur_dir = _seed_host_release(
        layout, "rel-cur", sha_cur, pool="pool-cur", rust_pool="rust-cur", mtime=3
    )
    (layout.host_home / "shared" / "node_modules" / "pool-orphan").mkdir(parents=True)
    (layout.host_home / "shared" / "rust-builds" / "rust-orphan").mkdir(parents=True)
    atomic_symlink(layout.previous_link, prev_dir)
    atomic_symlink(layout.current_link, cur_dir)

    bridges_dir = bridge_releases_dir(config.meiva_home)
    for rel, mtime in (("rel-old", 1), ("rel-prev", 2), ("rel-pinned", 3), ("rel-cur", 4)):
        entry = bridges_dir / rel
        entry.mkdir(parents=True)
        os.utime(entry, (mtime, mtime))
    config.agents_dir.mkdir(parents=True, exist_ok=True)
    pinned_py = bridges_dir / "rel-pinned" / ".venv" / "bin" / "python"
    pinned_py.parent.mkdir(parents=True)
    _ = pinned_py.write_text("#!/bin/sh\n", encoding="utf-8")
    _ = (config.agents_dir / "meiva.bridge.test.1.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": "meiva.bridge.test.1",
                "ProgramArguments": [str(pinned_py), "--unit-arg", "1"],
            }
        )
    )

    harness_releases = harness_root(config.meiva_home) / "releases"
    # Give sha_prev the oldest mtime to prove protection via host/previous beats mtime.
    for sha, mtime in ((sha_prev, 1), (sha_unused, 2), (sha_old, 3), (sha_cur, 4)):
        entry = harness_releases / sha
        entry.mkdir(parents=True)
        os.utime(entry, (mtime, mtime))
    atomic_symlink(harness_root(config.meiva_home) / "current", harness_releases / sha_cur)

    staging = layout.deploy_staging_dir
    staging.mkdir(parents=True, exist_ok=True)
    (staging / "root-stage-stale").mkdir()
    _ = (staging / "upload-stale.tar.gz").write_text("stale", encoding="utf-8")
    archive = staging / "upload-current.tar.gz"
    archive.touch()
    (staging / "root-stage-rel-new").mkdir()
    return bridges_dir, harness_releases, staging, archive


def _assert_pool_dirs(host_home: Path) -> None:
    pools = {p.name for p in (host_home / "shared" / "node_modules").iterdir()}
    assert pools == {"pool-prev", "pool-cur"}
    rust_pools = {p.name for p in (host_home / "shared" / "rust-builds").iterdir()}
    assert rust_pools == {"rust-prev", "rust-cur", "rust-new"}


def _assert_online_prune_fs(
    layout: HostLayout,
    bridges_dir: Path,
    harness_releases: Path,
    staging: Path,
    archive: Path,
    *,
    sha_unused: str,
    sha_old: str,
    sha_prev: str,
    sha_cur: str,
    sha_new: str,
) -> None:
    assert not (layout.releases_dir / "rel-old").exists()
    assert all((layout.releases_dir / kept).is_dir() for kept in ("rel-prev", "rel-cur", "rel-new"))
    _assert_pool_dirs(layout.host_home)
    assert not (bridges_dir / "rel-old").exists()
    assert all(
        (bridges_dir / kept).is_dir() for kept in ("rel-prev", "rel-pinned", "rel-cur", "rel-new")
    )
    assert not (harness_releases / sha_unused).exists()
    assert not (harness_releases / sha_old).exists()
    assert all((harness_releases / kept).is_dir() for kept in (sha_prev, sha_cur, sha_new))
    assert not (staging / "root-stage-stale").exists()
    assert not (staging / "upload-stale.tar.gz").exists()
    assert archive.is_file()
    assert (staging / "root-stage-rel-new").is_dir()


def test_run_default_prune_steps_returns_serializable_summary(tmp_path: Path) -> None:
    config = _config_with_keep(tmp_path, keep_releases=1)
    layout = HostLayout(config.host_home)
    sha_unused, sha_old, sha_prev, sha_cur, sha_new = (
        "0" * 40,
        "1" * 40,
        "2" * 40,
        "3" * 40,
        "4" * 40,
    )
    bridges_dir, harness_releases, staging, archive = _seed_online_prune_world(
        config,
        layout,
        sha_unused=sha_unused,
        sha_old=sha_old,
        sha_prev=sha_prev,
        sha_cur=sha_cur,
    )
    _ = _seed_host_release(
        layout, "rel-new", sha_new, pool="pool-cur", rust_pool="rust-new", mtime=5
    )
    new_bridge = bridges_dir / "rel-new"
    new_bridge.mkdir(parents=True)
    os.utime(new_bridge, (5, 5))
    new_harness = harness_releases / sha_new
    new_harness.mkdir(parents=True)
    os.utime(new_harness, (5, 5))

    summary = run_default_prune_steps(
        config=config,
        layout=layout,
        release_id="rel-new",
        sha=sha_new,
        keep_staging=(archive.name, "root-stage-rel-new"),
    )
    assert isinstance(summary, StagePruneSummary)
    assert summary.status == "ok"
    assert summary.errors == {}
    payload = summary.to_json()
    assert payload["status"] == "ok"
    assert "errors" not in payload
    removed = _OBJ.validate_python(payload["removed"])
    assert removed["releases"] == ["rel-old"]
    assert set(TypeAdapter(list[str]).validate_python(removed["shared_pools"])) == {
        "node_modules/pool-old",
        "node_modules/pool-orphan",
        "rust-builds/rust-old",
        "rust-builds/rust-orphan",
    }
    assert removed["bridges"] == ["rel-old"]
    assert set(TypeAdapter(list[str]).validate_python(removed["harness"])) == {sha_unused, sha_old}
    assert set(TypeAdapter(list[str]).validate_python(removed["staging"])) == {
        "root-stage-stale",
        "upload-stale.tar.gz",
    }
    _assert_online_prune_fs(
        layout,
        bridges_dir,
        harness_releases,
        staging,
        archive,
        sha_unused=sha_unused,
        sha_old=sha_old,
        sha_prev=sha_prev,
        sha_cur=sha_cur,
        sha_new=sha_new,
    )


def test_run_default_prune_steps_isolates_single_step_failure(tmp_path: Path) -> None:
    config = _config_with_keep(tmp_path, keep_releases=1)
    layout = HostLayout(config.host_home)
    sha_unused, sha_old, sha_prev, sha_cur, sha_new = (
        "0" * 40,
        "1" * 40,
        "2" * 40,
        "3" * 40,
        "4" * 40,
    )
    bridges_dir, harness_releases, staging, archive = _seed_online_prune_world(
        config,
        layout,
        sha_unused=sha_unused,
        sha_old=sha_old,
        sha_prev=sha_prev,
        sha_cur=sha_cur,
    )
    harness_releases.chmod(0o500)
    try:
        summary = run_default_prune_steps(
            config=config,
            layout=layout,
            release_id="rel-new",
            sha=sha_new,
            keep_staging=(archive.name, "root-stage-rel-new"),
        )
    finally:
        harness_releases.chmod(0o755)

    assert summary.status == "failed"
    assert set(summary.errors) == {"harness"}
    payload = summary.to_json()
    assert payload["status"] == "failed"
    assert set(_OBJ.validate_python(payload["errors"])) == {"harness"}
    assert summary.removed["releases"] == ["rel-old"]
    assert summary.removed["bridges"] == ["rel-old"]
    assert set(summary.removed["staging"]) == {"root-stage-stale", "upload-stale.tar.gz"}
    assert not (layout.releases_dir / "rel-old").exists()
    assert not (bridges_dir / "rel-old").exists()
    assert not (staging / "upload-stale.tar.gz").exists()
    assert archive.is_file()
    assert (harness_releases / sha_unused).is_dir()
    assert (harness_releases / sha_old).is_dir()
