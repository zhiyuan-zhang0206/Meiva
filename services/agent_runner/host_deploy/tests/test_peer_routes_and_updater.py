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

from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import NodeKey
from base.daemon.http_transport import start_daemon_http
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from services.agent_runner.browser_http.app import create_browser_app
from services.agent_runner.host_deploy.config import LocalDeployConfig
from services.agent_runner.host_deploy.contracts import (
    ActivateSpec,
    HostLayout,
    read_deploy_decision,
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
    DEPLOY_DECIDE_PATH,
    DEPLOY_PREPARE_PATH,
    DEPLOY_STATUS_PATH,
    DeployActionRequest,
    DeployPrepareRequest,
    ReleaseAnnouncement,
    sign_deploy_action,
    sign_release_announcement,
)

# A legacy host.json roster: the deployer reads the active Agents from it before the import.
_NODE_JSON = '{"node":"mini","agents":[{"agent":"0190a000-0000-7000-8000-000000000001"}]}'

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
    for db_name in ("host.db", "node.db", "runtime-overrides.sqlite3"):
        with sqlite3.connect(str(state_dir / db_name)) as conn:
            _ = conn.execute("CREATE TABLE meta (v INTEGER)")
            _ = conn.execute("INSERT INTO meta VALUES (1)")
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
    membership = signed_membership(
        nodes=(NodeKey("air", public_key(KEYS["air"])), NodeKey("mini", public_key(KEYS["mini"])))
    )
    trust = verify_document(membership)
    home = tmp_path / "host"
    home.mkdir()
    key_file = home / "node-key.hex"
    _ = key_file.write_text(KEYS["mini"].private_bytes_raw().hex())
    key_file.chmod(0o600)

    svc = PeerDeployService(
        host_home=home,
        config_path=home / "node.json",
        user_home=tmp_path,
        local_node="mini",
        port=18281,
        uid=501,
        darwin=False,
        deploy_config=None,
        read_trust=lambda: trust,
        clock=lambda: now,
        mint_nonce=lambda: "nonce-1234",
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
                cluster=CLUSTER,
                release_id="rel-v2",
                commit_sha=_COMMIT_V2,
                bundle_sha256="a" * 64,
                bundle_bytes=10,
                source_node="air",
                issued_at_ms=int(now.timestamp() * 1000),
                expires_at_ms=int(now.timestamp() * 1000) + 60_000,
                nonce="n-12345678",
            )
            prep = DeployPrepareRequest(
                signed_announcement=sign_release_announcement(
                    ann, KEYS["air"].sign, signer_kind="node", signer_node="air"
                )
            )
            resp = await client.post(
                f"http://127.0.0.1:{port}{DEPLOY_PREPARE_PATH}",
                content=prep.model_dump_json().encode(),
            )
            assert resp.status_code == 403

            act_req = DeployActionRequest(
                cluster=CLUSTER,
                target_node="mini",
                action="activate",
                release_id="rel-v2",
                source_node="air",
                issued_at_ms=int(now.timestamp() * 1000),
                nonce="n-22345678",
            )
            act_signed = sign_deploy_action(
                act_req, KEYS["air"].sign, signer_kind="node", signer_node="air"
            )
            act_resp = await client.post(
                f"http://127.0.0.1:{port}{DEPLOY_ACTIVATE_PATH}",
                content=act_signed.model_dump_json().encode(),
            )
            assert act_resp.status_code == 403

            st_req = DeployActionRequest(
                cluster=CLUSTER,
                target_node="mini",
                action="status",
                release_id="rel-v2",
                source_node="air",
                issued_at_ms=int(now.timestamp() * 1000),
                nonce="n-32345678",
            )
            st_signed = sign_deploy_action(
                st_req, KEYS["air"].sign, signer_kind="node", signer_node="air"
            )
            st_resp = await client.post(
                f"http://127.0.0.1:{port}{DEPLOY_STATUS_PATH}",
                content=st_signed.model_dump_json().encode(),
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
) -> tuple[list[list[str]], dict[str, object]]:
    spec_path = layout.deploy_runs_dir / "rel-v2.spec.json"
    spec = load_activate_spec(spec_path)
    updater_calls: list[list[str]] = []
    mono = [0.0]
    sleeps: list[float] = []
    running_pids: dict[str, int | None] = {
        "gui/501/io.meiva.host.mini": 1001,
        "gui/501/io.meiva.web.mini": 2001,
    }

    def updater_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        updater_calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            pid = running_pids.get(args[2])
            return (
                (0, f"\tstate = running\n\tpid = {pid}\n")
                if pid
                else (0, "\tstate = not running\n")
            )
        if args[:2] == ["launchctl", "bootout"]:
            running_pids[args[2]] = None
        elif args[:2] == ["launchctl", "bootstrap"]:
            running_pids[f"gui/501/{Path(args[3]).stem}"] = 9999
        elif args[0] == "kill":
            return 1, ""
        elif args[0] == "/usr/sbin/lsof":
            web_root = layout.current_link.resolve() / "ui" / "web"
            return (0, f"n{web_root}\n") if "-d" in args else (0, "n127.0.0.1:8290\n")
        return 0, ""

    def updater_sleep(secs: float) -> None:
        sleeps.append(secs)
        mono[0] += secs
        if len(sleeps) == 1:
            with sqlite3.connect(str(agent_db)) as conn:
                _ = conn.execute("UPDATE host_turns SET status = 'completed'")

    final = run_transient_update(
        spec,
        clock=lambda: now,
        monotonic=lambda: mono[0],
        sleep=updater_sleep,
        run_subprocess=updater_run,
        probe_health=lambda _u, _t: (True, _COMMIT_V2),
        probe_url=lambda _u, _t: True,
        http_post=lambda _u, _b, _t, _s: (404, {}),
        spec_path=spec_path,
    )
    assert final.status == "active"
    assert updater_calls[-1] == ["launchctl", "bootout", f"gui/501/{expected_label}"]
    return updater_calls, {"sleeps": sleeps}


