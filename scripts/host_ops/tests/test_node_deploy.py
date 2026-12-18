from __future__ import annotations

import json
import os
import plistlib
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from scripts.host_ops.host_deploy.node_deploy import NodeDeployer, activate_prepared_release
from scripts.host_ops.host_deploy.node_entry import build_entry_env, resolve_entry_target
from services.agent_runner.host_deploy import ActivateSpec, DeployResult

# A legacy host.json roster: the deployer reads the active Agents from it before the import.
_NODE_JSON = '{"node":"mini","agents":[{"agent":"0190a000-0000-7000-8000-000000000001"}]}'

_OBJ = TypeAdapter(dict[str, object])


def _make_source(root: Path, name: str) -> Path:
    src = root / name
    (src / "services" / "agent_runner" / "agent_host" / "invocation" / "host_runtime").mkdir(
        parents=True
    )
    py = src / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    _ = py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    py.chmod(0o700)
    return src


def _seed_sqlite_databases(home: Path) -> None:
    state_dir = home / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(state_dir / "host.db")) as conn:
        _ = conn.execute("CREATE TABLE host_schema_meta (version INTEGER PRIMARY KEY)")
        _ = conn.execute("INSERT INTO host_schema_meta VALUES (1)")
    agent_dir = state_dir / "agents" / "0190a000-0000-7000-8000-000000000001"
    agent_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(agent_dir / "agent.db")) as conn:
        _ = conn.execute("CREATE TABLE host_turns (inbox_id INTEGER PRIMARY KEY, status TEXT)")
        _ = conn.execute("INSERT INTO host_turns VALUES (1, 'running')")


