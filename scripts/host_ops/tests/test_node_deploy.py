from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.db.sqlite.schema import ensure_database
from base.db.sqlite.schemas.host import HOST_DB
from base.host.env.process_lifecycle import DeployOperation
from base.host.system.process_supervisor import ProcessStatus, ServiceRef, ServiceState
from base.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from scripts.host_ops.host_deploy.node_deploy import NodeDeployer, activate_prepared_release
from scripts.host_ops.host_deploy.node_entry import build_entry_env, resolve_entry_target
from services.agent_runner.host_deploy import ActivateSpec, DeployResult

_NODE_JSON = '{"node":"mini"}'


def _host_json(home: Path, *, label: str = "io.meiva.host.mini") -> str:
    return json.dumps(
        {
            "node": "mini",
            "cluster": "c",
            "port": 18281,
            "local_token_file": str(home / "host-local.token"),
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
    host_db = state_dir / "host.db"
    ensure_database(host_db, HOST_DB, darwin=False, timeout_s=0)
    with HOST_DB.write(host_db, darwin=False, timeout_s=0) as conn:
        _ = conn.execute(
            "INSERT INTO host_registry_documents VALUES ('registry_import', ?, ?)",
            ("0" * 64, "2026-01-01T00:00:00+00:00"),
        )
        _ = conn.execute(
            "INSERT INTO host_agent_registry (agent_uuid, kind, status, display_to_user, "
            "entry_json, position, created_at, updated_at, host_node) "
            "VALUES (?, 'configured', 'active', 1, '{}', 0, '', '', 'mini')",
            ("0190a000-0000-7000-8000-000000000001",),
        )
    agent_dir = state_dir / "agents" / "0190a000-0000-7000-8000-000000000001"
    agent_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(agent_dir / "agent.db")) as conn:
        _ = conn.execute("CREATE TABLE host_turns (inbox_id INTEGER PRIMARY KEY, status TEXT)")
        _ = conn.execute("INSERT INTO host_turns VALUES (1, 'running')")


def test_node_entry_dynamic_symlink(tmp_path: Path) -> None:
    home = tmp_path / "host"
    config = home / "host.json"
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
    env = build_entry_env(
        {"PATH": "/usr/bin", "MEIVA_HOME": str(tmp_path / "meiva")},
        source_root=resolved_src,
        home=home,
    )
    assert env["PYTHONPATH"] == str(resolved_src)
    assert env["MEIVA_NODE_HOME"] == str(home.resolve())
    assert env["MEIVA_HOME"] == str(tmp_path / "meiva")
    assert "MEIVA_HOME" not in build_entry_env({}, source_root=resolved_src, home=home)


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
        return 1, "Invalid config field"

    failing = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        supervisor=FakeProcessSupervisor(),
        run_subprocess=fail_preflight,
    )
    with pytest.raises(RuntimeError, match="Release preflight failed"):
        _ = failing.stage(src, release_id="v-bad")
    assert not (home / "releases" / "v-bad").exists()
    assert not (home / "current").exists()
    assert len(calls) == 1

    def pass_preflight(
        args: Sequence[str],
        _env: dict[str, str] | None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        calls.append(list(args))
        return 0, ""

    passing = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
        supervisor=FakeProcessSupervisor(),
        run_subprocess=pass_preflight,
    )
    res = passing.stage(src, release_id="v-good")
    assert res.status == "staged"
    assert (home / "releases" / "v-good" / "source").is_symlink()
    assert not (home / "current").exists()


