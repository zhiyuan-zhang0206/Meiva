from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.deploy_tools.node_deploy import (
    NodeDeployer,
    activate_prepared_release,
)
from meiva_meta_harness.entrypoints.node_entry import build_entry_env, resolve_entry_target
from meiva_meta_harness.host.system.systemd_supervisor import SystemdSupervisor
from meiva_meta_harness.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from meiva_meta_harness.host_deploy import ActivateSpec, DeployResult

_NODE_JSON = '{"node":"mini"}'


def _host_json(home: Path, *, label: str = "meiva.host.mini") -> str:
    return json.dumps(
        {
            "node": "mini",
            "cluster": "c",
            "port": 18281,
            "deploy": {
                "python_bin": "/usr/local/bin/python",
                "uv_bin": "/usr/local/bin/uv",
                "host_label": label,
                "host": {
                    "browser_session_db": str(home / "state" / "node-browser-sessions.sqlite3")
                },
            },
        }
    )


def _make_source(root: Path, name: str) -> Path:
    src = root / name
    src.mkdir(parents=True)
    return src


def _fake_release_run(
    args: Sequence[str],
    env: Mapping[str, str] | None,
    cwd: Path | None,
) -> tuple[int, str]:
    assert cwd is not None and env is not None
    if "sync" in args:
        assert "--no-editable" in args and "--no-default-groups" in args
        assert args[args.index("--package") + 1] == "meiva-meta-harness"
        venv = Path(env["UV_PROJECT_ENVIRONMENT"])
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").touch()
        (venv / "bin/python").touch()
    else:
        assert list(args[1:3]) == ["-I", "-B"]
        assert "PYTHONPATH" not in env
        if "preflight" in args:
            out = Path(args[args.index("--out") + 1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.touch()
        elif "LoadedCommit" in args[args.index("-c") + 1]:
            suffix = cwd.name.removeprefix("rel-")
            sha = suffix if len(suffix) == 40 else "a" * 40
            return 0, ReleaseRecord(sha, 1, "2026-12-20T00:00:00Z").to_json()
    return 0, ""


def test_node_entry_dynamic_symlink(tmp_path: Path) -> None:
    home = tmp_path / "host"
    config = home / "host.json"
    home.mkdir()
    _ = config.write_text("{}", encoding="utf-8")

    rel_dir = home / "releases" / "v1"
    rel_dir.mkdir(parents=True)
    (rel_dir / ".venv/bin").mkdir(parents=True)
    (rel_dir / ".venv/pyvenv.cfg").touch()
    (rel_dir / ".venv/bin/python").touch()
    (home / "current").symlink_to(rel_dir)

    py_bin, cmd, resolved_src = resolve_entry_target(
        home, config=config, extra_args=("--browser-port", "8280")
    )
    assert py_bin.resolve() == (rel_dir / ".venv/bin/python").resolve()
    assert resolved_src == rel_dir.resolve()
    assert cmd[1:8] == [
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "meiva_meta_harness.deploy_tools.composition.host_runtime",
        "--home",
    ]
    assert cmd[-2:] == ["--browser-port", "8280"]
    env = build_entry_env(
        {"PATH": "/usr/bin", "MEIVA_HOME": str(tmp_path / "meiva")},
        home=home,
    )
    assert "PYTHONPATH" not in env
    assert env["MEIVA_NODE_HOME"] == str(home.resolve())
    assert env["MEIVA_HOME"] == str(tmp_path / "meiva")
    assert "MEIVA_HOME" not in build_entry_env({}, home=home)


def test_stage_preflight_pass_and_fail_closed(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    home.mkdir()
    config = home / "host.json"
    _ = config.write_text(_host_json(home), encoding="utf-8")
    src = _make_source(tmp_path, "repo")
    calls: list[list[str]] = []

    def fail_preflight(
        args: Sequence[str],
        _env: dict[str, str] | None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        calls.append(list(args))
        if "read_bootstrap_config" in " ".join(args):
            return 1, "Invalid config field"
        return _fake_release_run(args, _env, cwd)

    failing = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        supervisor=FakeProcessSupervisor(),
        run_subprocess=fail_preflight,
    )
    with pytest.raises(RuntimeError, match="Release preflight failed"):
        _ = failing.stage(src, release_id="v-bad")
    assert not (home / "releases" / "v-bad").exists()
    assert not (home / "current").exists()
    assert len(calls) == 3

    def pass_preflight(
        args: Sequence[str],
        _env: dict[str, str] | None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        calls.append(list(args))
        return _fake_release_run(args, _env, cwd)

    passing = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
        supervisor=FakeProcessSupervisor(),
        run_subprocess=pass_preflight,
    )
    res = passing.stage(src, release_id="v-good")
    assert res.status == "staged"
    assert (home / "releases/v-good/.venv/pyvenv.cfg").is_file()
    assert not (home / "releases/v-good/source").exists()
    assert not (home / "current").exists()


def test_stage_sha_and_prune_preserves_current_and_previous(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    home.mkdir()
    config = home / "host.json"
    _ = config.write_text(_host_json(home), encoding="utf-8")

    def noop_run(
        _args: Sequence[str],
        _env: dict[str, str] | None = None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        return _fake_release_run(_args, _env, cwd)

    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        uid=501,
        clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
        supervisor=FakeProcessSupervisor(),
        run_subprocess=noop_run,
    )

    shas = [digit * 40 for digit in "1234"]
    for idx, sha in enumerate(shas):
        src = _make_source(tmp_path, f"src-{sha}")
        res = deployer.stage(src, sha=sha)
        assert res.release_id == f"rel-{sha}"
        rel_dir = home / "releases" / f"rel-{sha}"
        os.utime(rel_dir, (1_700_000_000 + idx * 100, 1_700_000_000 + idx * 100))

    (home / "previous").symlink_to(home / "releases" / ("rel-" + "1" * 40))
    (home / "current").symlink_to(home / "releases" / ("rel-" + "2" * 40))

    dry = deployer.prune(keep=1, dry_run=True)
    assert dry.dry_run is True
    assert ("rel-" + "4" * 40) in dry.kept
    assert ("rel-" + "2" * 40) in dry.kept
    assert ("rel-" + "1" * 40) in dry.kept
    assert dry.removed == (("rel-" + "3" * 40),)
    assert (home / "releases" / ("rel-" + "3" * 40)).exists()

    applied = deployer.prune(keep=1, dry_run=False)
    assert applied.removed == (("rel-" + "3" * 40),)
    assert {path.name for path in deployer.releases_dir.iterdir()} == {
        "rel-" + digit * 40 for digit in "124"
    }


def _staged_release(home: Path, commit: str) -> Path:
    release = home / "releases" / "rel-ready"
    release.mkdir(parents=True)
    _ = (release / RELEASE_RECORD).write_text(
        ReleaseRecord(commit=commit, code_version=1, committed_at="2026-12-18T00:00:00Z").to_json()
    )
    return release


@pytest.mark.parametrize("detached", [False, True])
def test_activation_without_a_supervisor_refuses_before_any_change(
    tmp_path: Path, detached: bool
) -> None:
    home = tmp_path / "host"
    release = _staged_release(home, "a" * 40)
    config = home / "host.json"
    _ = config.write_text(_host_json(home))
    before = sorted(home.rglob("*"))

    def spawn(command: Sequence[str], log: Path) -> int:
        raise AssertionError(f"spawned {command} with {log}")

    with pytest.raises(NotImplementedError, match="run the Host process yourself"):
        _ = activate_prepared_release(
            NodeDeployer(
                home=home,
                config_path=config,
                user_home=tmp_path,
                supervisor=SystemdSupervisor(),
                spawn_detached=spawn,
            ),
            release.name,
            drain_timeout_s=10.0,
            health_timeout_s=10.0,
            force=True,
            detached_command=["activate"] if detached else None,
        )
    assert sorted(home.rglob("*")) == before


def test_local_prepared_release_uses_the_fleet_updater_and_web_config(tmp_path: Path) -> None:
    home = tmp_path / "host"
    commit = "a" * 40
    release = _staged_release(home, commit)
    config = home / "host.json"
    doc: dict[str, object] = {
        "node": "mini",
        "cluster": "c",
        "port": 19281,
    }
    doc["deploy"] = {
        "python_bin": "/usr/local/bin/python",
        "uv_bin": "/usr/local/bin/uv",
        "node_bin": "/usr/local/bin/node",
        "pnpm_bin": "/usr/local/bin/pnpm",
        "host_label": "meiva.host.mini",
        "web_label": "meiva.web.mini",
        "web_port": 8291,
        "host": {"browser_session_db": str(home / "state" / "sessions.sqlite3")},
    }
    _ = config.write_text(json.dumps(doc))
    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=tmp_path,
        supervisor=FakeProcessSupervisor(),
    )
    calls: list[ActivateSpec] = []

    def update(spec: ActivateSpec) -> DeployResult:
        calls.append(spec)
        return DeployResult(spec.release_id, "active", str(release), None, "active")

    result = activate_prepared_release(
        deployer,
        release.name,
        drain_timeout_s=10.0,
        health_timeout_s=10.0,
        force=False,
        detached_command=None,
        update=update,
    )
    assert result is not None and result.status == "active"
    (spec,) = calls
    assert (spec.release_id, spec.commit_sha, spec.node_name) == (release.name, commit, "mini")
    assert (spec.host_label, spec.web_label, spec.web_port) == (
        "meiva.host.mini",
        "meiva.web.mini",
        8291,
    )
    assert spec.port == 19281
