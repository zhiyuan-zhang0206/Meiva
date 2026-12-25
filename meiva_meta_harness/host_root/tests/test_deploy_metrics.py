"""Local deploy timing, quiesce, and single-step / cross-step downtime metrics."""

from __future__ import annotations

import io
import json
import logging
import tarfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter, ValidationError

from base.api_contracts.host.health import HostHealth
from base.api_contracts.host.root import (
    ROOT_ACTIVATE_PATH,
    ROOT_STAGE_PATH,
    ROOT_START_PATH,
    ROOT_STOP_PATH,
    RootActivateReply,
    RootActivateRequest,
    RootLifecycleReply,
    RootLifecycleRequest,
    RootStageReply,
)
from base.host.system.launchd import render_unit_plist
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from base.paths import harness_root
from meiva_meta_harness.host.net.peer_exchange import HostQuiesceReply
from meiva_meta_harness.host.system.process_supervisor import ProcessStatus, ServiceRef, UnitSpec
from meiva_meta_harness.host_deploy import (
    HostLayout,
    HostUnitConfig,
    HostUnits,
    LocalDeployConfig,
    RenderedUnit,
    atomic_symlink,
    read_deploy_status,
    read_last_stop,
    sidecar_plist_label,
)
from meiva_meta_harness.host_deploy.tests.service_fixture import (
    RunningServices,
    install_and_run,
    write_host_json,
)
from meiva_meta_harness.host_root.bridges import bridge_release_python, discover_bridges
from meiva_meta_harness.host_root.client import RootControlClient
from meiva_meta_harness.host_root.config import RootConfig, RootHost
from meiva_meta_harness.host_root.lifecycle import (
    RootEffects,
    activate_release,
    start_services,
    stop_services,
)
from meiva_meta_harness.host_root.orchestrate import fleet_update
from meiva_meta_harness.host_root.staging import StageSteps, stage_release
from meiva_meta_harness.host_root.targets import RootTarget

_T0 = datetime(2026, 12, 25, 8, 0, 0, tzinfo=UTC)
_OLD_SHA = "1" * 40
_NEW_SHA = "2" * 40
_TOKEN = "metrics-test-bearer-token-0123456789"  # noqa: S105
_NODE = "host-a"
_HOST_LABEL = f"meiva.host.{_NODE}"
_WEB_LABEL = f"meiva.web.{_NODE}"
_SIDE_LABEL = sidecar_plist_label(_NODE, "pty-sessions")
_BRIDGE_LABEL = "meiva.bridge.test.1"
_UID = 501
_JSON = TypeAdapter(dict[str, object])


class _FakeClock:
    def __init__(self, start: datetime = _T0) -> None:
        self.wall = start
        self.mono = 0.0

    def clock(self) -> datetime:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += timedelta(seconds=seconds)


@dataclass
class _TimedSupervisor:
    """Thin delegating wrapper that advances `_FakeClock` at deterministic lifecycle points."""

    inner: RunningServices
    timer: _FakeClock
    stop_host_s: float = 0.0
    reload_host_s: float = 0.0
    reload_beside_s: float = 0.0
    reload_bridge_s: float = 0.0
    start_bridge_s: float = 0.0
    stop_replaced_s: float = 0.0

    def status(self, service: ServiceRef) -> ProcessStatus:
        return self.inner.status(service)

    def stop(self, service: ServiceRef) -> None:
        if service.label == _HOST_LABEL:
            self.timer.advance(self.stop_host_s)
        elif service.label not in {_WEB_LABEL, _SIDE_LABEL, _BRIDGE_LABEL}:
            self.timer.advance(self.stop_replaced_s)
        self.inner.stop(service)

    def start(self, service: ServiceRef, *, unit_path: Path | None = None) -> None:
        if service.label == _BRIDGE_LABEL:
            self.timer.advance(self.start_bridge_s)
        self.inner.start(service, unit_path=unit_path)

    def remove(self, service: ServiceRef, *, unit_path: Path | None = None) -> None:
        self.inner.remove(service, unit_path=unit_path)

    def reload(self, unit: UnitSpec) -> int | None:
        label = unit.service.label
        if label == _HOST_LABEL:
            self.timer.advance(self.reload_host_s)
        elif label == _BRIDGE_LABEL:
            self.timer.advance(self.reload_bridge_s)
        else:
            self.timer.advance(self.reload_beside_s)
        return self.inner.reload(unit)


