from __future__ import annotations

import asyncio
import io
import os
import plistlib
import tarfile
import threading
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.host.health import (
    BesideCoreHealth,
    HostHealth,
    SideServiceHealth,
    UnstartedAgent,
)
from base.api_contracts.host.root import (
    ROOT_ACTIVATE_PATH,
    ROOT_RELEASE_ID_HEADER,
    ROOT_RELEASE_SHA_HEADER,
    ROOT_STAGE_PATH,
    ROOT_START_PATH,
    ROOT_STATUS_PATH,
    ROOT_STOP_PATH,
    RootActivateReply,
    RootActivateRequest,
    RootLifecycleReply,
    RootLifecycleRequest,
    RootStageReply,
    RootStatusReply,
)
from base.host.boundary.untyped import object_of
from base.host.system.launchd import render_unit_plist
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from base.paths import harness_root
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
)
from meiva_meta_harness.host_deploy import (
    ActivateSpec,
    DeployResult,
    HostLayout,
    HostUnitConfig,
    HostUnits,
    LocalDeployConfig,
    RenderedUnit,
    atomic_symlink,
    sidecar_plist_label,
)
from meiva_meta_harness.host_deploy.tests.service_fixture import (
    RunningServices,
    install_and_run,
    write_host_json,
)
from meiva_meta_harness.host_root.app import build_app, build_server
from meiva_meta_harness.host_root.bridges import (
    bridge_release_python,
    bridge_releases_dir,
    discover_bridges,
    prune_bridge_releases,
    retarget_bridge_plist,
)
from meiva_meta_harness.host_root.config import RootConfig, RootHost
from meiva_meta_harness.host_root.lifecycle import (
    RootEffects,
    activate_release,
    get_root_status,
    start_services,
    stop_services,
)
from meiva_meta_harness.host_root.staging import StageSteps, stage_release

_NOW = datetime(2026, 12, 21, 9, 0, 0, tzinfo=UTC)
_OLD_SHA = "1" * 40
_NEW_SHA = "2" * 40
_TOKEN = "root-test-bearer-token-0123456789"  # noqa: S105
_HOST_LABEL = "meiva.host.mini"
_WEB_LABEL = "meiva.web.mini"
_SIDE_LABEL = sidecar_plist_label("mini", "pty-sessions")
_BRIDGE_LABEL = "meiva.bridge.antigravity.18"
_UID = 501


def _write_token(host_home: Path, token: str = _TOKEN, mode: int = 0o600) -> Path:
    path = host_home / "meiva.token"
    _ = path.write_text(token + "\n", encoding="utf-8")
    path.chmod(mode)
    return path


def _write_dummy_plist(agents_dir: Path, label: str, program_args: list[str]) -> Path:
    path = agents_dir / f"{label}.plist"
    raw = render_unit_plist(
        label=label,
        program_arguments=program_args,
        working_directory=agents_dir,
        stdout_path=agents_dir / f"{label}.out.log",
        stderr_path=agents_dir / f"{label}.err.log",
        environment={"HOME": str(agents_dir.parent)},
        lifecycle={"KeepAlive": True, "RunAtLoad": True},
    )
    _ = path.write_bytes(raw)
    return path