def _setup_activate_fixture(
    tmp_path: Path,
    now: datetime,
    launchctl_calls: list[list[str]],
) -> tuple[HostLayout, Path, Path, Path, PeerDeployService, Path]:
    membership = signed_membership(
        nodes=(NodeKey("air", public_key(KEYS["air"])), NodeKey("mini", public_key(KEYS["mini"])))
    )
    trust = verify_document(membership)
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    agents_dir = user_home / "Library" / "LaunchAgents"
    home.mkdir()
    agents_dir.mkdir(parents=True)
    cfg_path = home / "node.json"
    _ = cfg_path.write_text(_NODE_JSON, encoding="utf-8")
    key_file = home / "node-key.hex"
    _ = key_file.write_text(KEYS["mini"].private_bytes_raw().hex())
    key_file.chmod(0o600)

    layout = HostLayout(home)
    _seed_staged_release(layout, "rel-v0", _COMMIT_V1)
    _seed_staged_release(layout, "rel-v1", _COMMIT_V1)
    _seed_staged_release(layout, "rel-v2", _COMMIT_V2)
    atomic_symlink(layout.previous_link, layout.releases_dir / "rel-v0")
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-v1")
    for label in ("io.meiva.host.mini", "io.meiva.web.mini"):
        _ = (agents_dir / f"{label}.plist").write_text("", encoding="utf-8")
    agent_db = _seed_databases(home)

    def fake_launchctl(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        launchctl_calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            return 0, "\tstate = running\n\tpid = 4242\n"
        return 0, ""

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
        controller_nodes=("air",),
    )
    svc = PeerDeployService(
        host_home=home,
        config_path=cfg_path,
        user_home=user_home,
        local_node="mini",
        port=18281,
        uid=501,
        darwin=False,
        deploy_config=deploy_cfg,
        read_trust=lambda: trust,
        clock=lambda: now,
        mint_nonce=lambda: "nonce-1234",
        run_subprocess=fake_launchctl,
        launch_agents_dir=agents_dir,
    )
    return layout, home, key_file, agent_db, svc, agents_dir


