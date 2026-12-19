from __future__ import annotations

import asyncio
import plistlib
import sqlite3
import stat
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.daemon.http_transport import start_daemon_http
from base.db.sqlite.schema import ensure_database
from base.db.sqlite.schemas.host import HOST_DB
from base.host.system.process_supervisor import ProcessStatus, ServiceRef, ServiceState
from base.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from services.agent_runner.browser_http.app import create_browser_app
from services.agent_runner.host_deploy.config import LocalDeployConfig
from services.agent_runner.host_deploy.contracts import (
    ActivateSpec,
    HostLayout,
    SubprocessRunner,
)
from services.agent_runner.host_deploy.fs_ops import atomic_symlink
from services.agent_runner.host_deploy.launchd import (
    reap_stale_deploy_plists,
)
from services.agent_runner.host_deploy.peer_routes import (
    PeerDeployService,
    build_deploy_route_table,
)
from services.agent_runner.host_deploy.plist import (
    deploy_plist_label,
    host_plist_label,
    render_deploy_plist,
    render_host_plist,
)
from services.agent_runner.host_deploy.updater import (
    load_activate_spec,
    run_transient_update,
)
from services.agent_runner.host_deploy.wire import (
    DEPLOY_ACTIVATE_PATH,
    DEPLOY_BUNDLE_PATH,
    DEPLOY_PREPARE_PATH,
    DEPLOY_STATUS_PATH,
    DeployAction,
    DeployActionRequest,
    DeployActivateReply,
    DeployErrorReply,
    DeployPrepareReply,
    DeployPrepareRequest,
    DeployStatusReply,
    ReleaseAnnouncement,
)

_NODE_JSON = '{"node":"mini"}'

_OBJ = TypeAdapter(dict[str, object])
_COMMIT_V1 = "1" * 40
_COMMIT_V2 = "2" * 40


def _seed_staged_release(layout: HostLayout, release_id: str, commit_sha: str) -> None:
    rel_dir = layout.releases_dir / release_id
    (rel_dir / "services" / "agent_runner" / "agent_host" / "invocation" / "host_runtime").mkdir(
        parents=True
    )
    _ = (rel_dir / RELEASE_RECORD).write_text(
        ReleaseRecord(
            commit=commit_sha, code_version=2, committed_at="2026-12-16T00:00:00+00:00"
        ).to_json(),
        encoding="utf-8",
    )
    py = rel_dir / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    _ = py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    py.chmod(0o755)


def _seed_databases(host_home: Path) -> Path:
    state_dir = host_home / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    for db_name in ("runtime-overrides.sqlite3",):
        with sqlite3.connect(str(state_dir / db_name)) as conn:
            _ = conn.execute("CREATE TABLE meta (v INTEGER)")
            _ = conn.execute("INSERT INTO meta VALUES (1)")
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
    agent_db = state_dir / "agents" / "0190a000-0000-7000-8000-000000000001" / "agent.db"
    agent_db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(agent_db)) as conn:
        _ = conn.execute("CREATE TABLE host_turns (inbox_id INTEGER PRIMARY KEY, status TEXT)")
        _ = conn.execute("INSERT INTO host_turns VALUES (1, 'running')")
    return agent_db


async def _wait_ready(client: httpx.AsyncClient, port: int) -> None:
    for _ in range(100):
        with suppress(httpx.RequestError):
            resp = await client.get(f"http://127.0.0.1:{port}/healthz")
            if resp.status_code == 200:
                return
        await asyncio.sleep(0.02)
    pytest.fail("peer listener did not become ready")