def _make_release_archive(
    sha: str, *, wrapper: str | None = None, traversal: bool = False
) -> bytes:
    buf = io.BytesIO()
    prefix = f"{wrapper}/" if wrapper else ""
    record = (
        ReleaseRecord(commit=sha, code_version=1, committed_at="2026-12-21T09:00:00+00:00")
        .to_json()
        .encode("utf-8")
    )
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        if traversal:
            data = b"boom"
            info = tarfile.TarInfo("../escape.txt")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        else:
            for name, content in (
                (f"{prefix}{RELEASE_RECORD}", record),
                (f"{prefix}pyproject.toml", b"[project]\nname='meiva'\n"),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _make_symlink_escape_archive() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("evil-link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    return buf.getvalue()


class _Harness:
    def __init__(self, tmp_path: Path, *, with_bridge: bool = True) -> None:
        self.host_home = tmp_path / "host"
        self.user_home = tmp_path / "user"
        self.meiva_home = self.user_home / ".meiva"
        self.agents_dir = self.user_home / "Library" / "LaunchAgents"
        self.agents_dir.mkdir(parents=True)
        self.host_home.mkdir(parents=True)
        self.meiva_home.mkdir(parents=True)
        _ = _write_token(self.host_home)
        self.layout = HostLayout(self.host_home)
        old_rel = self.layout.releases_dir / "rel-old"
        old_rel.mkdir(parents=True)
        _ = (old_rel / RELEASE_RECORD).write_text(
            ReleaseRecord(
                commit=_OLD_SHA, code_version=1, committed_at="2026-12-20T00:00:00+00:00"
            ).to_json(),
            encoding="utf-8",
        )
        atomic_symlink(self.layout.current_link, old_rel)

        old_harness = harness_root(self.meiva_home) / "releases" / _OLD_SHA
        old_harness.mkdir(parents=True)
        atomic_symlink(harness_root(self.meiva_home) / "current", old_harness)

        _ = write_host_json(self.host_home)
        self.supervisor = RunningServices(self.host_home)
        _ = install_and_run(self.supervisor, self.agents_dir, _HOST_LABEL)
        _ = install_and_run(self.supervisor, self.agents_dir, _WEB_LABEL, web_port=8290)
        _ = install_and_run(self.supervisor, self.agents_dir, _SIDE_LABEL)
        self.bridge_plist = (
            _write_dummy_plist(
                self.agents_dir,
                _BRIDGE_LABEL,
                ["/old/bridge/bin/interpreter", "--unit-arg", "18"],
            )
            if with_bridge
            else None
        )

        deploy = LocalDeployConfig(
            python_bin=Path("/opt/toolchain/bin/python3.12"),
            uv_bin=Path("/opt/toolchain/bin/uv"),
            node_bin=Path("/opt/toolchain/bin/node"),
            pnpm_bin=Path("/opt/toolchain/bin/pnpm"),
            host_label=_HOST_LABEL,
            web_label=_WEB_LABEL,
            host=HostUnitConfig(browser_session_db=self.host_home / "state" / "sessions.sqlite3"),
        )
        self.config = RootConfig(
            node="mini",
            host_home=self.host_home,
            user_home=self.user_home,
            meiva_home=self.meiva_home,
            config_path=self.host_home / "host.json",
            agents_dir=self.agents_dir,
            local_port=18281,
            bind_host="127.0.0.1",
            root_port=18283,
            deploy=deploy,
            credentials_file=None,
            memory_search_uri=None,
            meiva_harness_executable=harness_root(self.meiva_home)
            / "current"
            / "bin"
            / "meiva-harness",
        )
        self.root = RootHost.of(self.config, lambda: self.config)
        self.units = HostUnits(
            units=tuple(
                RenderedUnit(
                    kind=kind,
                    label=label,
                    plist=(self.agents_dir / f"{label}.plist").read_text(encoding="utf-8"),
                )
                for kind, label in (
                    ("host", _HOST_LABEL),
                    ("web", _WEB_LABEL),
                    ("pty-sessions", _SIDE_LABEL),
                )
            ),
            launchers={"node_entry.py": "# launcher\n"},
            problems={},
        )
        if with_bridge:
            self.supervisor.set_running(ServiceRef(_BRIDGE_LABEL, _UID), 103)
        self.supervisor.calls.clear()
        self.quiesce_calls = self.supervisor.quiesced
        self.events: list[str] = []
        self.activate_specs: list[ActivateSpec] = []
        self.activate_ok = True
        self.stage_block: threading.Event | None = None
        self.stage_entered: threading.Event | None = None
        self.mono = [0.0]

        steps = StageSteps(
            stage_harness=self._stage_harness,
            stage_web_pools=self._stage_web_pools,
            stage_host=self._stage_host,
            stage_bridges=self._stage_bridges,
            stage_rust_pools=lambda _s, _c, _r: False,
        )
        self.effects = RootEffects(
            supervisor=self.supervisor,
            uid=_UID,
            run_subprocess=self.supervisor.run,
            probe_health=self.supervisor.health,
            probe_url=self.supervisor.page,
            http_post=self._http_post,
            clock=lambda: _NOW,
            monotonic=lambda: self.mono[0],
            sleep=lambda s: self.mono.__setitem__(0, self.mono[0] + s),
            activate_host=self._activate_host,
            stage_steps=steps,
            render_units=lambda _config, _release, _run: self.units,
        )

    def _http_post(
        self,
        url: str,
        body: Mapping[str, object],
        token: str | None,
        timeout: float,
    ) -> tuple[int, dict[str, object]]:
        assert token == _TOKEN
        return self.supervisor.post(url, body, token, timeout)

    def _stage_harness(
        self,
        _source: Path,
        sha: str,
        config: RootConfig,
        _run: object,
    ) -> Path | None:
        self.events.append(f"stage:harness:{sha}")
        if self.stage_entered is not None:
            self.stage_entered.set()
        if self.stage_block is not None:
            _ = self.stage_block.wait(timeout=5.0)
        rel = harness_root(config.meiva_home) / "releases" / sha
        rel.mkdir(parents=True, exist_ok=True)
        return rel

    def _stage_web_pools(self, _source: Path, _config: RootConfig, _run: object) -> None:
        self.events.append("stage:web_pools")

    def _stage_host(
        self,
        _source: Path,
        release_id: str,
        sha: str,
        config: RootConfig,
        _run: object,
    ) -> Path:
        self.events.append(f"stage:host:{release_id}")
        rel = HostLayout(config.host_home).releases_dir / release_id
        rel.mkdir(parents=True, exist_ok=True)
        _ = (rel / RELEASE_RECORD).write_text(
            ReleaseRecord(
                commit=sha, code_version=1, committed_at="2026-12-21T09:00:00+00:00"
            ).to_json(),
            encoding="utf-8",
        )
        return rel

    def _stage_bridges(
        self,
        _source: Path,
        release_id: str,
        _sha: str,
        config: RootConfig,
        _run: object,
    ) -> tuple[str, ...]:
        bridges = discover_bridges(config.agents_dir).units
        if not bridges:
            return ()
        self.events.append(f"stage:bridges:{release_id}")
        py = bridge_release_python(config.meiva_home, release_id)
        py.parent.mkdir(parents=True, exist_ok=True)
        _ = py.write_text("#!/bin/sh\n", encoding="utf-8")
        return tuple(unit.label for unit in bridges)

    def _activate_host(
        self, spec: ActivateSpec, effects: RootEffects
    ) -> tuple[DeployResult, tuple[str, ...]]:
        self.activate_specs.append(spec)
        if not self.activate_ok:
            return (
                DeployResult(
                    release_id=spec.release_id,
                    status="failed",
                    current_target=None,
                    previous_target=None,
                    message="host failed healthz",
                ),
                ("host",),
            )
        prior = self.layout.current_link.resolve()
        for one in (*spec.installed.hosts(), *spec.installed.services):
            effects.supervisor.stop(one.service)
        if spec.harness_release is not None:
            atomic_symlink(harness_root(self.meiva_home) / "current", spec.harness_release)
        atomic_symlink(self.layout.previous_link, prior)
        atomic_symlink(self.layout.current_link, self.layout.releases_dir / spec.release_id)
        for label in (_HOST_LABEL, _WEB_LABEL, _SIDE_LABEL):
            effects.supervisor.start(
                ServiceRef(label, _UID), unit_path=self.agents_dir / f"{label}.plist"
            )
        return (
            DeployResult(
                release_id=spec.release_id,
                status="active",
                current_target=str(self.layout.releases_dir / spec.release_id),
                previous_target=str(prior),
                message="activated",
            ),
            ("host", "web", "pty-sessions"),
        )


def _no_exit() -> None:
    pass


def _auth_headers(token: str = _TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_auth_fails_closed_and_tracks_token_rotation(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    app = build_app(
        harness.root,
        effects=harness.effects,
        root_pid=777,
        root_sha=_OLD_SHA,
        request_exit=_no_exit,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for method, path in (
            ("GET", ROOT_STATUS_PATH),
            ("POST", ROOT_STOP_PATH),
            ("POST", ROOT_START_PATH),
            ("POST", ROOT_STAGE_PATH),
            ("POST", ROOT_ACTIVATE_PATH),
        ):
            res = await client.request(method, path)
            assert res.status_code == 401
            bad = await client.request(method, path, headers=_auth_headers("wrong-token"))
            assert bad.status_code == 401

        ok = await client.get(ROOT_STATUS_PATH, headers=_auth_headers())
        assert ok.status_code == 200

        # World-readable token fails closed with 503.
        (harness.host_home / "meiva.token").chmod(0o644)
        assert (await client.get(ROOT_STATUS_PATH, headers=_auth_headers())).status_code == 503

        # Missing token fails closed with 503.
        (harness.host_home / "meiva.token").unlink()
        assert (await client.get(ROOT_STATUS_PATH, headers=_auth_headers())).status_code == 503

        # Rotation takes effect immediately without rebuilding the app.
        rotated = "rotated-token-0123456789"
        _ = _write_token(harness.host_home, token=rotated)
        assert (await client.get(ROOT_STATUS_PATH, headers=_auth_headers())).status_code == 401
        assert (await client.get(ROOT_STATUS_PATH, headers=_auth_headers(rotated))).status_code == (
            200
        )


async def _assert_initial_running_status(client: httpx.AsyncClient) -> None:
    st = RootStatusReply.model_validate_json(
        (await client.get(ROOT_STATUS_PATH, headers=_auth_headers())).content
    )
    assert st.root_pid == 777
    assert st.root_sha == _OLD_SHA
    assert st.current_release == "rel-old"
    assert st.host_healthy is True
    assert st.web_healthy is True
    assert len(st.services) == 3
    assert len(st.bridges) == 1


async def _assert_stop_phase(client: httpx.AsyncClient, harness: _Harness) -> None:
    stop_res = await client.post(ROOT_STOP_PATH, headers=_auth_headers(), content=b"{}")
    assert stop_res.status_code == 200
    stop_reply = RootLifecycleReply.model_validate_json(stop_res.content)
    assert stop_reply.ok is True
    assert stop_reply.action == "stop"
    assert stop_reply.stopped_or_started == (_BRIDGE_LABEL, _WEB_LABEL, _SIDE_LABEL, _HOST_LABEL)
    assert len(harness.quiesce_calls) == 1
    st_stopped = RootStatusReply.model_validate_json(
        (await client.get(ROOT_STATUS_PATH, headers=_auth_headers())).content
    )
    assert st_stopped.host_healthy is False
    assert st_stopped.web_healthy is False
    assert all(not svc.running for svc in (*st_stopped.services, *st_stopped.bridges))


async def _assert_stage_while_stopped(client: httpx.AsyncClient, harness: _Harness) -> None:
    archive = _make_release_archive(_NEW_SHA, wrapper="meiva-release")
    stage_res = await client.post(
        ROOT_STAGE_PATH,
        headers={
            **_auth_headers(),
            ROOT_RELEASE_ID_HEADER: "rel-new",
            ROOT_RELEASE_SHA_HEADER: _NEW_SHA,
        },
        content=archive,
    )
    assert stage_res.status_code == 200
    stage_reply = RootStageReply.model_validate_json(stage_res.content)
    assert stage_reply.ok is True
    assert stage_reply.staged_bridges == (_BRIDGE_LABEL,)
    assert harness.events == [
        f"stage:harness:{_NEW_SHA}",
        "stage:web_pools",
        "stage:host:rel-new",
        "stage:bridges:rel-new",
    ]
    assert not (harness.layout.deploy_staging_dir / "root-stage-rel-new").exists()


async def _assert_activate_while_stopped(client: httpx.AsyncClient, harness: _Harness) -> None:
    act_res = await client.post(
        ROOT_ACTIVATE_PATH,
        headers=_auth_headers(),
        content='{"release_id":"rel-new","include_bridges":true,"force":false}',
    )
    assert act_res.status_code == 200
    act_reply = RootActivateReply.model_validate_json(act_res.content)
    assert act_reply.ok is True
    assert act_reply.current_release == "rel-new"
    assert act_reply.previous_release == "rel-old"
    assert act_reply.restarted_services == ("host", "web", "pty-sessions")
    assert act_reply.restarted_bridges == (_BRIDGE_LABEL,)
    assert (harness_root(harness.meiva_home) / "current").resolve().name == _NEW_SHA
    assert harness.bridge_plist is not None
    assert plistlib.loads(harness.bridge_plist.read_bytes())["ProgramArguments"][0] == str(
        bridge_release_python(harness.meiva_home, "rel-new")
    )


async def _assert_stop_without_bridges_and_start(
    client: httpx.AsyncClient, harness: _Harness
) -> None:
    stop_no_bridge = RootLifecycleReply.model_validate_json(
        (
            await client.post(
                ROOT_STOP_PATH,
                headers=_auth_headers(),
                content='{"include_bridges":false,"drain_timeout_s":0}',
            )
        ).content
    )
    assert stop_no_bridge.ok is True
    assert _BRIDGE_LABEL not in stop_no_bridge.stopped_or_started
    assert harness.supervisor.current(ServiceRef(_BRIDGE_LABEL, _UID)).state is ServiceState.RUNNING
    start_reply = RootLifecycleReply.model_validate_json(
        (await client.post(ROOT_START_PATH, headers=_auth_headers(), content=b"{}")).content
    )
    assert start_reply.ok is True
    assert start_reply.stopped_or_started == (_HOST_LABEL, _SIDE_LABEL, _WEB_LABEL, _BRIDGE_LABEL)


@pytest.mark.asyncio
async def test_full_maintenance_lifecycle_stop_stage_activate_start(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    app = build_app(
        harness.root,
        effects=harness.effects,
        root_pid=777,
        root_sha=_OLD_SHA,
        request_exit=_no_exit,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await _assert_initial_running_status(client)
        await _assert_stop_phase(client, harness)
        await _assert_stage_while_stopped(client, harness)
        await _assert_activate_while_stopped(client, harness)
        await _assert_stop_without_bridges_and_start(client, harness)


def _degrade(harness: _Harness) -> tuple[str, ...]:
    """Break the web and one side service of the Host; what a check then has to list."""
    harness.supervisor.web_fails = True
    browser = SideServiceHealth(name="browser", state="degraded", reason="port in use")
    harness.supervisor.beside = BesideCoreHealth(side_services=(browser,))
    return ("browser: port in use",)


def test_a_start_lists_what_is_down_beside_the_host_and_goes_on(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    _ = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    browser = _degrade(harness)
    reply = start_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    assert reply.ok is True
    assert reply.stopped_or_started == (_HOST_LABEL, _SIDE_LABEL, _WEB_LABEL, _BRIDGE_LABEL)
    port = harness.config.deploy.web_port
    assert reply.degraded == (
        *browser,
        f"web: it does not serve /login from rel-old on port {port}",
    )


def test_a_start_fails_when_the_host_itself_does_not_serve(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    _ = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)

    def silent(_url: str, _timeout: float) -> HostHealth | None:
        return None

    effects = replace(harness.effects, probe_health=silent)
    reply = start_services(harness.root, RootLifecycleRequest(), effects=effects)
    assert reply.ok is False and reply.error == "host health probe failed after start"
    assert reply.stopped_or_started == ()


def test_a_start_fails_when_the_host_ends_after_its_first_answer(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    _ = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    answers = iter([True, True])

    def once(url: str, timeout: float) -> HostHealth | None:
        # The first port asked is not the Host's; a start asks the Host twice.
        health = harness.supervisor.health(url, timeout)
        return health if health is None or next(answers, False) else None

    reply = start_services(
        harness.root,
        RootLifecycleRequest(web_health_timeout_s=0.25),
        effects=replace(harness.effects, probe_health=once),
    )
    assert reply.ok is False and reply.error == "the Host stopped serving after it had started"


def test_a_start_fails_when_no_release_is_active(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    _ = stop_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    harness.layout.current_link.unlink()
    reply = start_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    assert reply.ok is False and reply.stopped_or_started == ()
    assert reply.error is not None and "no release is active" in reply.error


def test_status_lists_the_hosts_own_reports_and_units_that_are_down(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    browser = _degrade(harness)
    harness.supervisor.set_status(
        ServiceRef(_SIDE_LABEL, _UID), ProcessStatus(ServiceState.STOPPED)
    )
    status = get_root_status(harness.root, effects=harness.effects, root_pid=777, root_sha=_OLD_SHA)
    assert status.host_healthy is True and status.web_healthy is False
    assert status.degraded == ("pty-sessions: it is not running", *browser)


def _stage_release(harness: _Harness) -> None:
    release = harness.layout.releases_dir / "rel-new"
    release.mkdir(parents=True)
    _ = (release / RELEASE_RECORD).write_text(
        ReleaseRecord(
            commit=_NEW_SHA, code_version=1, committed_at="2026-12-21T09:00:00+00:00"
        ).to_json(),
        encoding="utf-8",
    )


def _stage_bridge_python(harness: _Harness) -> None:
    python = bridge_release_python(harness.meiva_home, "rel-new")
    python.parent.mkdir(parents=True)
    _ = python.write_text("#!/bin/sh\n", encoding="utf-8")


def test_a_release_is_active_without_the_bridges_it_cannot_move(tmp_path: Path) -> None:
    """One has no interpreter in this release, the other's plist is damaged."""
    harness = _Harness(tmp_path)
    _stage_release(harness)
    broken = _write_dummy_plist(harness.agents_dir, "meiva.bridge.codex.19", ["/py"])
    _ = broken.write_text("<plist>", encoding="utf-8")
    assert harness.bridge_plist is not None
    before = harness.bridge_plist.read_bytes()

    reply = activate_release(
        harness.root, RootActivateRequest(release_id="rel-new"), effects=harness.effects
    )

    assert reply.ok is True and reply.restarted_bridges == ()
    assert len(harness.activate_specs) == 1
    (damaged, missing) = reply.degraded
    assert damaged.startswith("meiva.bridge.codex.19: ")
    assert missing.startswith(f"{_BRIDGE_LABEL}: Staged bridge venv not found")
    assert harness.bridge_plist.read_bytes() == before


def test_an_activation_fails_closed_when_release_is_not_staged(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    reply = activate_release(
        harness.root, RootActivateRequest(release_id="rel-missing"), effects=harness.effects
    )
    assert reply.ok is False
    assert reply.error is not None
    assert "Staged release not found" in reply.error
    assert harness.activate_specs == []

    incomplete = harness.host_home / "releases" / "rel-norecord"
    incomplete.mkdir(parents=True)
    reply_incomplete = activate_release(
        harness.root, RootActivateRequest(release_id="rel-norecord"), effects=harness.effects
    )
    assert reply_incomplete.ok is False
    assert reply_incomplete.error is not None
    assert "Staged release not found" in reply_incomplete.error
    assert harness.activate_specs == []


def test_an_activation_fails_when_another_release_serves_after_its_bridges(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    _stage_release(harness)
    _stage_bridge_python(harness)
    spoken = harness.supervisor.health

    def old(url: str, timeout: float) -> HostHealth | None:
        health = spoken(url, timeout)
        return None if health is None else health.model_copy(update={"sha": _OLD_SHA})

    harness.effects = replace(harness.effects, probe_health=old)
    reply = activate_release(
        harness.root, RootActivateRequest(release_id="rel-new"), effects=harness.effects
    )
    assert reply.ok is False
    assert reply.error == f"the Host serves commit {_OLD_SHA}, not {_NEW_SHA}"


def test_an_activation_fails_when_no_agents_database_opens_after_its_bridges(
    tmp_path: Path,
) -> None:
    """The Host restarted while the Bridges moved, and then opened no database."""
    harness = _Harness(tmp_path)
    _stage_release(harness)
    _stage_bridge_python(harness)
    left_out = UnstartedAgent(agent=UUID(int=7), reason="its database did not open")
    harness.supervisor.beside = BesideCoreHealth(
        unstarted_agents=(left_out,), no_agent_database_opens=True
    )
    reply = activate_release(
        harness.root, RootActivateRequest(release_id="rel-new"), effects=harness.effects
    )
    assert reply.ok is False and reply.error is not None
    assert "opens the database of no Agent here" in reply.error
    assert f"agent {left_out.agent}: its database did not open" in reply.error

    # A start asks only for the core.
    started = start_services(harness.root, RootLifecycleRequest(), effects=harness.effects)
    assert started.ok is True
    assert f"agent {left_out.agent}: its database did not open" in started.degraded


def test_a_bridge_that_cannot_be_moved_leaves_the_activation_active(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    _stage_release(harness)
    _stage_bridge_python(harness)

    harness.supervisor.unwritable = {_BRIDGE_LABEL}
    reply = activate_release(
        harness.root,
        RootActivateRequest(release_id="rel-new"),
        effects=harness.effects,
    )
    assert reply.ok is True and reply.restarted_bridges == ()
    assert reply.degraded == (f"{_BRIDGE_LABEL}: unit file not writable",)


@pytest.mark.asyncio
async def test_concurrent_lock_returns_409_while_status_stays_open(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    harness.stage_entered = threading.Event()
    harness.stage_block = threading.Event()
    app = build_app(
        harness.root,
        effects=harness.effects,
        root_pid=777,
        root_sha=_OLD_SHA,
        request_exit=_no_exit,
    )
    transport = httpx.ASGITransport(app=app)
    archive = _make_release_archive(_NEW_SHA)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = asyncio.create_task(
            client.post(
                ROOT_STAGE_PATH,
                headers={
                    **_auth_headers(),
                    ROOT_RELEASE_ID_HEADER: "rel-new",
                    ROOT_RELEASE_SHA_HEADER: _NEW_SHA,
                },
                content=archive,
            )
        )
        while not harness.stage_entered.is_set():
            await asyncio.sleep(0.01)

        # Read-only status still succeeds while mutating op holds lock.
        assert (await client.get(ROOT_STATUS_PATH, headers=_auth_headers())).status_code == 200
        conflict = await client.post(ROOT_STOP_PATH, headers=_auth_headers(), content=b"{}")
        assert conflict.status_code == 409

        harness.stage_block.set()
        res = await first
        assert res.status_code == 200


@pytest.mark.asyncio
async def test_stage_rejects_traversal_symlink_mismatch_and_oversize(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    app = build_app(
        harness.root,
        effects=harness.effects,
        root_pid=777,
        root_sha=_OLD_SHA,
        request_exit=_no_exit,
        max_archive_bytes=4096,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for bad_archive in (
            _make_release_archive(_NEW_SHA, traversal=True),
            _make_symlink_escape_archive(),
            _make_release_archive(_OLD_SHA),  # SHA mismatch vs header
        ):
            res = await client.post(
                ROOT_STAGE_PATH,
                headers={
                    **_auth_headers(),
                    ROOT_RELEASE_ID_HEADER: "rel-bad",
                    ROOT_RELEASE_SHA_HEADER: _NEW_SHA,
                },
                content=bad_archive,
            )
            assert res.status_code == 400
            reply = RootStageReply.model_validate_json(res.content)
            assert reply.ok is False
            assert not (harness.layout.deploy_staging_dir / "root-stage-rel-bad").exists()

        oversize = await client.post(
            ROOT_STAGE_PATH,
            headers={
                **_auth_headers(),
                ROOT_RELEASE_ID_HEADER: "rel-big",
                ROOT_RELEASE_SHA_HEADER: _NEW_SHA,
            },
            content=b"x" * 5000,
        )
        assert oversize.status_code == 413
        missing_hdr = await client.post(
            ROOT_STAGE_PATH,
            headers=_auth_headers(),
            content=_make_release_archive(_NEW_SHA),
        )
        assert missing_hdr.status_code == 400


@pytest.mark.parametrize("reclaimable", [True, False])
def test_stage_requires_disk_headroom_and_keeps_the_uploaded_archive(
    tmp_path: Path, reclaimable: bool
) -> None:
    harness = _Harness(tmp_path, with_bridge=False)
    staging = harness.layout.deploy_staging_dir
    stale = staging / "stale"
    stale.mkdir(parents=True)
    archive = staging / "upload-1.tar.gz"
    _ = archive.write_bytes(_make_release_archive(_NEW_SHA))

    def disk_free(_path: Path) -> int:
        return 10**12 if reclaimable and not stale.exists() else 0

    def stage() -> None:
        _ = stage_release(
            archive_path=archive,
            release_id="rel-new",
            sha=_NEW_SHA,
            include_bridges=False,
            config=harness.config,
            run_subprocess=harness.effects.run_subprocess,
            steps=harness.effects.stage_steps,
            disk_free_bytes=disk_free,
        )

    if reclaimable:
        stage()
        assert "stage:host:rel-new" in harness.events
    else:
        with pytest.raises(RuntimeError, match="Insufficient disk space"):
            stage()
        assert harness.events == []
    assert not stale.exists()
    assert archive.is_file()


@pytest.mark.asyncio
async def test_a_failed_host_leaves_the_bridges_as_they_were(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    rel_dir = harness.layout.releases_dir / "rel-new"
    rel_dir.mkdir(parents=True)
    _ = (rel_dir / RELEASE_RECORD).write_text(
        ReleaseRecord(
            commit=_NEW_SHA, code_version=1, committed_at="2026-12-21T09:00:00+00:00"
        ).to_json(),
        encoding="utf-8",
    )
    app = build_app(
        harness.root,
        effects=harness.effects,
        root_pid=777,
        root_sha=_OLD_SHA,
        request_exit=_no_exit,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        py = bridge_release_python(harness.meiva_home, "rel-new")
        py.parent.mkdir(parents=True, exist_ok=True)
        _ = py.write_text("#!/bin/sh\n", encoding="utf-8")
        harness.activate_ok = False
        res2 = await client.post(
            ROOT_ACTIVATE_PATH,
            headers=_auth_headers(),
            content='{"release_id":"rel-new","include_bridges":true}',
        )
        assert res2.status_code == 500
        assert harness.bridge_plist is not None
        assert (
            plistlib.loads(harness.bridge_plist.read_bytes())["ProgramArguments"][0]
            == "/old/bridge/bin/interpreter"
        )


def test_bridge_helpers_retarget_validate_and_prune(tmp_path: Path) -> None:
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    plist = _write_dummy_plist(agents, _BRIDGE_LABEL, ["/old/interpreter", "--unit-arg", "18"])
    units = discover_bridges(agents).units
    assert len(units) == 1
    new_bytes = retarget_bridge_plist(units[0], python_bin=Path("/new/interpreter"))
    assert plistlib.loads(new_bytes)["ProgramArguments"] == [
        "/new/interpreter",
        "--unit-arg",
        "18",
    ]
    _ = plist.write_bytes(plistlib.dumps({"Label": "wrong.label", "ProgramArguments": ["/py"]}))
    broken = _write_dummy_plist(agents, "meiva.bridge.codex.19", ["/py"])
    _ = broken.write_text("<plist>", encoding="utf-8")
    found = discover_bridges(agents)
    assert found.units == ()
    assert [line.split(":")[0] for line in found.unreadable] == [_BRIDGE_LABEL, broken.stem]
    assert "does not match" in found.unreadable[0]

    releases = bridge_releases_dir(tmp_path)
    for idx, name in enumerate(("rel-1", "rel-2", "rel-3", "rel-4")):
        entry = releases / name
        entry.mkdir(parents=True)
        os.utime(entry, (idx + 1, idx + 1))
    removed = prune_bridge_releases(tmp_path, protected_names={"rel-1"}, keep=1)
    assert set(removed) == {"rel-2", "rel-3"}
    assert (releases / "rel-1").is_dir()
    assert (releases / "rel-4").is_dir()


@pytest.mark.parametrize(
    ("root_sha", "activate_ok", "exits"),
    [(_OLD_SHA, True, True), (_NEW_SHA, True, False), (_OLD_SHA, False, False)],
)
async def test_server_exits_after_answering_an_activation_of_another_commit(
    tmp_path: Path, root_sha: str, activate_ok: bool, exits: bool
) -> None:
    harness = _Harness(tmp_path, with_bridge=False)
    harness.activate_ok = activate_ok
    release = harness.layout.releases_dir / "rel-new"
    release.mkdir(parents=True)
    _ = (release / RELEASE_RECORD).write_text(
        ReleaseRecord(
            commit=_NEW_SHA, code_version=1, committed_at="2026-12-21T09:00:00+00:00"
        ).to_json(),
        encoding="utf-8",
    )
    server = build_server(
        harness.root,
        effects=harness.effects,
        root_pid=777,
        root_sha=root_sha,
        bind_host="127.0.0.1",
        port=0,
    )
    # Off the main thread uvicorn leaves this process's signal handlers alone.
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.01)
        address = TypeAdapter(tuple[object, ...]).validate_python(
            object_of(server.servers[0].sockets[0].getsockname)
        )
        assert len(address) >= 2 and isinstance(address[1], int)
        port = address[1]
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10
        ) as client:
            res = await client.post(
                ROOT_ACTIVATE_PATH,
                headers=_auth_headers(),
                content='{"release_id":"rel-new","include_bridges":false}',
            )
            assert RootActivateReply.model_validate_json(res.content).ok is activate_ok
            if exits:
                await asyncio.to_thread(thread.join, 10)
                assert not thread.is_alive()
            else:
                status = await client.get(ROOT_STATUS_PATH, headers=_auth_headers())
                assert status.status_code == 200
                assert not server.should_exit
    finally:
        server.should_exit = True
        await asyncio.to_thread(thread.join, 10)