async def _exercise_activate_and_status(
    client: httpx.AsyncClient,
    port: int,
    now: datetime,
    layout: HostLayout,
    agent_db: Path,
    launchctl_calls: list[list[str]],
) -> None:
    act_req = DeployActionRequest(
        cluster=CLUSTER,
        target_node="mini",
        action="activate",
        release_id="rel-v2",
        drain_timeout_s=5.0,
        health_timeout_s=2.0,
        web_health_timeout_s=2.0,
        source_node="air",
        issued_at_ms=int(now.timestamp() * 1000),
        nonce="act-v2-0001",
    )
    act_signed = sign_deploy_action(
        act_req, KEYS["air"].sign, signer_kind="node", signer_node="air"
    )
    act_resp = await client.post(
        f"http://127.0.0.1:{port}{DEPLOY_ACTIVATE_PATH}",
        content=act_signed.model_dump_json().encode(),
    )
    assert act_resp.status_code == 200
    act_body = _OBJ.validate_python(act_resp.json())
    assert act_body["status"] == "scheduled"
    expected_label = deploy_plist_label("mini", "rel-v2")
    plist_path = Path(str(act_body["plist_path"]))
    plist_doc = _OBJ.validate_python(plistlib.loads(plist_path.read_bytes()))
    mode = stat.S_IMODE(plist_path.stat().st_mode)
    assert (plist_doc["Label"], mode) == (expected_label, 0o600)
    assert (plist_doc["RunAtLoad"], plist_doc["KeepAlive"]) == (True, False)
    assert launchctl_calls == [
        ["launchctl", "bootout", f"gui/501/{expected_label}"],
        ["launchctl", "bootstrap", "gui/501", str(plist_path)],
    ]

    dup_resp = await client.post(
        f"http://127.0.0.1:{port}{DEPLOY_ACTIVATE_PATH}",
        content=sign_deploy_action(
            act_req.model_copy(update={"nonce": "act-v2-0002"}),
            KEYS["air"].sign,
            signer_kind="node",
            signer_node="air",
        )
        .model_dump_json()
        .encode(),
    )
    assert dup_resp.status_code == 409

    _ = _run_updater_for_v2(layout, agent_db, now, expected_label)
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-v2").resolve()
    assert layout.previous_link.resolve() == (layout.releases_dir / "rel-v1").resolve()
    assert not (layout.releases_dir / "rel-v0").exists()
    assert (layout.backups_dir / "rel-v2" / "host.db").is_file()
    assert not plist_path.exists()

    st_req = DeployActionRequest(
        cluster=CLUSTER,
        target_node="mini",
        action="status",
        release_id="rel-v2",
        source_node="air",
        issued_at_ms=int(now.timestamp() * 1000),
        nonce="st-v2-0001",
    )
    st_resp = await client.post(
        f"http://127.0.0.1:{port}{DEPLOY_STATUS_PATH}",
        content=sign_deploy_action(st_req, KEYS["air"].sign, signer_kind="node", signer_node="air")
        .model_dump_json()
        .encode(),
    )
    assert st_resp.status_code == 200
    st_doc = _OBJ.validate_python(st_resp.json())
    assert st_doc["status"] == "active" and st_doc["ok"] is True

    await _exercise_decide(client, port, layout, st_req)


async def _exercise_decide(
    client: httpx.AsyncClient, port: int, layout: HostLayout, base: DeployActionRequest
) -> None:
    def signed(action: str, nonce: str) -> bytes:
        req = base.model_copy(update={"action": action, "nonce": nonce})
        return (
            sign_deploy_action(req, KEYS["air"].sign, signer_kind="node", signer_node="air")
            .model_dump_json()
            .encode()
        )

    # A decision signed for one route is refused on another.
    wrong = await client.post(
        f"http://127.0.0.1:{port}{DEPLOY_ACTIVATE_PATH}", content=signed("commit", "dc-v2-0001")
    )
    assert wrong.status_code == 400
    decided = await client.post(
        f"http://127.0.0.1:{port}{DEPLOY_DECIDE_PATH}", content=signed("commit", "dc-v2-0002")
    )
    assert decided.status_code == 200
    assert read_deploy_decision(layout, "rel-v2") == "commit"


