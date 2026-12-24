"""The default staging steps: a failed check leaves no release and switches nothing."""

from __future__ import annotations

import json
import plistlib
from collections.abc import Sequence
from pathlib import Path

import pytest

from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from base.paths import harness_root
from meiva_meta_harness.host_root.config import RootConfig, load_root_config
from meiva_meta_harness.host_root.staging import default_stage_steps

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