def _write_archive(path: Path, sha: str) -> Path:
    buf = io.BytesIO()
    record = (
        ReleaseRecord(commit=sha, code_version=1, committed_at=_T0.isoformat())
        .to_json()
        .encode("utf-8")
    )
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in ((RELEASE_RECORD, record), ("pyproject.toml", b"[project]\n")):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_bytes(buf.getvalue())
    return path


def _write_bridge_plist(agents_dir: Path) -> Path:
    path = agents_dir / f"{_BRIDGE_LABEL}.plist"
    raw = render_unit_plist(
        label=_BRIDGE_LABEL,
        program_arguments=["/old/bridge/bin/interpreter", "--unit-arg", "1"],
        working_directory=agents_dir,
        stdout_path=agents_dir / f"{_BRIDGE_LABEL}.out.log",
        stderr_path=agents_dir / f"{_BRIDGE_LABEL}.err.log",
        environment={"HOME": str(agents_dir.parent)},
        lifecycle={"KeepAlive": True, "RunAtLoad": True},
    )
    _ = path.write_bytes(raw)
    return path


class _Env:
    def __init__(self, tmp_path: Path, *, with_bridge: bool = True, running: bool = True) -> None:
        self.timer = _FakeClock()
        self.host_home = (tmp_path / "host").resolve()
        self.user_home = (tmp_path / "user").resolve()
        self.meiva_home = self.user_home / ".meiva"
        self.agents_dir = self.user_home / "Library" / "LaunchAgents"
        self.agents_dir.mkdir(parents=True)
        self.host_home.mkdir(parents=True)
        self.meiva_home.mkdir(parents=True)
        token_path = self.host_home / "meiva.token"
        _ = token_path.write_text(_TOKEN + "\n", encoding="utf-8")
        token_path.chmod(0o600)

        self.layout = HostLayout(self.host_home)
        old_rel = self.layout.releases_dir / "rel-old"
        old_rel.mkdir(parents=True)
        _ = (old_rel / RELEASE_RECORD).write_text(
            ReleaseRecord(commit=_OLD_SHA, code_version=1, committed_at=_T0.isoformat()).to_json(),
            encoding="utf-8",
        )
        atomic_symlink(self.layout.current_link, old_rel)

        old_harness = harness_root(self.meiva_home) / "releases" / _OLD_SHA
        old_harness.mkdir(parents=True)
        atomic_symlink(harness_root(self.meiva_home) / "current", old_harness)

        _ = write_host_json(self.host_home)
        self.inner = RunningServices(self.host_home)
        _ = install_and_run(self.inner, self.agents_dir, _HOST_LABEL)
        _ = install_and_run(self.inner, self.agents_dir, _WEB_LABEL, web_port=8290)
        _ = install_and_run(self.inner, self.agents_dir, _SIDE_LABEL)
        if with_bridge:
            _ = _write_bridge_plist(self.agents_dir)
            if running:
                self.inner.set_running(ServiceRef(_BRIDGE_LABEL, _UID), 201)
        if not running:
            for label in (_HOST_LABEL, _WEB_LABEL, _SIDE_LABEL):
                self.inner.stop(ServiceRef(label, _UID))
        self.supervisor = _TimedSupervisor(self.inner, self.timer)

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
            node=_NODE,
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
        self.quiesce_s = 0.0
        self.quiesce_drained = True
        self.quiesce_turns = 0
        self.stage_delays = {
            "harness": 0.0,
            "web_pools": 0.0,
            "host": 0.0,
            "bridges": 0.0,
            "prune": 0.0,
        }
        self.health_checks_delay_s = 0.0

        self.stage_steps = StageSteps(
            stage_harness=self._stage_harness,
            stage_web_pools=self._stage_web_pools,
            stage_host=self._stage_host,
            stage_bridges=self._stage_bridges,
            stage_rust_pools=lambda _s, _c, _r: False,
        )
        self.effects = RootEffects(
            supervisor=self.supervisor,
            uid=_UID,
            run_subprocess=self.inner.run,
            probe_health=self._probe_health,
            probe_url=self.inner.page,
            http_post=self._http_post,
            clock=self.timer.clock,
            monotonic=self.timer.monotonic,
            sleep=self.timer.sleep,
            stage_steps=self.stage_steps,
            render_units=lambda _cfg, _rel, _run: self.units,
        )

    def _probe_health(self, url: str, timeout: float) -> HostHealth | None:
        if self.health_checks_delay_s:
            self.timer.advance(self.health_checks_delay_s)
        return self.inner.health(url, timeout)

    def _http_post(
        self, url: str, body: Mapping[str, object], token: str | None, timeout: float
    ) -> tuple[int, dict[str, object]]:
        self.timer.advance(self.quiesce_s)
        _ = self.inner.post(url, body, token, timeout)
        reply = HostQuiesceReply(
            ok=True,
            quiescing=True,
            drained=self.quiesce_drained,
            running_turns=self.quiesce_turns,
        )
        return 200, reply.model_dump(mode="json")

    def _prune(
        self,
        _config: RootConfig,
        _layout: HostLayout,
        _release_id: str,
        _sha: str,
        _keep_staging: object,
    ) -> dict[str, list[str]]:
        self.timer.advance(self.stage_delays["prune"])
        return {"releases": [], "shared_pools": [], "bridges": [], "harness": [], "staging": []}

    def _stage_harness(
        self, _source: Path, sha: str, config: RootConfig, _run: object
    ) -> Path | None:
        self.timer.advance(self.stage_delays["harness"])
        rel = harness_root(config.meiva_home) / "releases" / sha
        rel.mkdir(parents=True, exist_ok=True)
        return rel

    def _stage_web_pools(self, _source: Path, _config: RootConfig, _run: object) -> None:
        self.timer.advance(self.stage_delays["web_pools"])

    def _stage_host(
        self, _source: Path, release_id: str, sha: str, config: RootConfig, _run: object
    ) -> Path:
        self.timer.advance(self.stage_delays["host"])
        rel = HostLayout(config.host_home).releases_dir / release_id
        rel.mkdir(parents=True, exist_ok=True)
        _ = (rel / RELEASE_RECORD).write_text(
            ReleaseRecord(commit=sha, code_version=1, committed_at=_T0.isoformat()).to_json(),
            encoding="utf-8",
        )
        return rel

    def _stage_bridges(
        self, _source: Path, release_id: str, _sha: str, config: RootConfig, _run: object
    ) -> tuple[str, ...]:
        bridges = discover_bridges(config.agents_dir).units
        if not bridges:
            return ()
        self.timer.advance(self.stage_delays["bridges"])
        py = bridge_release_python(config.meiva_home, release_id)
        py.parent.mkdir(parents=True, exist_ok=True)
        _ = py.write_text("#!/bin/sh\n", encoding="utf-8")
        return tuple(unit.label for unit in bridges)