async def test_deploy_activate_schedules_launchd_and_transient_updater_runs_end_to_end(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    port = unused_tcp_port_factory()
    launchctl_calls: list[list[str]] = []
    layout, _home, _key_file, agent_db, svc, _agents_dir = _setup_activate_fixture(
        tmp_path, now, launchctl_calls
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
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            await _wait_ready(client, port)
            await _exercise_activate_and_status(
                client, port, now, layout, agent_db, launchctl_calls
            )
    finally:
        server.close()
        await server.wait_closed()


def test_transient_updater_rolls_back_on_sha_mismatch_and_reaps_stale_plists(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    agents_dir = user_home / "Library" / "LaunchAgents"
    home.mkdir()
    agents_dir.mkdir(parents=True)
    cfg_path = home / "node.json"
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
        darwin=False,
    )
    mono = [0.0]
    calls: list[list[str]] = []

    def fake_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            return 0, "\tstate = running\n\tpid = 9999\n"
        if args[0] == "kill":
            return 1, ""
        if args[0] == "/usr/sbin/lsof":
            root = layout.current_link.resolve() / "ui" / "web"
            return (0, f"n{root}\n") if "-d" in args else (0, "n127.0.0.1:8290\n")
        return 0, ""

    res = run_transient_update(
        spec,
        clock=lambda: now,
        monotonic=lambda: mono[0],
        sleep=lambda secs: mono.__setitem__(0, mono[0] + secs),
        run_subprocess=fake_run,
        probe_health=lambda _url, _t: (True, _COMMIT_V1),
        probe_url=lambda _url, _t: True,
    )
    assert res.status == "rolled_back"
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-v1").resolve()
    assert not plist_path.exists()
    assert calls[-1] == ["launchctl", "bootout", f"gui/501/{spec.deploy_label}"]
    doc = _OBJ.validate_json((layout.deploy_runs_dir / "rel-v2.json").read_bytes())
    assert doc["status"] == "rolled_back"
    assert doc["ok"] is False
    assert doc["restarted_services"] == ["host", "web"]
    # Rollback restored the prior tree and restarted the same services.
    assert any("gui/501/io.meiva.web.mini" in c for c in calls)

    # Reap stale deploy plists, preserving an actively running scheduled updater
    stale = agents_dir / f"{deploy_plist_label('mini', 'rel-stale')}.plist"
    active = agents_dir / f"{deploy_plist_label('mini', 'rel-active')}.plist"
    _ = stale.write_bytes(b"<plist/>")
    _ = active.write_bytes(b"<plist/>")
    _ = (layout.deploy_runs_dir / "rel-active.json").write_text('{"status":"activating"}\n')
    _ = (layout.deploy_runs_dir / "rel-stale.json").write_text('{"status":"active"}\n')

    def reap_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        if args[:2] == ["launchctl", "print"] and "rel-active" in args[2]:
            return 0, "\tstate = running\n\tpid = 7777\n"
        return 0, "\tstate = not running\n"

    reaped = reap_stale_deploy_plists(
        host_home=home,
        user_home=user_home,
        node="mini",
        uid=501,
        run_subprocess=reap_run,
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
        config_path=host_home / "node.json",
        user_home=tmp_path,
        entry_script=host_home / "bin" / "node_entry.py",
        python_bin=toolchain_py,
        label=host_plist_label("main-mini"),
    )
    with pytest.raises(ValueError, match="legacy staging paths"):
        _ = render_host_plist(
            host_home=cutover_home,
            config_path=cutover_home / "node.json",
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
    launchctl_calls: list[list[str]] = []
    layout, _home, _key_file, _agent_db, svc, _agents_dir = _setup_activate_fixture(
        tmp_path, now, launchctl_calls
    )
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
                cluster=CLUSTER,
                target_node="mini",
                action="activate",
                release_id="rel-v2",
                source_node="air",
                issued_at_ms=int(now.timestamp() * 1000),
                nonce="act-toolchain-0001",
            )
            resp = await client.post(
                f"http://127.0.0.1:{port}{DEPLOY_ACTIVATE_PATH}",
                content=sign_deploy_action(
                    act_req, KEYS["air"].sign, signer_kind="node", signer_node="air"
                )
                .model_dump_json()
                .encode(),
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
