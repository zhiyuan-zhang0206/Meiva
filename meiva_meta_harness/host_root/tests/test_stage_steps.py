"""The default staging steps: a failed check leaves no release and switches nothing."""

from __future__ import annotations

import io
import json
import os
import plistlib
import tarfile
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from base.paths import harness_root
from meiva_meta_harness.host_deploy import (
    HostLayout,
    atomic_symlink,
    read_deploy_status,
)
from meiva_meta_harness.host_root.bridges import bridge_releases_dir
from meiva_meta_harness.host_root.config import RootConfig, load_root_config
from meiva_meta_harness.host_root.staging import (
    StagePruneSummary,
    StageSteps,
    default_stage_steps,
    run_default_prune_steps,
    stage_release,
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


def _archive(path: Path, sha: str) -> Path:
    buf = io.BytesIO()
    record = ReleaseRecord(sha, 1, _T0.isoformat()).to_json().encode("utf-8")
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in ((RELEASE_RECORD, record), ("pyproject.toml", b"[project]\n")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_bytes(buf.getvalue())
    return path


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


class _Clock:
    def __init__(self) -> None:
        self.mono = 0.0
        self.wall = _T0

    def monotonic(self) -> float:
        self.mono += 0.5
        return self.mono

    def clock(self) -> datetime:
        self.wall += timedelta(seconds=0.5)
        return self.wall


def _seed_online_prune_world(
    config: RootConfig,
    layout: HostLayout,
    *,
    sha_unused: str,
    sha_old: str,
    sha_prev: str,
    sha_cur: str,
    sha_new: str,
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
    archive = _archive(staging / "upload-current.tar.gz", sha_new)
    return bridges_dir, harness_releases, staging, archive


def _assert_online_prune_status(
    layout: HostLayout,
    *,
    sha_unused: str,
    sha_old: str,
) -> None:
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None
    assert doc["prune_pending"] is False
    prune = _OBJ.validate_python(doc["prune"])
    assert prune["status"] == "ok"
    removed = _OBJ.validate_python(prune["removed"])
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
    stage_timings = _OBJ.validate_python(doc["stage_timings"])
    assert "prune_s" in stage_timings
    assert "rust_build_s" in stage_timings
    assert "total_s" in stage_timings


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
    assert not (staging / "root-stage-rel-new").exists()


def test_stage_release_prunes_online_with_strict_protection_sets(tmp_path: Path) -> None:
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
        sha_new=sha_new,
    )

    def fake_harness(_src: Path, sha: str, cfg: RootConfig, _run: object) -> Path | None:
        rel = harness_root(cfg.meiva_home) / "releases" / sha
        rel.mkdir(parents=True, exist_ok=True)
        os.utime(rel, (5, 5))
        return rel

    def fake_host(_src: Path, rel_id: str, sha: str, cfg: RootConfig, _run: object) -> Path:
        return _seed_host_release(
            HostLayout(cfg.host_home), rel_id, sha, pool="pool-cur", rust_pool="rust-new", mtime=5
        )

    def fake_bridges(
        _src: Path, rel_id: str, _sha: str, cfg: RootConfig, _run: object
    ) -> tuple[str, ...]:
        rel = bridge_releases_dir(cfg.meiva_home) / rel_id
        rel.mkdir(parents=True, exist_ok=True)
        os.utime(rel, (5, 5))
        return ("meiva.bridge.test.1",)

    timer = _Clock()
    outcome = stage_release(
        archive_path=archive,
        release_id="rel-new",
        sha=sha_new,
        include_bridges=True,
        config=config,
        run_subprocess=_Build(reported_sha=sha_new),
        steps=StageSteps(
            stage_harness=fake_harness,
            stage_web_pools=lambda _s, _c, _r: None,
            stage_host=fake_host,
            stage_bridges=fake_bridges,
            stage_rust_pools=lambda _s, _c, _r: True,
        ),
        disk_free_bytes=lambda _p: 10**12,
        monotonic=timer.monotonic,
        clock=timer.clock,
    )
    assert outcome.release_id == "rel-new"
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
    _assert_online_prune_status(layout, sha_unused=sha_unused, sha_old=sha_old)


def test_stage_release_prune_oserror_does_not_fail_stage(tmp_path: Path) -> None:
    config = _config_with_keep(tmp_path, keep_releases=1)
    layout = HostLayout(config.host_home)
    archive = _archive(layout.deploy_staging_dir / "upload-1.tar.gz", _SHA)

    def explode(
        _cfg: RootConfig,
        _lay: HostLayout,
        _rel_id: str,
        _sha: str,
        _keep: object,
    ) -> dict[str, list[str]]:
        raise OSError("disk read-only")

    timer = _Clock()
    outcome = stage_release(
        archive_path=archive,
        release_id="rel-new",
        sha=_SHA,
        include_bridges=False,
        config=config,
        run_subprocess=_Build(reported_sha=_SHA),
        steps=StageSteps(
            stage_harness=lambda _s, _sha, _c, _r: None,
            stage_web_pools=lambda _s, _c, _r: None,
            stage_host=lambda _s, rel_id, sha, cfg, _r: _seed_host_release(
                HostLayout(cfg.host_home), rel_id, sha, pool="pool", mtime=1
            ),
            stage_bridges=lambda _s, _rel, _sha, _c, _r: (),
            stage_rust_pools=lambda _s, _c, _r: False,
        ),
        disk_free_bytes=lambda _p: 10**12,
        prune=explode,
        monotonic=timer.monotonic,
        clock=timer.clock,
    )
    assert outcome.release_id == "rel-new"
    doc = read_deploy_status(layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None
    assert doc["prune_pending"] is False
    prune = _OBJ.validate_python(doc["prune"])
    assert prune["status"] == "failed"
    assert "disk read-only" in str(prune["errors"])
    stage_timings = _OBJ.validate_python(doc["stage_timings"])
    assert "prune_s" in stage_timings
    assert "rust_build_s" not in stage_timings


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
        sha_new=sha_new,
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
        keep_staging=(archive.name,),
    )
    assert isinstance(summary, StagePruneSummary)
    assert summary.status == "ok"
    assert summary.errors == {}
    payload = summary.to_json()
    assert payload["status"] == "ok"
    assert "errors" not in payload
    removed = _OBJ.validate_python(payload["removed"])
    assert removed["releases"] == ["rel-old"]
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
        sha_new=sha_new,
    )
    harness_releases.chmod(0o500)
    try:
        summary = run_default_prune_steps(
            config=config,
            layout=layout,
            release_id="rel-new",
            sha=sha_new,
            keep_staging=(archive.name,),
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