def test_activate_drains_flips_and_a_failed_health_check_stays_where_it_stopped(
    tmp_path: Path,
) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    home.mkdir()
    config = home / "host.json"
    _ = config.write_text(_host_json(home), encoding="utf-8")
    _seed_sqlite_databases(home)
    agent_db = home / "state" / "agents" / "0190a000-0000-7000-8000-000000000001" / "agent.db"

    src1 = _make_source(tmp_path, "repo-v1")
    src2 = _make_source(tmp_path, "repo-v2")
    src3 = _make_source(tmp_path, "repo-v3")

    sleeps: list[float] = []
    mono = [0.0]
    supervisor = FakeProcessSupervisor()
    service = ServiceRef("com.meiva.agent-host", os.geteuid())

    def fake_preflight(
        args: Sequence[str],
        _env: dict[str, str] | None = None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        assert "-c" in args
        return 0, ""

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        mono[0] += secs
        if len(sleeps) == 2:
            with sqlite3.connect(str(agent_db)) as conn:
                _ = conn.execute("UPDATE host_turns SET status = 'completed' WHERE inbox_id = 1")

    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        browser_port=8280,
        clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
        monotonic=lambda: mono[0],
        sleep=fake_sleep,
        supervisor=supervisor,
        run_subprocess=fake_preflight,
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

    _ = deployer.stage(src3, release_id="v3")
    supervisor.calls.clear()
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
        supervisor=supervisor,
        run_subprocess=fake_preflight,
        probe_url=lambda _url, _t: next(probe_results, True),
    )
    with pytest.raises(RuntimeError, match="stays where it stopped"):
        _ = unhealthy.activate("v3", force=True, health_timeout_s=0.5, poll_s=0.25)

    # Nothing is restored: v3 stays current, v2 stays previous, and the host is restarted once.
    assert (home / "current").resolve() == (home / "releases" / "v3").resolve()
    assert (home / "previous").resolve() == (home / "releases" / "v2").resolve()
    assert [(call.action, call.service) for call in supervisor.calls] == [("restart", service)]
    assert supervisor.current(service).state is ServiceState.RUNNING
    status_doc = _OBJ.validate_json((home / "state" / "deploy-runs" / "v3.json").read_bytes())
    assert status_doc["status"] == "failed"