async def test_peer_deploy_fails_closed_without_deploy_config(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    port = unused_tcp_port_factory()
    home = tmp_path / "host"
    home.mkdir()

    svc = PeerDeployService(
        host_home=home,
        config_path=home / "host.json",
        user_home=tmp_path,
        local_node="mini",
        port=18281,
        uid=501,
        deploy_config=None,
        supervisor=FakeProcessSupervisor(),
        clock=lambda: now,
    )
    table = build_deploy_route_table(svc)
    server = await start_daemon_http(
        host="127.0.0.1",
        port=port,
        health_response=lambda: (200, b'{"ok":true}'),
        extra_routes={("POST", p): h for p, h, _ in table},
        body_limits={("POST", p): lim for p, _, lim in table},
    )
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            await _wait_ready(client, port)
            ann = ReleaseAnnouncement(
                release_id="rel-v2",
                commit_sha=_COMMIT_V2,
                bundle_sha256="a" * 64,
                bundle_bytes=10,
                source_node="air",
            )
            bundle_req = DeployActionRequest(
                target_node="mini",
                action="bundle",
                release_id="rel-v2",
            )
            bundle_resp = await client.post(
                f"http://127.0.0.1:{port}{DEPLOY_BUNDLE_PATH}",
                content=bundle_req.model_dump_json().encode(),
            )
            assert bundle_resp.status_code == 403

            prep = DeployPrepareRequest(announcement=ann)
            resp = await client.post(
                f"http://127.0.0.1:{port}{DEPLOY_PREPARE_PATH}",
                content=prep.model_dump_json().encode(),
            )
            assert resp.status_code == 403

            act_req = DeployActionRequest(
                target_node="mini",
                action="activate",
                release_id="rel-v2",
            )
            act_resp = await client.post(
                f"http://127.0.0.1:{port}{DEPLOY_ACTIVATE_PATH}",
                content=act_req.model_dump_json().encode(),
            )
            assert act_resp.status_code == 403

            st_req = DeployActionRequest(
                target_node="mini",
                action="status",
                release_id="rel-v2",
            )
            st_resp = await client.post(
                f"http://127.0.0.1:{port}{DEPLOY_STATUS_PATH}",
                content=st_req.model_dump_json().encode(),
            )
            assert st_resp.status_code == 403
    finally:
        server.close()
        await server.wait_closed()


def _run_updater_for_v2(
    layout: HostLayout,
    agent_db: Path,
    now: datetime,
    expected_label: str,
) -> None:
    spec_path = layout.deploy_runs_dir / "rel-v2.spec.json"
    spec = load_activate_spec(spec_path)
    mono = [0.0]
    supervisor = FakeProcessSupervisor(
        initial={
            ServiceRef("io.meiva.host.mini", 501): ProcessStatus(ServiceState.RUNNING, 1001),
            ServiceRef("io.meiva.web.mini", 501): ProcessStatus(ServiceState.RUNNING, 2001),
        }
    )

    def updater_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        if args[0] == "/usr/sbin/lsof":
            web_root = layout.current_link.resolve() / "ui" / "web"
            return (0, f"n{web_root}\n") if "-d" in args else (0, "n127.0.0.1:8290\n")
        return 0, ""

    def updater_sleep(secs: float) -> None:
        mono[0] += secs
        if mono[0] == secs:
            with sqlite3.connect(str(agent_db)) as conn:
                _ = conn.execute("UPDATE host_turns SET status = 'completed'")

    final = run_transient_update(
        spec,
        clock=lambda: now,
        monotonic=lambda: mono[0],
        sleep=updater_sleep,
        supervisor=supervisor,
        run_subprocess=updater_run,
        probe_health=lambda _u, _t: (True, _COMMIT_V2),
        probe_url=lambda _u, _t: True,
        http_post=lambda _u, _b, _t, _s: (404, {}),
        spec_path=spec_path,
    )
    assert final.status == "active"
    removed = [call for call in supervisor.calls if call.action == "remove"]
    assert removed and removed[-1].service.label == expected_label


def _setup_activate_fixture(
    tmp_path: Path,
    now: datetime,
) -> tuple[HostLayout, Path, Path, PeerDeployService, Path, FakeProcessSupervisor]:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    agents_dir = user_home / "Library" / "LaunchAgents"
    home.mkdir()
    agents_dir.mkdir(parents=True)
    cfg_path = home / "host.json"
    _ = cfg_path.write_text(_NODE_JSON, encoding="utf-8")

    layout = HostLayout(home)
    _seed_staged_release(layout, "rel-v0", _COMMIT_V1)
    _seed_staged_release(layout, "rel-v1", _COMMIT_V1)
    _seed_staged_release(layout, "rel-v2", _COMMIT_V2)
    atomic_symlink(layout.previous_link, layout.releases_dir / "rel-v0")
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-v1")
    for label in ("io.meiva.host.mini", "io.meiva.web.mini"):
        _ = (agents_dir / f"{label}.plist").write_text("", encoding="utf-8")
    agent_db = _seed_databases(home)
    supervisor = FakeProcessSupervisor()

    deploy_cfg = LocalDeployConfig(
        python_bin=Path("/opt/homebrew/bin/python3.12"),
        uv_bin=Path("/opt/homebrew/bin/uv"),
        node_bin=Path("/opt/homebrew/bin/node"),
        pnpm_bin=Path("/opt/homebrew/bin/pnpm"),
        host_label="io.meiva.host.mini",
        web_label="io.meiva.web.mini",
        browser_port=8280,
        web_port=8290,
        keep_releases=2,
    )
    svc = PeerDeployService(
        host_home=home,
        config_path=cfg_path,
        user_home=user_home,
        local_node="mini",
        port=18281,
        uid=501,
        deploy_config=deploy_cfg,
        supervisor=supervisor,
        clock=lambda: now,
        launch_agents_dir=agents_dir,
    )
    return layout, home, agent_db, svc, agents_dir, supervisor


async def _activate_via_peer(
    client: httpx.AsyncClient, port: int
) -> tuple[DeployActionRequest, str, Path]:
    act_req = DeployActionRequest(
        target_node="mini",
        action="activate",
        release_id="rel-v2",
        drain_timeout_s=5.0,
        health_timeout_s=2.0,
        web_health_timeout_s=2.0,
    )
    act_resp = await client.post(
        f"http://127.0.0.1:{port}{DEPLOY_ACTIVATE_PATH}",
        content=act_req.model_dump_json().encode(),
    )
    assert act_resp.status_code == 200
    act_body = _OBJ.validate_python(act_resp.json())
    assert act_body["status"] == "scheduled"
    return act_req, deploy_plist_label("mini", "rel-v2"), Path(str(act_body["plist_path"]))


def _assert_deploy_unit_installed(
    supervisor: FakeProcessSupervisor, expected_label: str, plist_path: Path
) -> None:
    plist_doc = _OBJ.validate_python(plistlib.loads(plist_path.read_bytes()))
    mode = stat.S_IMODE(plist_path.stat().st_mode)
    assert (plist_doc["Label"], mode) == (expected_label, 0o600)
    assert (plist_doc["RunAtLoad"], plist_doc["KeepAlive"]) == (True, False)
    installs = [call for call in supervisor.calls if call.action == "install"]
    assert len(installs) == 2
    for install in installs:
        assert (install.service, install.unit_path) == (
            ServiceRef(expected_label, 501),
            plist_path,
        )
    assert not installs[0].started
    assert installs[1].started and installs[1].replace_loaded
    assert supervisor.current(ServiceRef(expected_label, 501)).state is ServiceState.RUNNING


async def _exercise_activate_and_status(
    client: httpx.AsyncClient,
    port: int,
    now: datetime,
    layout: HostLayout,
    agent_db: Path,
    supervisor: FakeProcessSupervisor,
) -> None:
    act_req, expected_label, plist_path = await _activate_via_peer(client, port)
    _assert_deploy_unit_installed(supervisor, expected_label, plist_path)
    dup_resp = await client.post(
        f"http://127.0.0.1:{port}{DEPLOY_ACTIVATE_PATH}",
        content=act_req.model_dump_json().encode(),
    )
    assert dup_resp.status_code == 409
    _run_updater_for_v2(layout, agent_db, now, expected_label)
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-v2").resolve()
    assert layout.previous_link.resolve() == (layout.releases_dir / "rel-v1").resolve()
    # The update prunes locally once it is active: current and previous stay, older goes.
    assert not (layout.releases_dir / "rel-v0").exists()
    assert not plist_path.exists()
    st_req = DeployActionRequest(
        target_node="mini",
        action="status",
        release_id="rel-v2",
    )
    st_resp = await client.post(
        f"http://127.0.0.1:{port}{DEPLOY_STATUS_PATH}",
        content=st_req.model_dump_json().encode(),
    )
    assert st_resp.status_code == 200
    st_doc = _OBJ.validate_python(st_resp.json())
    assert st_doc["status"] == "active" and st_doc["ok"] is True


async def test_deploy_activate_schedules_launchd_and_transient_updater_runs_end_to_end(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    port = unused_tcp_port_factory()
    layout, _home, agent_db, svc, _agents_dir, supervisor = _setup_activate_fixture(tmp_path, now)
    table = build_deploy_route_table(svc)
    server = await start_daemon_http(
        host="127.0.0.1",
        port=port,
        health_response=lambda: (200, b'{"ok":true}'),
        extra_routes={("POST", p): h for p, h, _ in table},
        body_limits={("POST", p): lim for p, _, lim in table},
    )
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            await _wait_ready(client, port)
            await _exercise_activate_and_status(client, port, now, layout, agent_db, supervisor)
    finally:
        server.close()
        await server.wait_closed()


def _seed_transient_update(
    tmp_path: Path,
) -> tuple[HostLayout, Path, Path, Path, Path, ActivateSpec]:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    agents_dir = user_home / "Library" / "LaunchAgents"
    home.mkdir()
    agents_dir.mkdir(parents=True)
    cfg_path = home / "host.json"
    _ = cfg_path.write_text(_NODE_JSON, encoding="utf-8")
    layout = HostLayout(home)
    _seed_staged_release(layout, "rel-v1", _COMMIT_V1)
    _seed_staged_release(layout, "rel-v2", _COMMIT_V2)
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-v1")
    for label in ("io.meiva.host.mini", "io.meiva.web.mini"):
        _ = (agents_dir / f"{label}.plist").write_text("", encoding="utf-8")
    plist_path = agents_dir / f"{deploy_plist_label('mini', 'rel-v2')}.plist"
    _ = plist_path.write_bytes(b"<plist/>")
    spec = ActivateSpec(
        release_id="rel-v2",
        commit_sha=_COMMIT_V2,
        host_home=str(home),
        config_path=str(cfg_path),
        user_home=str(user_home),
        node_name="mini",
        launch_agents_dir=str(agents_dir),
        uid=501,
        port=18281,
        browser_port=8280,
        web_port=8290,
        host_label="io.meiva.host.mini",
        web_label="io.meiva.web.mini",
        deploy_label=deploy_plist_label("mini", "rel-v2"),
        plist_path=str(plist_path),
        health_timeout_s=0.3,
        web_health_timeout_s=0.3,
        force=True,
    )
    return layout, home, user_home, agents_dir, plist_path, spec


def _lsof_runner(layout: HostLayout) -> SubprocessRunner:
    def fake_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        if args[0] == "/usr/sbin/lsof":
            root = layout.current_link.resolve() / "ui" / "web"
            return (0, f"n{root}\n") if "-d" in args else (0, "n127.0.0.1:8290\n")
        return 0, ""

    return fake_run


def test_transient_updater_fails_on_sha_mismatch_and_stays_put(tmp_path: Path) -> None:
    layout, _home, _user_home, _agents_dir, plist_path, spec = _seed_transient_update(tmp_path)
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    mono = [0.0]
    supervisor = FakeProcessSupervisor(
        initial={
            ServiceRef("io.meiva.host.mini", 501): ProcessStatus(ServiceState.RUNNING, 9999),
            ServiceRef("io.meiva.web.mini", 501): ProcessStatus(ServiceState.RUNNING, 9999),
        }
    )
    res = run_transient_update(
        spec,
        clock=lambda: now,
        monotonic=lambda: mono[0],
        sleep=lambda secs: mono.__setitem__(0, mono[0] + secs),
        supervisor=supervisor,
        run_subprocess=_lsof_runner(layout),
        probe_health=lambda _url, _t: (True, _COMMIT_V1),
        probe_url=lambda _url, _t: True,
    )
    assert res.status == "failed"
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-v2").resolve()
    assert layout.previous_link.resolve() == (layout.releases_dir / "rel-v1").resolve()
    assert not plist_path.exists()
    removed = [call for call in supervisor.calls if call.action == "remove"]
    assert removed and removed[-1].service.label == spec.deploy_label
    doc = _OBJ.validate_json((layout.deploy_runs_dir / "rel-v2.json").read_bytes())
    assert doc["status"] == "failed" and doc["ok"] is False
    # The host failed its health probe, so the web was never reached.
    assert doc["restarted_services"] == ["host"] and doc["failed_service"] == "host"
    assert not any(
        call.service.label == "io.meiva.web.mini"
        for call in supervisor.calls
        if call.action in ("reload", "restart")
    )


def test_reap_preserves_active_updater_and_removes_stale_deploy_plist(tmp_path: Path) -> None:
    layout, home, user_home, agents_dir, plist_path, _spec = _seed_transient_update(tmp_path)
    plist_path.unlink()
    stale = agents_dir / f"{deploy_plist_label('mini', 'rel-stale')}.plist"
    active = agents_dir / f"{deploy_plist_label('mini', 'rel-active')}.plist"
    _ = stale.write_bytes(b"<plist/>")
    _ = active.write_bytes(b"<plist/>")
    layout.deploy_runs_dir.mkdir(parents=True, exist_ok=True)
    _ = (layout.deploy_runs_dir / "rel-active.json").write_text('{"status":"activating"}\n')
    _ = (layout.deploy_runs_dir / "rel-stale.json").write_text('{"status":"active"}\n')
    supervisor = FakeProcessSupervisor()
    supervisor.set_running(ServiceRef(deploy_plist_label("mini", "rel-active"), 501), 7777)
    reaped = reap_stale_deploy_plists(
        host_home=home,
        user_home=user_home,
        node="mini",
        uid=501,
        supervisor=supervisor,
        launch_agents_dir=agents_dir,
    )
    assert reaped == (deploy_plist_label("mini", "rel-stale"),)
    assert not stale.exists()
    assert active.exists()


async def test_browser_http_healthz_reports_commit_sha() -> None:
    async def fake_call(_path: str, _payload: dict[str, object]):
        raise AssertionError("not called")

    app = create_browser_app(
        fake_call,
        gateway_token_digest="a" * 64,
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "sess",
        commit_sha=_COMMIT_V2,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "sha": _COMMIT_V2}


def test_plist_validation_preserves_venv_symlink_and_allows_toolchain_and_cutover_home(
    tmp_path: Path,
) -> None:
    toolchain_py = (
        tmp_path
        / ".codex"
        / "staging"
        / "metaharness"
        / "3b252f078c"
        / "toolchain"
        / "python"
        / "bin"
        / "python3.12"
    )
    toolchain_py.parent.mkdir(parents=True)
    _ = toolchain_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    toolchain_py.chmod(0o755)

    host_home = tmp_path / "host"
    rel_dir = host_home / "releases" / "rel-1234"
    src_dir = rel_dir / "source"
    src_dir.mkdir(parents=True)
    venv_py = src_dir / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.symlink_to(toolchain_py)
    (rel_dir / ".venv").symlink_to(Path("source") / ".venv")

    spec_path = host_home / "state" / "deploy-runs" / "rel-1234.spec.json"
    spec_path.parent.mkdir(parents=True)
    _ = spec_path.write_text("{}", encoding="utf-8")

    # Venv symlink is preserved (not resolved to base toolchain) so pyvenv.cfg remains active.
    plist_bytes = render_deploy_plist(
        host_home=host_home,
        user_home=tmp_path,
        python_bin=rel_dir / ".venv" / "bin" / "python",
        source_root=src_dir,
        spec_path=spec_path,
        release_id="rel-1234",
        label=deploy_plist_label("main-mini", "rel-1234"),
    )
    parsed = _OBJ.validate_python(plistlib.loads(plist_bytes))
    assert parsed["ProgramArguments"] == [
        str(venv_py.parent.resolve() / "python"),
        "-m",
        "services.agent_runner.host_deploy.updater",
        "--spec",
        str(spec_path.resolve()),
    ]

    # Direct toolchain fallback python + toolchain PATH are allowed.
    fallback_bytes = render_deploy_plist(
        host_home=host_home,
        user_home=tmp_path,
        python_bin=toolchain_py,
        source_root=src_dir,
        spec_path=spec_path,
        release_id="rel-1234",
        label=deploy_plist_label("main-mini", "rel-1234"),
        extra_path=f"{toolchain_py.parent}:/opt/homebrew/bin:/usr/bin:/bin",
    )
    assert toolchain_py.name in str(_OBJ.validate_python(plistlib.loads(fallback_bytes)))

    # Cutover host_home (e.g. office-air/office-mini) is allowed as the configured root,
    # while paths outside host_home referencing another cutover or legacy source tree are rejected.
    cutover_home = tmp_path / ".meiva-cutover-office-air-501" / "node-home"
    cutover_src = cutover_home / "releases" / "rel-1234" / "source"
    cutover_src.mkdir(parents=True)
    cutover_spec = cutover_home / "state" / "deploy-runs" / "rel-1234.spec.json"
    cutover_spec.parent.mkdir(parents=True)
    _ = cutover_spec.write_text("{}", encoding="utf-8")
    cutover_bytes = render_deploy_plist(
        host_home=cutover_home,
        user_home=tmp_path,
        python_bin=toolchain_py,
        source_root=cutover_src,
        spec_path=cutover_spec,
        release_id="rel-1234",
        label=deploy_plist_label("office-air", "rel-1234"),
    )
    assert cutover_home.name in str(_OBJ.validate_python(plistlib.loads(cutover_bytes)))

    for bad_source in (
        tmp_path / ".codex" / "staging" / "metaharness" / "source",
        tmp_path / ".codex" / "staging" / "metaharness" / "source-deltas" / "d1",
        tmp_path / ".codex" / "staging" / "metaharness" / "cumulative-roll" / "r1",
        tmp_path / ".meiva-cutover-other" / "node-home" / "source",
    ):
        with pytest.raises(ValueError, match="legacy staging paths"):
            _ = render_deploy_plist(
                host_home=cutover_home,
                user_home=tmp_path,
                python_bin=toolchain_py,
                source_root=bad_source,
                spec_path=cutover_spec,
                release_id="rel-1234",
                label=deploy_plist_label("office-air", "rel-1234"),
            )

    with pytest.raises(ValueError, match="legacy staging paths"):
        _ = render_deploy_plist(
            host_home=host_home,
            user_home=tmp_path,
            python_bin=toolchain_py,
            source_root=src_dir,
            spec_path=spec_path,
            release_id="rel-1234",
            label=deploy_plist_label("main-mini", "rel-1234"),
            extra_path=f"{toolchain_py.parent}:{tmp_path / '.codex/staging/metaharness/source'}",
        )

    # render_host_plist allows toolchain python_bin, while still rejecting cutover host_home.
    _ = render_host_plist(
        host_home=host_home,
        config_path=host_home / "host.json",
        user_home=tmp_path,
        entry_script=host_home / "bin" / "node_entry.py",
        python_bin=toolchain_py,
        label=host_plist_label("main-mini"),
    )
    with pytest.raises(ValueError, match="legacy staging paths"):
        _ = render_host_plist(
            host_home=cutover_home,
            config_path=cutover_home / "host.json",
            user_home=tmp_path,
            entry_script=cutover_home / "bin" / "node_entry.py",
            python_bin=toolchain_py,
            label=host_plist_label("office-air"),
        )


async def test_deploy_activate_succeeds_with_toolchain_symlinked_venv(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    port = unused_tcp_port_factory()
    layout, _home, _agent_db, svc, _agents_dir, _supervisor = _setup_activate_fixture(tmp_path, now)
    toolchain_py = (
        tmp_path
        / ".codex"
        / "staging"
        / "metaharness"
        / "3b252f078c"
        / "toolchain"
        / "python"
        / "bin"
        / "python3.12"
    )
    toolchain_py.parent.mkdir(parents=True)
    _ = toolchain_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    toolchain_py.chmod(0o755)
    venv_py = layout.releases_dir / "rel-v2" / ".venv" / "bin" / "python"
    venv_py.unlink()
    venv_py.symlink_to(toolchain_py)

    table = build_deploy_route_table(svc)
    server = await start_daemon_http(
        host="127.0.0.1",
        port=port,
        health_response=lambda: (200, b'{"ok":true}'),
        extra_routes={("POST", p): h for p, h, _ in table},
        body_limits={("POST", p): lim for p, _, lim in table},
    )
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            await _wait_ready(client, port)
            act_req = DeployActionRequest(
                target_node="mini",
                action="activate",
                release_id="rel-v2",
            )
            resp = await client.post(
                f"http://127.0.0.1:{port}{DEPLOY_ACTIVATE_PATH}",
                content=act_req.model_dump_json().encode(),
            )
            assert resp.status_code == 200
            body = _OBJ.validate_python(resp.json())
            plist_doc = _OBJ.validate_python(
                plistlib.loads(Path(str(body["plist_path"])).read_bytes())
            )
            prog = plist_doc["ProgramArguments"]
            assert isinstance(prog, list)
            assert prog[0] == str(venv_py.resolve().parent / "python") or prog[0] == str(
                venv_py.parent.resolve() / "python"
            )
    finally:
        server.close()
        await server.wait_closed()


def test_deploy_reply_models_are_closed() -> None:
    prepare = DeployPrepareReply(
        release_id="rel-v2",
        status="staged",
        commit_sha=_COMMIT_V2,
        message="Staged release rel-v2",
        bundle_kind="full",
        cache_hits=("venv",),
    )
    assert DeployPrepareReply.model_validate_json(prepare.model_dump_json()) == prepare
    activate = DeployActivateReply(
        release_id="rel-v2",
        deploy_label="io.meiva.deploy.mini.rel-v2",
        plist_path="/srv/meiva/deploy.plist",
        message="Scheduled",
    )
    assert DeployActivateReply.model_validate_json(activate.model_dump_json()) == activate
    status = DeployStatusReply(
        release_id="rel-v2",
        status="active",
        current_target="/releases/rel-v2",
        previous_target=None,
        message="Activated",
        updated_at="2026-12-16T12:00:00Z",
        ok=True,
    )
    assert DeployStatusReply.model_validate_json(status.model_dump_json()) == status
    for model, payload in (
        (DeployPrepareReply, '{"release_id":"rel-v2"}'),
        (DeployActivateReply, '{"release_id":"rel-v2","status":"active"}'),
        (DeployStatusReply, '{"release_id":"rel-v2","extra":1}'),
        (DeployErrorReply, '{"error":"x","extra":1}'),
    ):
        with pytest.raises(ValueError):
            _ = model.model_validate_json(payload)


def _deploy_action(target: str, name: DeployAction, release_id: str = "rel-v2") -> bytes:
    return (
        DeployActionRequest(
            target_node=target,
            action=name,
            release_id=release_id,
        )
        .model_dump_json()
        .encode()
    )


@pytest.fixture
async def deploy_peer_http(tmp_path: Path, unused_tcp_port_factory: Callable[[], int]):
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    port = unused_tcp_port_factory()
    layout, _home, _agent_db, svc, _agents_dir, _supervisor = _setup_activate_fixture(tmp_path, now)
    (layout.deploy_artifacts_dir / "rel-v2").mkdir(parents=True)
    _ = (layout.deploy_artifacts_dir / "rel-v2" / "full.bundle").write_bytes(b"bundle")
    table = build_deploy_route_table(svc)
    server = await start_daemon_http(
        host="127.0.0.1",
        port=port,
        health_response=lambda: (200, b'{"ok":true}'),
        extra_routes={("POST", p): h for p, h, _ in table},
        body_limits={("POST", p): lim for p, _, lim in table},
    )
    try:
        yield port
    finally:
        server.close()
        await server.wait_closed()


async def test_deploy_peer_http_routes_reject_invalid_requests(
    deploy_peer_http: int,
) -> None:
    port = deploy_peer_http
    async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
        await _wait_ready(client, port)
        base = f"http://127.0.0.1:{port}"
        for path, expected in (
            (DEPLOY_BUNDLE_PATH, "invalid deploy-bundle request"),
            (DEPLOY_PREPARE_PATH, "invalid deploy-prepare request"),
            (DEPLOY_ACTIVATE_PATH, "invalid deploy-activate request"),
            (DEPLOY_STATUS_PATH, "invalid deploy-status request"),
        ):
            bad = await client.post(f"{base}{path}", content=b"{}")
            assert (bad.status_code, DeployErrorReply.model_validate_json(bad.content)) == (
                400,
                DeployErrorReply(error=expected),
            )
        wrong = await client.post(
            f"{base}{DEPLOY_BUNDLE_PATH}", content=_deploy_action("air", "bundle")
        )
        assert wrong.status_code == 403
        assert DeployErrorReply.model_validate_json(wrong.content).error
        mismatch = await client.post(
            f"{base}{DEPLOY_BUNDLE_PATH}", content=_deploy_action("mini", "status")
        )
        assert mismatch.status_code == 400
        missing_bundle = await client.post(
            f"{base}{DEPLOY_BUNDLE_PATH}", content=_deploy_action("mini", "bundle", "rel-missing")
        )
        assert missing_bundle.status_code == 404
        served = await client.post(
            f"{base}{DEPLOY_BUNDLE_PATH}", content=_deploy_action("mini", "bundle")
        )
        assert (served.status_code, served.content) == (200, b"bundle")
        missing_status = await client.post(
            f"{base}{DEPLOY_STATUS_PATH}", content=_deploy_action("mini", "status", "rel-missing")
        )
        assert missing_status.status_code == 404


async def test_deploy_peer_http_prepare_failure_keeps_release_id(
    deploy_peer_http: int,
) -> None:
    port = deploy_peer_http
    ann = ReleaseAnnouncement(
        release_id="rel-missing",
        commit_sha=_COMMIT_V2,
        bundle_sha256="a" * 64,
        bundle_bytes=10,
        source_node="mini",
    )
    async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
        await _wait_ready(client, port)
        failed = await client.post(
            f"http://127.0.0.1:{port}{DEPLOY_PREPARE_PATH}",
            content=DeployPrepareRequest(announcement=ann).model_dump_json().encode(),
        )
        assert failed.status_code == 500
        assert DeployErrorReply.model_validate_json(failed.content).release_id == "rel-missing"


async def test_deploy_peer_http_activate_and_status_reply_models(
    deploy_peer_http: int,
) -> None:
    port = deploy_peer_http
    base = f"http://127.0.0.1:{port}"
    async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
        await _wait_ready(client, port)
        missing_release = await client.post(
            f"{base}{DEPLOY_ACTIVATE_PATH}",
            content=_deploy_action("mini", "activate", "rel-missing"),
        )
        assert missing_release.status_code == 409
        scheduled = await client.post(
            f"{base}{DEPLOY_ACTIVATE_PATH}", content=_deploy_action("mini", "activate")
        )
        assert scheduled.status_code == 200
        activate_reply = DeployActivateReply.model_validate_json(scheduled.content)
        assert (activate_reply.release_id, activate_reply.status) == ("rel-v2", "scheduled")
        duplicate = await client.post(
            f"{base}{DEPLOY_ACTIVATE_PATH}", content=_deploy_action("mini", "activate")
        )
        assert duplicate.status_code == 409
        status_resp = await client.post(
            f"{base}{DEPLOY_STATUS_PATH}", content=_deploy_action("mini", "status")
        )
        assert status_resp.status_code == 200
        status_reply = DeployStatusReply.model_validate_json(status_resp.content)
        assert status_reply.release_id == "rel-v2" and status_reply.status == "scheduled"
        assert status_reply.deploy_label == activate_reply.deploy_label