def _stage(env: _Env, tmp_path: Path, release_id: str = "rel-new") -> None:
    archive = _write_archive(tmp_path / f"{release_id}.tar.gz", _NEW_SHA)
    _ = stage_release(
        archive_path=archive,
        release_id=release_id,
        sha=_NEW_SHA,
        include_bridges=True,
        config=env.config,
        run_subprocess=env.effects.run_subprocess,
        steps=env.stage_steps,
        disk_free_bytes=lambda _p: 10**12,
        prune=env._prune,
        monotonic=env.timer.monotonic,
        clock=env.timer.clock,
    )


def _assert_single_step_activation(
    doc: dict[str, object],
    *,
    expected_stage: dict[str, float],
) -> None:
    assert doc["stage_timings"] == expected_stage
    assert doc["prune_pending"] is False
    assert _JSON.validate_python(doc["prune"])["status"] == "ok"
    assert doc["quiesce"] == {"forced": False, "drained": False, "remaining_turns": 2}
    timings = _JSON.validate_python(doc["timings"])
    assert "prune_s" not in timings
    assert timings == {
        "quiesce_s": 3.0,
        "stop_host_s": 1.5,
        "switch_release_s": 0.0,
        "start_host_s": 2.5,
        "start_beside_s": 2.0,
        "bridges_s": 0.75,
        "total_s": 9.75,
    }
    assert _JSON.validate_python(doc["downtime"]) == {
        "was_stopped_before_activate": False,
        "host_downtime_s": 4.0,
        "service_downtime_s": 6.75,
        "turn_freeze_s": 7.0,
    }


