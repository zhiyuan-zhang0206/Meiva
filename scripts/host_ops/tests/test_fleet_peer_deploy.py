from __future__ import annotations

import asyncio
import io
import json
import tarfile
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread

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
from scripts.host_ops.host_deploy import (
    FleetConfig,
    FleetHostTarget,
    FleetRolloutResult,
    cli,
    deploy_fleet,
    load_fleet_config,
)
from scripts.host_ops.host_deploy.fleet import load_peer_controller
from services.agent_runner.host_deploy import (
    HostLayout,
    LocalDeployConfig,
    PeerControllerConfig,
    PeerDeployService,
    SubprocessRunner,
    atomic_symlink,
    build_deploy_route_table,
    load_activate_spec,
    run_transient_update,
)

_OBJ = TypeAdapter(dict[str, object])
_SHA_OLD = "1" * 40
_SHA_NEW = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


def _make_archive(sha: str, subpath: str | None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        if subpath == "ui/web":
            files = {
                "ui/web/package.json": b'{"name":"meiva-frontend"}\n',
                "ui/web/src/app/page.tsx": f"// {sha}\n".encode(),
            }
        else:
            files = {
                "services/agent_runner/agent_host/invocation/host_runtime/__init__.py": b"",
                "pyproject.toml": b"[project]\nname='meiva'\n",
            }
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_fleet_peer_transport_validation_and_dry_run(tmp_path: Path) -> None:
    cfg_path = tmp_path / "fleet.json"
    _ = cfg_path.write_text(
        json.dumps(
            {
                "controller_home": str(tmp_path / "ctrl"),
                "hosts": {
                    "mini": {
                        "ssh_target": "mini",
                        "peer_url": "http://127.0.0.1:18282",
                        "host_home": "/Users/mini/.meiva/host",
                        "python_bin": "/opt/homebrew/bin/python3.12",
                        "uv_bin": "/opt/homebrew/bin/uv",
                        "node_bin": "/opt/homebrew/bin/node",
                        "pnpm_bin": "/opt/homebrew/bin/pnpm",
                        "host_label": "io.meiva.host.mini",
                        "web_label": "io.meiva.web.mini",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_fleet_config(cfg_path)
    assert cfg.controller_home == str(tmp_path / "ctrl")
    assert cfg.hosts["mini"].peer_url == "http://127.0.0.1:18282"

    # --transport peer without controller fails closed
    no_ctrl = FleetConfig(hosts=dict(cfg.hosts))
    with pytest.raises(ValueError, match="without controller"):
        _ = deploy_fleet(
            no_ctrl,
            repo_path=tmp_path,
            transport="peer",
            runner=lambda _a, _s=None: (0, _SHA_NEW, ""),
        )

    # dry_run with controller shows peer transport
    ctrl = PeerControllerConfig(
        node="air",
        cluster=CLUSTER,
        host_home=tmp_path / "ctrl",
        sign=KEYS["air"].sign,
    )
    planned = deploy_fleet(
        no_ctrl,
        repo_path=tmp_path,
        dry_run=True,
        transport="auto",
        controller=ctrl,
        runner=lambda _a, _s=None: (0, _SHA_NEW, ""),
    )
    assert planned.ok is True
    assert planned.hosts[0].backend is not None
    assert "via peer (http://127.0.0.1:18282)" in planned.hosts[0].backend.message


def _seed_peer_cluster_homes(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path, Path]:
    ctrl_home = tmp_path / "ctrl-home"
    mini_home = tmp_path / "mini-home"
    mini_user_home = tmp_path / "mini-user"
    mini_agents_dir = mini_user_home / "Library" / "LaunchAgents"
    ctrl_home.mkdir()
    mini_home.mkdir()
    mini_agents_dir.mkdir(parents=True)

    ctrl_key = ctrl_home / "node-key.hex"
    _ = ctrl_key.write_text(KEYS["air"].private_bytes_raw().hex())
    ctrl_key.chmod(0o600)
    mini_key = mini_home / "node-key.hex"
    _ = mini_key.write_text(KEYS["mini"].private_bytes_raw().hex())
    mini_key.chmod(0o600)
    _ = (mini_home / "node.json").write_text('{"node":"mini"}', encoding="utf-8")

    mini_layout = HostLayout(mini_home)
    prev_dir = mini_layout.releases_dir / "rel-prev"
    (prev_dir / "source").mkdir(parents=True)
    atomic_symlink(mini_layout.current_link, prev_dir)
    return ctrl_home, mini_home, mini_user_home, mini_agents_dir, ctrl_key, mini_key


def _make_fleet_runner_hooks(mini_layout: HostLayout, now: datetime) -> SubprocessRunner:
    def fake_stage_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        if args[0] == "/opt/homebrew/bin/uv":
            src_dir = Path(args[2])
            assert cwd == src_dir
            py = src_dir / ".venv" / "bin" / "python"
            py.parent.mkdir(parents=True, exist_ok=True)
            _ = py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            py.chmod(0o755)
        elif args[0] == "/opt/homebrew/bin/pnpm":
            web_dir = Path(args[2])
            assert cwd == web_dir
            if "build" in args:
                (web_dir / ".next").mkdir(parents=True, exist_ok=True)
                _ = (web_dir / ".next" / "BUILD_ID").write_text("web-123\n", encoding="utf-8")
                next_bin = web_dir / "node_modules" / "next" / "dist" / "bin" / "next"
                next_bin.parent.mkdir(parents=True, exist_ok=True)
                _ = next_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        return 0, ""

    def fake_bootstrap_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        _ = cwd
        if args[:2] == ["launchctl", "bootstrap"]:
            spec_path = mini_layout.deploy_runs_dir / f"rel-{_SHA_NEW[:10]}.spec.json"
            spec = load_activate_spec(spec_path)
            mono = [0.0]

            def updater_launchctl(
                u_args: Sequence[str],
                _u_env: dict[str, str] | None,
                *,
                cwd: Path | None = None,
            ) -> tuple[int, str]:
                _ = cwd
                if u_args[:2] == ["launchctl", "print"]:
                    return 0, "\tstate = not running\n"
                return 0, ""

            def updater_sleep(s: float) -> None:
                mono[0] += s

            def updater_probe_health(_u: str, _t: float) -> tuple[bool, str | None]:
                return True, _SHA_NEW

            def updater_probe_url(_u: str, _t: float) -> bool:
                return True

            Thread(
                target=run_transient_update,
                args=(spec,),
                kwargs={
                    "clock": lambda: now,
                    "monotonic": lambda: mono[0],
                    "sleep": updater_sleep,
                    "run_subprocess": updater_launchctl,
                    "probe_health": updater_probe_health,
                    "probe_url": updater_probe_url,
                    "spec_path": spec_path,
                },
                daemon=True,
            ).start()
        return 0, ""

    def dispatch(
        args: Sequence[str], env: dict[str, str] | None = None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        if args[0] == "launchctl":
            return fake_bootstrap_run(args, env, cwd=cwd)
        return fake_stage_run(args, env, cwd=cwd)

    return dispatch


async def _wait_ports_ready(ports: Sequence[int]) -> None:
    async with httpx.AsyncClient(timeout=2.0, trust_env=False) as probe:
        for port in ports:
            for _ in range(100):
                with suppress(httpx.RequestError):
                    if (await probe.get(f"http://127.0.0.1:{port}/healthz")).status_code == 200:
                        break
                await asyncio.sleep(0.02)


async def _start_deploy_daemon(port: int, svc: PeerDeployService) -> asyncio.Server:
    table = build_deploy_route_table(svc)
    return await start_daemon_http(
        host="127.0.0.1",
        port=port,
        health_response=lambda: (200, b'{"ok":true}'),
        extra_routes={("POST", p): h for p, h, _ in table},
        body_limits={("POST", p): lim for p, _, lim in table},
    )


def _assert_timings_reached_controller(res: FleetRolloutResult, ctrl_home: Path) -> None:
    assert res.hosts[0].backend is not None and res.hosts[0].backend.status == "active"
    assert res.hosts[0].web is not None and res.hosts[0].web.status == "active"
    host_stage_names = {str(s["name"]) for s in res.hosts[0].stages}
    # Controller leg, target prepare leg and target activate leg all reach the controller.
    assert {
        "prepare",
        "bundle_upload",
        "activate_trigger",
        "status_poll",
        "total_host",
        "bundle_fetch",
        "uv_sync",
        "pnpm_build",
        "backup",
        "web_activate",
    } <= host_stage_names
    assert {"git_sha_s", "archive_stage_s", "backend_bytes", "web_bytes"} <= set(
        res.controller_timings
    )
    assert res.controller_timings["backend_bytes"] > 0
    record = ctrl_home / "state" / "deploy-runs" / f"rel-{_SHA_NEW[:10]}.controller.json"
    assert record.is_file()


def test_fleet_peer_end_to_end_controller_and_target(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    import threading

    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    ctrl_port = unused_tcp_port_factory()
    mini_port = unused_tcp_port_factory()
    trust = verify_document(
        signed_membership(
            nodes=(
                NodeKey("air", public_key(KEYS["air"])),
                NodeKey("mini", public_key(KEYS["mini"])),
            )
        )
    )
    ctrl_home, mini_home, mini_user_home, mini_agents_dir, _ctrl_key, _mini_key = (
        _seed_peer_cluster_homes(tmp_path)
    )
    mini_layout = HostLayout(mini_home)
    runner_hook = _make_fleet_runner_hooks(mini_layout, now)

    nonce_counter = [0]

    def next_nonce() -> str:
        nonce_counter[0] += 1
        return f"nonce-{nonce_counter[0]:08d}"

    stop_holder: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
    async_ready = threading.Event()

    async def run_servers() -> None:
        stop = asyncio.Event()
        stop_holder.append((asyncio.get_running_loop(), stop))
        ctrl_svc = PeerDeployService(
            host_home=ctrl_home,
            config_path=ctrl_home / "node.json",
            user_home=tmp_path,
            local_node="air",
            port=18281,
            uid=501,
            darwin=False,
            deploy_config=None,
            read_trust=lambda: trust,
            clock=lambda: now,
            mint_nonce=next_nonce,
        )
        mini_deploy_cfg = LocalDeployConfig(
            python_bin=Path("/opt/homebrew/bin/python3.12"),
            uv_bin=Path("/opt/homebrew/bin/uv"),
            node_bin=Path("/opt/homebrew/bin/node"),
            pnpm_bin=Path("/opt/homebrew/bin/pnpm"),
            host_label="io.meiva.host.mini",
            web_label="io.meiva.web.mini",
            controller_nodes=("air",),
        )
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as mini_client:
            mini_svc = PeerDeployService(
                host_home=mini_home,
                config_path=mini_home / "node.json",
                user_home=mini_user_home,
                local_node="mini",
                port=18281,
                uid=501,
                darwin=False,
                deploy_config=mini_deploy_cfg,
                read_trust=lambda: trust,
                clock=lambda: now,
                mint_nonce=next_nonce,
                endpoints={"air": httpx.URL(f"http://127.0.0.1:{ctrl_port}")},
                http_client=mini_client,
                sign=KEYS["mini"].sign,
                run_subprocess=runner_hook,
                launch_agents_dir=mini_agents_dir,
            )
            ctrl_srv = await _start_deploy_daemon(ctrl_port, ctrl_svc)
            mini_srv = await _start_deploy_daemon(mini_port, mini_svc)
            try:
                await _wait_ports_ready((ctrl_port, mini_port))
                async_ready.set()
                _ = await stop.wait()
            finally:
                ctrl_srv.close()
                mini_srv.close()
                await ctrl_srv.wait_closed()
                await mini_srv.wait_closed()

    srv = Thread(target=lambda: asyncio.run(run_servers()), daemon=True)
    srv.start()
    assert async_ready.wait(timeout=10.0)

    try:
        ctrl = PeerControllerConfig(
            node="air",
            cluster=CLUSTER,
            host_home=ctrl_home,
            sign=KEYS["air"].sign,
            endpoints={"mini": f"http://127.0.0.1:{mini_port}"},
        )
        fleet_cfg = FleetConfig(
            hosts={
                "mini": FleetHostTarget(
                    name="mini",
                    ssh_target=None,
                    peer_url=f"http://127.0.0.1:{mini_port}",
                    host_home=str(mini_home),
                    python_bin="/opt/homebrew/bin/python3.12",
                    uv_bin="/opt/homebrew/bin/uv",
                    node_bin="/opt/homebrew/bin/node",
                    pnpm_bin="/opt/homebrew/bin/pnpm",
                    host_label="io.meiva.host.mini",
                    web_label="io.meiva.web.mini",
                )
            }
        )
        res = deploy_fleet(
            fleet_cfg,
            repo_path=tmp_path,
            transport="peer",
            controller=ctrl,
            runner=lambda _a, _s=None: (0, _SHA_NEW, ""),
            clock=lambda: now,
            mint_nonce=next_nonce,
            archive_builder=lambda _r, sha, sub=None: _make_archive(sha, sub),
        )
        assert res.ok is True
        _assert_timings_reached_controller(res, ctrl_home)
        assert (
            mini_layout.current_link.resolve()
            == (mini_layout.releases_dir / f"rel-{_SHA_NEW[:10]}").resolve()
        )
        assert (
            mini_layout.web_current_link.resolve()
            == (mini_layout.web_releases_dir / f"rel-{_SHA_NEW[:10]}").resolve()
        )
    finally:
        if stop_holder:
            loop, stop_ev = stop_holder[0]
            _ = loop.call_soon_threadsafe(stop_ev.set)
        srv.join(timeout=5.0)


def test_load_peer_controller_and_cli_transport_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ctrl_home = tmp_path / "ctrl"
    ctrl_home.mkdir()
    key_file = ctrl_home / "node-key.hex"
    _ = key_file.write_text(KEYS["air"].private_bytes_raw().hex())
    key_file.chmod(0o600)
    token_file = ctrl_home / "cluster-token"
    _ = token_file.write_text("controller-cluster-bearer-token-0123456789")
    token_file.chmod(0o600)

    membership = signed_membership(nodes=(NodeKey("air", public_key(KEYS["air"])),))
    node_cfg = {
        "node": "air",
        "cluster": CLUSTER,
        "operator_key": public_key(KEYS["operator"]).hex(),
        "genesis_digest": verify_document(membership).revision.digest,
        "membership": [
            {
                "payload": membership.signing_bytes().decode(),
                "signature": membership.signature.hex(),
            }
        ],
        "agents": [],
        "port": 18281,
        "local_token_file": str(token_file),
        "peer": {
            "port": 18282,
            "node_key_file": str(key_file),
            "cluster_token_file": str(token_file),
            "endpoints": {"mini": "http://127.0.0.1:18282"},
        },
    }
    _ = (ctrl_home / "node.json").write_text(json.dumps(node_cfg), encoding="utf-8")

    import os

    loaded = load_peer_controller(ctrl_home, owner_uid=os.geteuid())
    assert loaded.node == "air"
    assert loaded.endpoints == {"mini": "http://127.0.0.1:18282"}

    # Verify CLI --transport ssh --dry-run works
    fleet_cfg_path = tmp_path / "fleet.json"
    _ = fleet_cfg_path.write_text(
        json.dumps(
            {
                "hosts": {
                    "mini": {
                        "ssh_target": None,
                        "host_home": str(tmp_path / "host"),
                        "python_bin": "/opt/homebrew/bin/python3.12",
                        "uv_bin": "/opt/homebrew/bin/uv",
                        "node_bin": "/opt/homebrew/bin/node",
                        "pnpm_bin": "/opt/homebrew/bin/pnpm",
                        "host_label": "io.meiva.host.mini",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    repo = Path(__file__).resolve().parents[3]
    rc = cli.main(
        [
            "fleet",
            "--config",
            str(fleet_cfg_path),
            "--repo",
            str(repo),
            "--ref",
            "HEAD",
            "--transport",
            "ssh",
            "--dry-run",
        ]
    )
    assert rc == 0
    out = _OBJ.validate_python(json.loads(capsys.readouterr().out))
    assert out["ok"] is True