def test_activate_detached_spawns_one_process(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    home.mkdir()
    config = home / "host.json"
    _ = config.write_text(_host_json(home), encoding="utf-8")

    src1 = _make_source(tmp_path, "repo-v1")
    src2 = _make_source(tmp_path, "repo-v2")
    spawned: list[tuple[list[str], Path]] = []

    def fake_spawn(args: Sequence[str], log_path: Path) -> int:
        spawned.append((list(args), log_path))
        return 42424

    def noop_run(
        _args: Sequence[str],
        _env: dict[str, str] | None = None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        return 0, ""

    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        supervisor=FakeProcessSupervisor(),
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
    assert spawned[0][0][1:5] == [
        "-m",
        "scripts.host_ops.host_deploy.cli",
        "host",
        "activate",
    ]
    assert "pid=42424" in detached.message

    _ = deployer.activate("v2", force=True)
    assert (home / "current").resolve() == (home / "releases" / "v2").resolve()


def test_activate_bootstraps_an_unloaded_host(tmp_path: Path) -> None:
    home = tmp_path / "host"
    home.mkdir()
    user_home = tmp_path / "user"
    installed = user_home / "Library" / "LaunchAgents" / "io.meiva.host.mini.plist"
    installed.parent.mkdir(parents=True)
    installed.touch()
    supervisor = FakeProcessSupervisor()
    service = ServiceRef("io.meiva.host.mini", 501)
    _ = (home / "host.json").write_text(
        _host_json(home, label="io.meiva.host.mini"), encoding="utf-8"
    )

    def run(
        args: Sequence[str],
        _env: dict[str, str] | None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        assert "-c" in args
        return 0, ""

    deployer = NodeDeployer(
        home=home,
        config_path=home / "host.json",
        user_home=user_home,
        port=18281,
        label="io.meiva.host.mini",
        uid=501,
        supervisor=supervisor,
        run_subprocess=run,
        probe_url=lambda _url, _timeout: True,
    )
    v1, v2 = (home / "releases" / name for name in ("v1", "v2"))
    _ = deployer.stage(_make_source(tmp_path, "repo-v1"), release_id=v1.name)
    _ = deployer.stage(_make_source(tmp_path, "repo-v2"), release_id=v2.name)
    plists = [home / "state" / "deploy-runs" / f"{release.name}.host.plist" for release in (v2, v1)]
    (home / "current").symlink_to(v1)

    assert deployer.activate(v2.name, force=True).status == "active"
    assert all(plist.is_file() for plist in plists)
    new_plist = plists[0]
    restarts = [call for call in supervisor.calls if call.action == "restart"]
    assert len(restarts) == 1
    assert restarts[0].service == service and restarts[0].unit_path == new_plist


def test_start_loads_installed_job_and_stop_waits_for_its_pid(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    label = "io.meiva.host.mini"
    plist = user_home / "Library" / "LaunchAgents" / f"{label}.plist"
    probes: list[str] = []
    supervisor = FakeProcessSupervisor()
    service = ServiceRef(label, 501)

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
        supervisor=supervisor,
        probe_url=healthy,
    )
    deployer.start()
    assert supervisor.current(service).state is ServiceState.RUNNING
    deployer.stop()

    assert probes == ["http://127.0.0.1:18281/healthz", "http://127.0.0.1:8280/healthz"]
    assert [(call.action, call.unit_path) for call in supervisor.calls] == [
        ("start", plist),
        ("stop", None),
    ]
    assert supervisor.current(service).state is ServiceState.NOT_LOADED


def test_drain_scopes_to_active_configured_agents(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    _seed_sqlite_databases(home)
    archived = home / "state" / "agents" / "0190a000-0000-7000-8000-000000000099"
    archived.mkdir(parents=True)
    with sqlite3.connect(str(archived / "agent.db")) as conn:
        _ = conn.execute("CREATE TABLE host_turns (inbox_id INTEGER PRIMARY KEY, status TEXT)")
        _ = conn.execute("INSERT INTO host_turns VALUES (1, 'running')")
    config = home / "host.json"
    _ = config.write_text(_host_json(home), encoding="utf-8")
    src = _make_source(tmp_path, "repo-scoped")

    def noop_run(
        _args: Sequence[str],
        _env: dict[str, str] | None = None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        return 0, ""

    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        supervisor=FakeProcessSupervisor(),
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


def test_node_deploy_graceful_restart_on_activate(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    user_home.mkdir()
    home.mkdir()
    config = home / "host.json"
    _ = config.write_text(_host_json(home), encoding="utf-8")

    src1 = _make_source(tmp_path, "repo-v1")
    src2 = _make_source(tmp_path, "repo-v2")
    service = ServiceRef("com.meiva.agent-host", 501)
    supervisor = FakeProcessSupervisor(initial={service: ProcessStatus(ServiceState.RUNNING, 8801)})
    mono = [0.0]

    def fake_run(
        args: Sequence[str],
        _env: dict[str, str] | None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        assert "-c" in args
        return 0, ""

    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        uid=501,
        monotonic=lambda: mono[0],
        sleep=lambda secs: mono.__setitem__(0, mono[0] + secs),
        supervisor=supervisor,
        run_subprocess=fake_run,
        probe_url=lambda _url, _t: True,
    )
    _ = deployer.stage(src1, release_id="v1")
    _ = deployer.activate("v1", force=True)
    _ = deployer.stage(src2, release_id="v2")
    _ = deployer.activate("v2", force=True)
    _ = deployer.stage(_make_source(tmp_path, "repo-v3"), release_id="v3")
    supervisor.calls.clear()
    supervisor.set_running(service, 9901)
    _ = deployer.activate("v3", force=True)

    assert [(call.action, call.service) for call in supervisor.calls] == [("restart", service)]
    assert supervisor.calls[0].old_pid == 9901
    assert supervisor.current(service).state is ServiceState.RUNNING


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
        return 0, ""

    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=user_home,
        port=18281,
        uid=501,
        clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
        supervisor=FakeProcessSupervisor(),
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


def test_local_prepared_release_uses_the_fleet_updater_and_web_config(tmp_path: Path) -> None:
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
        "host": {"browser_session_db": str(home / "state" / "sessions.sqlite3")},
    }
    _ = config.write_text(json.dumps(doc))
    deployer = NodeDeployer(
        home=home,
        config_path=config,
        user_home=tmp_path,
        port=18281,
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
        "io.meiva.host.mini",
        "io.meiva.web.mini",
        8291,
    )
    assert spec.port == 19281
    assert spec.plist_path is None