def test_stage_writes_timings_and_activate_preserves_and_records_single_step_metrics(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    env = _Env(tmp_path, with_bridge=True, running=True)
    env.stage_delays = {
        "harness": 1.2,
        "web_pools": 2.3,
        "host": 3.4,
        "bridges": 0.5,
        "prune": 4.0,
    }
    caplog.set_level(logging.INFO)
    _stage(env, tmp_path)

    status_path = env.layout.deploy_runs_dir / "rel-new.json"
    staged_doc = read_deploy_status(status_path)
    assert staged_doc is not None
    expected_stage = {
        "extract_s": 0.0,
        "harness_s": 1.2,
        "web_pools_s": 2.3,
        "host_s": 3.4,
        "bridges_s": 0.5,
        "prune_s": 4.0,
        "total_s": 11.4,
    }
    assert staged_doc["stage_timings"] == expected_stage
    assert staged_doc["prune_pending"] is False
    assert _JSON.validate_python(staged_doc["prune"])["status"] == "ok"
    assert any("stage_release complete" in rec.message for rec in caplog.records)

    env.quiesce_s = 3.0
    env.quiesce_drained = False
    env.quiesce_turns = 2
    env.supervisor.stop_host_s = 1.5
    env.supervisor.reload_host_s = 2.5
    env.supervisor.reload_beside_s = 1.0  # web + pty-sessions = 2.0
    env.supervisor.reload_bridge_s = 0.75

    reply = activate_release(
        env.root,
        RootActivateRequest(release_id="rel-new", include_bridges=True, force=False),
        effects=env.effects,
    )
    assert reply.ok is True, reply.error
    # Wire contract stays free of timing/downtime keys.
    wire = _JSON.validate_json(reply.model_dump_json())
    assert "timings" not in wire and "downtime" not in wire and "stage_timings" not in wire

    doc = read_deploy_status(status_path)
    assert doc is not None
    _assert_single_step_activation(doc, expected_stage=expected_stage)
    assert any("activate_release complete" in rec.message for rec in caplog.records)


def test_force_activate_skips_quiesce_and_marks_forced(tmp_path: Path) -> None:
    env = _Env(tmp_path, with_bridge=False, running=True)
    _stage(env, tmp_path)
    env.quiesce_s = 99.0
    env.supervisor.stop_host_s = 1.0
    env.supervisor.reload_host_s = 2.0
    env.supervisor.reload_beside_s = 0.5  # web + pty-sessions = 1.0

    reply = activate_release(
        env.root,
        RootActivateRequest(release_id="rel-new", include_bridges=False, force=True),
        effects=env.effects,
    )
    assert reply.ok is True, reply.error
    doc = read_deploy_status(env.layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None
    assert doc["quiesce"] == {"forced": True, "drained": None, "remaining_turns": None}
    timings = _JSON.validate_python(doc["timings"])
    assert "quiesce_s" not in timings
    assert "prune_s" not in timings
    assert timings == {
        "stop_host_s": 1.0,
        "switch_release_s": 0.0,
        "start_host_s": 2.0,
        "start_beside_s": 1.0,
        "total_s": 4.0,
    }
    downtime = _JSON.validate_python(doc["downtime"])
    assert downtime == {
        "was_stopped_before_activate": False,
        "host_downtime_s": 3.0,
        "service_downtime_s": 4.0,
        "turn_freeze_s": 3.0,
    }


def test_two_step_stop_wait_42s_then_activate_computes_cross_step_downtime(
    tmp_path: Path,
) -> None:
    env = _Env(tmp_path, with_bridge=True, running=True)
    _stage(env, tmp_path)
    env.quiesce_s = 3.0
    env.quiesce_drained = True
    env.quiesce_turns = 0
    env.supervisor.stop_host_s = 2.0

    stop_reply = stop_services(env.root, RootLifecycleRequest(), effects=env.effects)
    assert stop_reply.ok is True, stop_reply.error
    last_stop = read_last_stop(env.layout)
    assert last_stop is not None
    assert (
        last_stop.quiesce_started_at,
        last_stop.stopped_at,
        last_stop.quiesce_s,
        last_stop.quiesce_drained,
        last_stop.quiesce_remaining_turns,
        last_stop.stop_total_s,
        last_stop.previous_release,
    ) == (_T0, _T0 + timedelta(seconds=5.0), 3.0, True, 0, 5.0, "rel-old")

    # Simulate 42s external backup/check gap between stop and activate.
    env.timer.advance(42.0)
    env.supervisor.stop_host_s = 0.0
    env.supervisor.reload_host_s = 8.0
    env.supervisor.reload_beside_s = 1.5  # web + pty-sessions = 3.0
    env.supervisor.reload_bridge_s = 2.0

    act_reply = activate_release(
        env.root,
        RootActivateRequest(release_id="rel-new", include_bridges=True, force=False),
        effects=env.effects,
    )
    assert act_reply.ok is True, act_reply.error
    assert not env.layout.last_stop_path.exists()

    doc = read_deploy_status(env.layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None
    assert "quiesce" not in doc
    assert "quiesce_s" not in _JSON.validate_python(doc["timings"])
    downtime = _JSON.validate_python(doc["downtime"])
    assert downtime == {
        "was_stopped_before_activate": True,
        "host_downtime_s": 8.0,
        "service_downtime_s": 13.0,
        "turn_freeze_s": 8.0,
        "pre_activate_gap_s": 42.0,
        "offline_window_s": 50.0,
        "offline_to_services_ready_s": 55.0,
        "end_to_end_turn_freeze_s": 55.0,
    }


def test_two_step_stop_then_start_writes_last_start_and_clears_last_stop(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    env = _Env(tmp_path, with_bridge=True, running=True)
    env.quiesce_s = 2.0
    env.supervisor.stop_host_s = 1.0
    caplog.set_level(logging.INFO)

    assert stop_services(env.root, RootLifecycleRequest(), effects=env.effects).ok is True
    assert env.layout.last_stop_path.exists()

    env.timer.advance(10.0)
    env.supervisor.reload_host_s = 4.0
    env.supervisor.reload_beside_s = 1.0  # pty-sessions + web = 2.0
    env.supervisor.start_bridge_s = 0.5

    start_reply = start_services(env.root, RootLifecycleRequest(), effects=env.effects)
    assert start_reply.ok is True, start_reply.error
    assert not env.layout.last_stop_path.exists()
    assert env.layout.last_start_path.is_file()

    start_doc = _JSON.validate_json(env.layout.last_start_path.read_text(encoding="utf-8"))
    assert start_doc["release_id"] == "rel-old"
    assert start_doc["timings"] == {
        "start_host_s": 4.0,
        "start_beside_s": 2.5,
        "bridges_s": 0.5,
        "total_s": 6.5,
    }
    assert start_doc["downtime"] == {
        "offline_window_s": 14.0,
        "offline_to_services_ready_s": 16.5,
        "end_to_end_turn_freeze_s": 17.0,
    }
    assert any("start_services complete" in rec.message for rec in caplog.records)


@pytest.mark.parametrize(
    "bad_content",
    [
        "{not-json",
        "[]",
        json.dumps({"stopped_at": "2026-12-25T09:00:00Z"}),  # future timestamp (+1h)
        json.dumps({"stopped_at": "not-a-timestamp"}),
    ],
)
def test_corrupt_or_future_last_stop_degrades_without_failing(
    tmp_path: Path, bad_content: str, caplog: pytest.LogCaptureFixture
) -> None:
    env = _Env(tmp_path, with_bridge=False, running=False)
    _stage(env, tmp_path)
    env.layout.deploy_runs_dir.mkdir(parents=True, exist_ok=True)
    _ = env.layout.last_stop_path.write_text(bad_content, encoding="utf-8")
    caplog.set_level(logging.WARNING)

    reply = activate_release(
        env.root,
        RootActivateRequest(release_id="rel-new", include_bridges=False, force=False),
        effects=env.effects,
    )
    assert reply.ok is True, reply.error
    assert not env.layout.last_stop_path.exists()
    doc = read_deploy_status(env.layout.deploy_runs_dir / "rel-new.json")
    assert doc is not None
    downtime = _JSON.validate_python(doc["downtime"])
    for key in (
        "pre_activate_gap_s",
        "offline_window_s",
        "offline_to_services_ready_s",
        "end_to_end_turn_freeze_s",
    ):
        assert key not in downtime
    assert any(rec.levelno >= logging.WARNING for rec in caplog.records)


def test_wire_contracts_reject_extra_metric_fields_and_client_times_fleet_update(
    tmp_path: Path,
) -> None:
    for cls, base in (
        (
            RootStageReply,
            {"node": _NODE, "ok": True, "release_id": "rel-new", "sha": _NEW_SHA},
        ),
        (
            RootActivateReply,
            {
                "node": _NODE,
                "ok": True,
                "release_id": "rel-new",
                "current_release": "rel-new",
                "previous_release": "rel-old",
            },
        ),
        (
            RootLifecycleReply,
            {"node": _NODE, "ok": True, "action": "stop", "stopped_or_started": ()},
        ),
    ):
        with pytest.raises(ValidationError):
            _ = cls.model_validate({**base, "timings": {"total_s": 1.0}})

    timer = _FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == ROOT_STAGE_PATH:
            _ = request.read()
            timer.advance(1.2)
            body = RootStageReply(
                node=_NODE, ok=True, release_id="rel-2222222222", sha=_NEW_SHA
            ).model_dump(mode="json")
        elif request.url.path == ROOT_ACTIVATE_PATH:
            timer.advance(3.4)
            body = RootActivateReply(
                node=_NODE,
                ok=True,
                release_id="rel-2222222222",
                current_release="rel-2222222222",
                previous_release="rel-old",
                restarted_services=("host",),
            ).model_dump(mode="json")
        elif request.url.path in {ROOT_STOP_PATH, ROOT_START_PATH}:
            body = RootLifecycleReply(
                node=_NODE, ok=True, action="stop", stopped_or_started=()
            ).model_dump(mode="json")
        else:
            raise AssertionError(request.url.path)
        return httpx.Response(200, json=body)

    archive_path = _write_archive(tmp_path / "rel.tar.gz", _NEW_SHA)
    from meiva_meta_harness.host_root.archive import ReleaseArchive

    archive = ReleaseArchive(
        sha=_NEW_SHA,
        release_id="rel-2222222222",
        path=archive_path,
        code_version=1,
        committed_at=_T0.isoformat(),
    )
    target = RootTarget(
        node=_NODE, base_url="http://127.0.0.1:18283", token=_TOKEN, root_port=18283, is_local=True
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        res = fleet_update(
            (target,),
            RootControlClient(client=http),
            archive=archive,
            monotonic=timer.monotonic,
        )
    assert res.ok is True
    assert res.hosts[0].detail.endswith(" in 3.4s")
    assert res.hosts[0].data is not None
    assert "timings" not in res.hosts[0].data


def test_activate_release_does_not_prune_old_host_bridge_or_harness_releases(
    tmp_path: Path,
) -> None:
    env = _Env(tmp_path, with_bridge=True, running=True)
    _stage(env, tmp_path)
    old_host = env.layout.releases_dir / "rel-ancient"
    old_host.mkdir(parents=True)
    _ = (old_host / RELEASE_RECORD).write_text(
        ReleaseRecord(commit="0" * 40, code_version=1, committed_at=_T0.isoformat()).to_json(),
        encoding="utf-8",
    )
    old_bridge = env.meiva_home / "bridge" / "releases" / "rel-ancient"
    old_bridge.mkdir(parents=True)
    old_harness = harness_root(env.meiva_home) / "releases" / ("0" * 40)
    old_harness.mkdir(parents=True)
    stale_staging = env.layout.deploy_staging_dir / "root-stage-rel-new"
    stale_staging.mkdir(parents=True)

    reply = activate_release(
        env.root,
        RootActivateRequest(release_id="rel-new", include_bridges=True, force=True),
        effects=env.effects,
    )
    assert reply.ok is True, reply.error
    assert old_host.is_dir()
    assert old_bridge.is_dir()
    assert old_harness.is_dir()
    assert stale_staging.is_dir()