def test_render_plist_forwards_env_and_args(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    config = home / "node.json"
    home.mkdir()
    _ = config.write_text("{}", encoding="utf-8")
    deployer = NodeDeployer(home=home, config_path=config, user_home=user_home, port=18281)
    entry_script = Path(__file__).resolve().parents[1] / "host_deploy" / "node_entry.py"

    raw_plist = deployer.render_plist(
        entry_script=entry_script,
        meiva_home=user_home / ".meiva",
        extra_env={"MEIVA_TEST_EXTRA": "http://127.0.0.1:4319"},
        extra_args=("--browser-port", "8280"),
    )
    parsed = _OBJ.validate_python(plistlib.loads(raw_plist))
    assert parsed["Label"] == "com.meiva.agent-host"
    assert (parsed["KeepAlive"], parsed["RunAtLoad"], parsed["ThrottleInterval"]) == (True, True, 5)
    env_vars = parsed["EnvironmentVariables"]
    prog_args = parsed["ProgramArguments"]
    assert isinstance(env_vars, dict) and isinstance(prog_args, list)
    assert env_vars["HOME"] == str(user_home.resolve())
    assert env_vars["MEIVA_HOME"] == str((user_home / ".meiva").resolve())
    assert env_vars["MEIVA_TEST_EXTRA"] == "http://127.0.0.1:4319"
    assert prog_args[-2:] == ["--browser-port", "8280"]
    assert str(entry_script.resolve()) in prog_args


def test_node_entry_dynamic_symlink(tmp_path: Path) -> None:
    home = tmp_path / "host"
    config = home / "node.json"
    home.mkdir()
    _ = config.write_text("{}", encoding="utf-8")

    src = _make_source(tmp_path, "src-v1")
    rel_dir = home / "releases" / "v1"
    rel_dir.mkdir(parents=True)
    (rel_dir / "source").symlink_to(src)
    (rel_dir / ".venv").symlink_to(src / ".venv")
    (home / "current").symlink_to(rel_dir)

    py_bin, cmd, resolved_src = resolve_entry_target(
        home, config=config, extra_args=("--browser-port", "8280")
    )
    assert py_bin.resolve() == (src / ".venv" / "bin" / "python").resolve()
    assert resolved_src == src.resolve()
    assert cmd[1:4] == ["-m", "services.agent_runner.agent_host.invocation.host_runtime", "--home"]
    assert cmd[-2:] == ["--browser-port", "8280"]
    env = build_entry_env({"PATH": "/usr/bin"}, source_root=resolved_src, home=home)
    assert env["PYTHONPATH"] == str(resolved_src)


def test_stage_preflight_pass_and_fail_closed(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    home.mkdir()
    config = home / "node.json"
    _ = config.write_text(_NODE_JSON, encoding="utf-8")
    src = _make_source(tmp_path, "repo")
    calls: list[list[str]] = []

    def fail_preflight(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        calls.append(list(args))
        return 1, "Invalid config field"

    failing = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        run_subprocess=fail_preflight,
    )
    with pytest.raises(RuntimeError, match="Release preflight failed"):
        _ = failing.stage(src, release_id="v-bad")
    assert not (home / "releases" / "v-bad").exists()
    assert not (home / "current").exists()
    assert len(calls) == 1

    def pass_preflight(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        calls.append(list(args))
        return 0, ""

    passing = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
        run_subprocess=pass_preflight,
    )
    res = passing.stage(src, release_id="v-good")
    assert res.status == "staged"
    assert (home / "releases" / "v-good" / "source").is_symlink()
    assert not (home / "current").exists()


def test_activate_drains_backs_up_flips_and_auto_rollbacks(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    home.mkdir()
    config = home / "node.json"
    _ = config.write_text(_NODE_JSON, encoding="utf-8")
    _seed_sqlite_databases(home)
    agent_db = home / "state" / "agents" / "0190a000-0000-7000-8000-000000000001" / "agent.db"

    src1 = _make_source(tmp_path, "repo-v1")
    src2 = _make_source(tmp_path, "repo-v2")
    src3 = _make_source(tmp_path, "repo-v3")

    restarts: list[str] = []
    sleeps: list[float] = []
    mono = [0.0]

    def fake_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        restarts.append(" ".join(args))
        return 0, ""

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        mono[0] += secs
        if len(sleeps) == 2:
            with sqlite3.connect(str(agent_db)) as conn:
                _ = conn.execute("UPDATE host_turns SET status = 'completed' WHERE inbox_id = 1")

    def fake_preflight_or_run(
        args: Sequence[str], env: dict[str, str] | None = None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        return (0, "") if "-c" in args else fake_run(args, env, cwd=cwd)

    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        browser_port=8280,
        clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
        monotonic=lambda: mono[0],
        sleep=fake_sleep,
        run_subprocess=fake_preflight_or_run,
        probe_url=lambda _url, _t: True,
    )

    _ = deployer.stage(src1, release_id="v1")
    act1 = deployer.activate("v1", drain_timeout_s=10.0, force=True)
    assert act1.status == "active"
    assert (home / "current").resolve() == (home / "releases" / "v1").resolve()

    _ = deployer.stage(src2, release_id="v2")
    act2 = deployer.activate("v2", drain_timeout_s=5.0, poll_s=0.1)
    assert act2.status == "active"
    assert len(sleeps) == 2
    assert (home / "current").resolve() == (home / "releases" / "v2").resolve()
    assert (home / "previous").resolve() == (home / "releases" / "v1").resolve()
    backup_host = home / "state" / "backups" / "v2" / "host.db"
    assert backup_host.is_file()
    with sqlite3.connect(str(backup_host)) as conn:
        assert conn.execute("SELECT version FROM host_schema_meta").fetchone() == (1,)

    _ = deployer.stage(src3, release_id="v3")
    restarts.clear()
    probe_results = iter([False, False, False, True, True])
    mono[0] = 0.0
    unhealthy = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        browser_port=8280,
        clock=lambda: datetime(2026, 12, 15, 12, 5, tzinfo=UTC),
        monotonic=lambda: mono[0],
        sleep=lambda secs: mono.__setitem__(0, mono[0] + secs),
        run_subprocess=fake_run,
        probe_url=lambda _url, _t: next(probe_results, True),
    )
    with pytest.raises(RuntimeError, match="rolled back"):
        _ = unhealthy.activate("v3", force=True, health_timeout_s=0.5, poll_s=0.25)

    assert (home / "current").resolve() == (home / "releases" / "v2").resolve()
    target = f"gui/{os.geteuid()}/com.meiva.agent-host"
    assert restarts == [
        f"launchctl print {target}",
        f"launchctl kickstart {target}",
        f"launchctl print {target}",
        f"launchctl kickstart {target}",
    ]
    status_doc = _OBJ.validate_json((home / "state" / "deploy-runs" / "v3.json").read_bytes())
    assert status_doc["status"] == "rolled_back"


def test_activate_detached_and_manual_rollback(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    home.mkdir()
    config = home / "node.json"
    _ = config.write_text(_NODE_JSON, encoding="utf-8")

    src1 = _make_source(tmp_path, "repo-v1")
    src2 = _make_source(tmp_path, "repo-v2")
    spawned: list[tuple[list[str], Path]] = []

    def fake_spawn(args: Sequence[str], log_path: Path) -> int:
        spawned.append((list(args), log_path))
        return 42424

    def noop_run(
        _args: Sequence[str], _env: dict[str, str] | None = None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        return 0, ""

    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        run_subprocess=noop_run,
        probe_url=lambda _url, _t: True,
        spawn_detached=fake_spawn,
    )
    _ = deployer.stage(src1, release_id="v1")
    _ = deployer.activate("v1", force=True)
    _ = deployer.stage(src2, release_id="v2")
    detached = deployer.activate("v2", detached=True)
    assert detached.status == "scheduled_detached"
    assert len(spawned) == 1
    assert "--detached" not in spawned[0][0]
    assert "pid=42424" in detached.message

    _ = deployer.activate("v2", force=True)
    assert (home / "current").resolve() == (home / "releases" / "v2").resolve()
    rolled = deployer.rollback()
    assert rolled.status == "rolled_back_manual"
    assert (home / "current").resolve() == (home / "releases" / "v1").resolve()


@pytest.mark.parametrize("prepared_plists", [False, True])
def test_activate_and_rollback_bootstrap_an_unloaded_host(
    tmp_path: Path, prepared_plists: bool
) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    installed = user_home / "Library" / "LaunchAgents" / "io.meiva.host.mini.plist"
    installed.parent.mkdir(parents=True)
    installed.touch()
    bootstraps: list[tuple[Path, Path]] = []

    def run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        if "-c" in args:
            return 0, ""
        if list(args) == ["launchctl", "print", "gui/501/io.meiva.host.mini"]:
            return 113, "Could not find service"
        assert list(args[:3]) == ["launchctl", "bootstrap", "gui/501"]
        plist = Path(args[3])
        assert plist.is_file()
        bootstraps.append(((home / "current").resolve(), plist))
        return 0, ""

    deployer = NodeDeployer(
        home=home,
        config_path=home / "host.json",
        user_home=user_home,
        port=18281,
        label="io.meiva.host.mini",
        uid=501,
        run_subprocess=run,
        probe_url=lambda _url, _timeout: True,
    )
    v1, v2 = (home / "releases" / name for name in ("v1", "v2"))
    _ = deployer.stage(_make_source(tmp_path, "repo-v1"), release_id=v1.name)
    _ = deployer.stage(_make_source(tmp_path, "repo-v2"), release_id=v2.name)
    plists = [home / "state" / "deploy-runs" / f"{release.name}.host.plist" for release in (v2, v1)]
    if prepared_plists:
        for plist in plists:
            plist.touch()
    (home / "current").symlink_to(v1)

    assert deployer.activate(v2.name, force=True).status == "active"
    assert deployer.rollback().status == "rolled_back_manual"
    new_plist, old_plist = plists if prepared_plists else [installed, installed]
    assert bootstraps == [(v2, new_plist), (v1, old_plist)]


def test_start_loads_installed_job_and_stop_waits_for_its_pid(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    label = "io.meiva.host.mini"
    plist = user_home / "Library" / "LaunchAgents" / f"{label}.plist"
    target = f"gui/501/{label}"
    outputs = iter([(113, ""), (0, ""), (0, "pid = 123"), (0, ""), (0, ""), (1, "")])
    calls: list[tuple[str, ...]] = []
    probes: list[str] = []
    sleeps: list[float] = []

    def run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        calls.append(tuple(args))
        return next(outputs)

    def healthy(url: str, _timeout: float) -> bool:
        probes.append(url)
        return True

    deployer = NodeDeployer(
        home=home,
        config_path=home / "host.json",
        user_home=user_home,
        label=label,
        uid=501,
        port=18281,
        browser_port=8280,
        run_subprocess=run,
        probe_url=healthy,
        sleep=sleeps.append,
    )
    deployer.start()
    deployer.stop()

    assert probes == ["http://127.0.0.1:18281/healthz", "http://127.0.0.1:8280/healthz"]
    assert calls == [
        ("launchctl", "print", target),
        ("launchctl", "bootstrap", "gui/501", str(plist)),
        ("launchctl", "print", target),
        ("launchctl", "bootout", target),
        ("kill", "-0", "123"),
        ("kill", "-0", "123"),
    ]
    assert len(sleeps) == 1


def test_backups_and_drain_scope_to_active_configured_agents(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    _seed_sqlite_databases(home)
    archived = home / "state" / "agents" / "0190a000-0000-7000-8000-000000000099"
    archived.mkdir(parents=True)
    with sqlite3.connect(str(archived / "agent.db")) as conn:
        _ = conn.execute("CREATE TABLE host_turns (inbox_id INTEGER PRIMARY KEY, status TEXT)")
        _ = conn.execute("INSERT INTO host_turns VALUES (1, 'running')")
    config = home / "node.json"
    _ = config.write_text(
        '{"agents":[{"agent":"0190a000-0000-7000-8000-000000000001","activate":true}]}',
        encoding="utf-8",
    )
    src = _make_source(tmp_path, "repo-scoped")

    def noop_run(
        _args: Sequence[str], _env: dict[str, str] | None = None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        return 0, ""

    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        run_subprocess=noop_run,
        probe_url=lambda _url, _t: True,
    )
    _ = deployer.stage(src, release_id="scoped")
    with sqlite3.connect(
        str(home / "state" / "agents" / "0190a000-0000-7000-8000-000000000001" / "agent.db")
    ) as conn:
        _ = conn.execute("UPDATE host_turns SET status = 'completed'")
    act = deployer.activate("scoped", drain_timeout_s=0.1, poll_s=0.05)
    assert act.status == "active"
    backup_agents = home / "state" / "backups" / "scoped" / "agents"
    assert (backup_agents / "0190a000-0000-7000-8000-000000000001" / "agent.db").is_file()
    assert not (backup_agents / "0190a000-0000-7000-8000-000000000099").exists()


def test_node_deploy_graceful_restart_on_activate_and_rollback(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    home.mkdir()
    config = home / "node.json"
    _ = config.write_text(_NODE_JSON, encoding="utf-8")

    src1 = _make_source(tmp_path, "repo-v1")
    src2 = _make_source(tmp_path, "repo-v2")
    calls: list[list[str]] = []
    running_pid: list[int | None] = [8801]
    mono = [0.0]

    def fake_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        if "-c" in args:
            return 0, ""
        calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            pid = running_pid[0]
            return (
                (0, f"\tstate = running\n\tpid = {pid}\n")
                if pid
                else (0, "\tstate = not running\n")
            )
        if args[:3] == ["launchctl", "kill", "SIGTERM"]:
            running_pid[0] = None
        elif args[:2] == ["launchctl", "kickstart"]:
            running_pid[0] = (running_pid[0] or 8801) + 1
        return 0, ""

    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        uid=501,
        monotonic=lambda: mono[0],
        sleep=lambda secs: mono.__setitem__(0, mono[0] + secs),
        run_subprocess=fake_run,
        probe_url=lambda _url, _t: True,
    )
    _ = deployer.stage(src1, release_id="v1")
    _ = deployer.activate("v1", force=True)
    _ = deployer.stage(src2, release_id="v2")
    _ = deployer.activate("v2", force=True)
    calls.clear()
    running_pid[0] = 9901
    _ = deployer.rollback()

    assert calls == [
        ["launchctl", "print", "gui/501/com.meiva.agent-host"],
        ["launchctl", "kill", "SIGTERM", "gui/501/com.meiva.agent-host"],
        ["launchctl", "print", "gui/501/com.meiva.agent-host"],
        ["launchctl", "kickstart", "gui/501/com.meiva.agent-host"],
    ]
    assert not any("-k" in cmd for cmd in calls)


def test_stage_sha_and_prune_preserves_current_and_previous(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    home.mkdir()
    config = home / "node.json"
    _ = config.write_text(_NODE_JSON, encoding="utf-8")

    def noop_run(
        _args: Sequence[str], _env: dict[str, str] | None = None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        return 0, ""

    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        uid=501,
        clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
        run_subprocess=noop_run,
        probe_url=lambda _url, _t: True,
    )

    shas = ["1111aaa", "2222bbb", "3333ccc", "4444ddd"]
    for idx, sha in enumerate(shas):
        src = _make_source(tmp_path, f"src-{sha}")
        res = deployer.stage(src, sha=sha)
        assert res.release_id == f"rel-{sha}"
        rel_dir = home / "releases" / f"rel-{sha}"
        os.utime(rel_dir, (1_700_000_000 + idx * 100, 1_700_000_000 + idx * 100))

    _ = deployer.activate("rel-1111aaa", force=True)
    _ = deployer.activate("rel-2222bbb", force=True)

    dry = deployer.prune(keep=1, dry_run=True)
    assert dry.dry_run is True
    assert "rel-4444ddd" in dry.kept
    assert "rel-2222bbb" in dry.kept
    assert "rel-1111aaa" in dry.kept
    assert dry.removed == ("rel-3333ccc",)
    assert (home / "releases" / "rel-3333ccc").exists()

    applied = deployer.prune(keep=1, dry_run=False)
    assert applied.removed == ("rel-3333ccc",)
    assert not (home / "releases" / "rel-3333ccc").exists()
    assert (home / "releases" / "rel-1111aaa").exists()
    assert (home / "releases" / "rel-2222bbb").exists()
    assert (home / "releases" / "rel-4444ddd").exists()


@pytest.mark.parametrize("manual_rollback", [False, True])
def test_local_prepared_release_uses_the_fleet_updater_and_web_config(
    tmp_path: Path, manual_rollback: bool
) -> None:
    home = tmp_path / "host"
    release = home / "releases" / "rel-ready"
    release.mkdir(parents=True)
    commit = "a" * 40
    _ = (release / RELEASE_RECORD).write_text(
        ReleaseRecord(commit=commit, code_version=1, committed_at="2026-12-18T00:00:00Z").to_json()
    )
    config = home / "host.json"
    doc: dict[str, object] = {
        "node": "mini",
        "cluster": "c",
        "operator_key": "0" * 64,
        "genesis_digest": "0" * 64,
        "membership": [{"payload": "{}", "signature": "0" * 128}],
        "agents": [],
        "port": 19281,
    }
    doc["deploy"] = {
        "python_bin": "/usr/local/bin/python",
        "uv_bin": "/usr/local/bin/uv",
        "node_bin": "/usr/local/bin/node",
        "pnpm_bin": "/usr/local/bin/pnpm",
        "host_label": "io.meiva.host.mini",
        "web_label": "io.meiva.web.mini",
        "web_port": 8291,
    }
    _ = config.write_text(json.dumps(doc))
    deployer = NodeDeployer(home=home, config_path=config, user_home=tmp_path, port=18281)
    calls: list[ActivateSpec] = []

    def update(spec: ActivateSpec) -> DeployResult:
        calls.append(spec)
        return DeployResult(spec.release_id, "active", str(release), None, None, "active")

    result = activate_prepared_release(
        deployer,
        release.name,
        drain_timeout_s=10.0,
        health_timeout_s=10.0,
        force=False,
        detached_command=None,
        manual_rollback=manual_rollback,
        update=update,
    )
    assert result is not None and result.status == "active"
    (spec,) = calls
    assert (spec.release_id, spec.commit_sha, spec.node_name) == (release.name, commit, "mini")
    assert (spec.host_label, spec.web_label, spec.web_port) == (
        "io.meiva.host.mini",
        "io.meiva.web.mini",
        8291,
    )
    assert spec.port == 19281
    assert spec.plist_path is None and spec.commit_timeout_s is None
    assert spec.manual_rollback is manual_rollback
