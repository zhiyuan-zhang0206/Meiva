from __future__ import annotations

import json
import logging
import plistlib
from collections.abc import Sequence
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Literal

import pytest
from pydantic import TypeAdapter

from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
)
from meiva_meta_harness.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from meiva_meta_harness.host_deploy.config import HostUnitConfig, LocalDeployConfig
from meiva_meta_harness.host_deploy.contracts import ActivateSpec, DeployResult, HostLayout
from meiva_meta_harness.host_deploy.fs_ops import atomic_symlink
from meiva_meta_harness.host_deploy.plist import deploy_plist_label
from meiva_meta_harness.host_deploy.updater import (
    load_activate_spec,
    run_transient_update,
    write_activate_spec,
)

_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
_OBJ = TypeAdapter(dict[str, object])
_OLD, _NEW = "1" * 40, "2" * 40
_HOST = "io.meiva.host.mini"
_BRIDGES = ("io.meiva.bridge.antigravity.18", "io.meiva.bridge.antigravity.27")
_BridgeStartup = Literal[
    "running",
    "old-release",
    "old-pid",
    "import-error",
    "app-exit",
    "app-disappears",
    "app-restart",
    "print-error",
    "print-incomplete",
    "print-error-all",
]
_ENTRY_SOURCE = Path("meiva_meta_harness") / "entrypoints"


def _release(layout: HostLayout, release_id: str, commit: str) -> Path:
    release = layout.releases_dir / release_id
    (release / _ENTRY_SOURCE).mkdir(parents=True)
    _ = (release / RELEASE_RECORD).write_text(
        ReleaseRecord(commit=commit, code_version=1, committed_at=_NOW.isoformat()).to_json(),
        encoding="utf-8",
    )
    for name in ("node_entry.py", "web_entry.py"):
        _ = (release / _ENTRY_SOURCE / name).write_text(f"# {release_id}\n", encoding="utf-8")
    return release


class _BridgeCommands:
    """The non-launchd subprocesses the updater runs: bridge import checks and `/bin/ps`."""

    def __init__(
        self,
        supervisor: FakeProcessSupervisor,
        bridge_startup: _BridgeStartup | None,
        bridge_releases: dict[int, Path],
    ) -> None:
        self.supervisor = supervisor
        self.bridge_startup = bridge_startup
        self.bridge_releases = bridge_releases

    def __call__(
        self,
        args: Sequence[str],
        _env: dict[str, str] | None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        if args[0] == "/bin/ps":
            release = self.bridge_releases[int(args[3])]
            return (
                0,
                f"{release}/.venv/bin/python -I -B -X utf8 -m meiva_meta_harness.external_bridge --provider antigravity",
            )
        if args[-1] == "import meiva_meta_harness.external_bridge.__main__":
            return self.import_bridge(cwd)
        return 0, ""

    def import_bridge(self, cwd: Path | None) -> tuple[int, str]:
        if self.bridge_startup == "import-error":
            return 1, "ImportError: bridge dependency is missing"
        if self.bridge_startup in (
            "app-exit",
            "app-disappears",
            "app-restart",
            "print-error",
            "print-incomplete",
            "print-error-all",
        ):
            self._mutate_active_bridges(cwd)
        return 0, ""

    def _mutate_active_bridges(self, cwd: Path | None) -> None:
        for index, service in enumerate(ServiceRef(label, 501) for label in _BRIDGES):
            pid = self.supervisor.current(service).pid
            if pid is None or self.bridge_releases.get(pid) != cwd:
                continue
            self._mutate_bridge(service, index, cwd)

    def _mutate_bridge(self, service: ServiceRef, index: int, cwd: Path | None) -> None:
        if self.bridge_startup == "app-exit":
            self.supervisor.set_status(service, ProcessStatus(ServiceState.STOPPED))
        elif self.bridge_startup == "app-disappears":
            self.supervisor.set_status(service, ProcessStatus(ServiceState.NOT_LOADED))
        elif self.bridge_startup == "app-restart":
            new_pid = 9000 + index
            self.supervisor.set_running(service, new_pid)
            if cwd is not None:
                self.bridge_releases[new_pid] = cwd
        elif self.bridge_startup in ("print-error", "print-incomplete"):
            self.supervisor.script_status(service, ProcessStatus(ServiceState.UNKNOWN))
        elif self.bridge_startup == "print-error-all":
            self.supervisor.script_status(
                service,
                ProcessStatus(ServiceState.UNKNOWN),
                ProcessStatus(ServiceState.UNKNOWN),
                ProcessStatus(ServiceState.UNKNOWN),
            )


def _activate(
    tmp_path: Path,
    *,
    healthy: bool,
    pruned: list[str] | None = None,
    bridge_startup: _BridgeStartup | None = None,
) -> tuple[HostLayout, Path, FakeProcessSupervisor, DeployResult]:
    home, user_home = tmp_path / "host", tmp_path / "user"
    agents = user_home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    layout = HostLayout(home)
    _ = _release(layout, "rel-old", _OLD)
    _ = _release(layout, "rel-new", _NEW)
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-old")
    layout.bin_dir.mkdir(parents=True)
    _ = (layout.bin_dir / "node_entry.py").write_text("# installed\n", encoding="utf-8")
    _ = (agents / f"{_HOST}.plist").write_bytes(b"<old plist/>")
    layout.deploy_runs_dir.mkdir(parents=True)
    config = home / "host.json"
    _ = config.write_text('{"node":"mini"}', encoding="utf-8")
    deploy = LocalDeployConfig(
        python_bin=Path("/opt/toolchain/bin/python"),
        uv_bin=Path("/opt/uv"),
        host_label=_HOST,
        browser_port=8280,
        web_port=8290,
        host=HostUnitConfig(browser_session_db=home / "state" / "sessions.sqlite3"),
    )
    label = deploy_plist_label("mini", "rel-new")
    spec = ActivateSpec(
        release_id="rel-new",
        commit_sha=_NEW,
        host_home=str(home),
        config_path=str(config),
        user_home=str(user_home),
        node_name="mini",
        launch_agents_dir=str(agents),
        uid=501,
        port=18281,
        browser_port=None,
        web_port=8290,
        host_label=_HOST,
        web_label=None,
        deploy_label=label,
        plist_path=str(agents / f"{label}.plist"),
        health_timeout_s=0.5,
        force=True,
        deploy=deploy,
    )
    if bridge_startup is not None:
        for bridge in _BRIDGES:
            _ = (agents / f"{bridge}.plist").write_bytes(
                plistlib.dumps(
                    {
                        "Label": bridge,
                        "ProgramArguments": [
                            "/toolchain/bin/interpreter",
                            str(layout.node_entry_script),
                            "--home",
                            str(home),
                            "--module",
                            "meiva_meta_harness.external_bridge",
                            "--",
                            "--provider",
                            "antigravity",
                        ],
                    }
                )
            )
    initial_services: dict[ServiceRef, ProcessStatus] = {
        ServiceRef(_HOST, 501): ProcessStatus(ServiceState.RUNNING, 100),
    }
    if bridge_startup is not None:
        for index, label in enumerate(_BRIDGES, start=101):
            initial_services[ServiceRef(label, 501)] = ProcessStatus(ServiceState.RUNNING, index)
    bridge_releases: dict[int, Path] = {}
    bridge_services = [ServiceRef(bridge, 501) for bridge in _BRIDGES]

    def on_start(service: ServiceRef, pid: int, _unit_path: Path | None) -> None:
        if service not in bridge_services:
            return
        release = layout.current_link.resolve()
        if bridge_startup == "old-release":
            release = layout.releases_dir / "rel-old"
        if bridge_startup == "old-pid":
            old_pid = initial_services[service].pid
            if old_pid is not None:
                supervisor.set_running(service, old_pid)
                bridge_releases[old_pid] = release
            return
        bridge_releases[pid] = release

    supervisor = FakeProcessSupervisor(initial=initial_services, on_start=on_start)
    mono = [0.0]
    commands = _BridgeCommands(supervisor, bridge_startup, bridge_releases)

    def prune(_keep: int, prune_layout: HostLayout) -> dict[str, list[str]]:
        if pruned is not None:
            pruned.append(prune_layout.current_link.resolve().name)
        return {}

    result = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=lambda: mono[0],
        sleep=lambda s: mono.__setitem__(0, mono[0] + s),
        supervisor=supervisor,
        run_subprocess=commands,
        probe_health=lambda _u, _t: (True, _NEW if healthy else _OLD),
        probe_url=lambda _u, _t: True,
        prune=prune,
    )
    return layout, agents / f"{_HOST}.plist", supervisor, result


def _reloads(supervisor: FakeProcessSupervisor, label: str | None = None) -> list[Path | None]:
    return [
        call.unit_path
        for call in supervisor.calls
        if call.action == "reload" and (label is None or call.service.label == label)
    ]


def test_activation_installs_the_derived_host_plist_and_entrypoints_and_reloads_the_host(
    tmp_path: Path,
) -> None:
    layout, plist, supervisor, result = _activate(tmp_path, healthy=True)
    assert result.status == "active"
    # The host is reloaded from its plist file, never restarted by a signal with cached arguments.
    assert _reloads(supervisor, _HOST) == [plist]
    assert not [call for call in supervisor.calls if call.action == "restart"]
    rendered = _OBJ.validate_python(plistlib.loads(plist.read_bytes()))
    assert rendered["Label"] == _HOST
    assert (layout.bin_dir / "node_entry.py").read_bytes() == files(
        "meiva_meta_harness.entrypoints"
    ).joinpath("node_entry.py").read_bytes()
    assert (layout.bin_dir / "web_entry.py").is_file()


def test_a_failed_host_health_check_stops_where_it_is(tmp_path: Path) -> None:
    pruned: list[str] = []
    layout, plist, supervisor, result = _activate(tmp_path, healthy=False, pruned=pruned)
    assert result.status == "failed" and pruned == []
    # Nothing is restored: the pointers, the plist and the entrypoints keep the new release.
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-new").resolve()
    assert layout.previous_link.resolve() == (layout.releases_dir / "rel-old").resolve()
    rendered = _OBJ.validate_python(plistlib.loads(plist.read_bytes()))
    assert rendered["Label"] == _HOST
    assert (layout.bin_dir / "node_entry.py").read_bytes() == files(
        "meiva_meta_harness.entrypoints"
    ).joinpath("node_entry.py").read_bytes()
    assert len(_reloads(supervisor, _HOST)) == 1
    assert (layout.releases_dir / "rel-old").is_dir()
    doc = json.loads((layout.deploy_runs_dir / "rel-new.json").read_text(encoding="utf-8"))
    assert doc["status"] == "failed" and doc["ok"] is False
    assert doc["restarted_services"] == ["host"] and doc["failed_service"] == "host"
    assert doc["current_target"] == str(layout.releases_dir / "rel-new")
    assert doc["previous_target"] == str(layout.releases_dir / "rel-old")


def test_a_healthy_update_prunes_locally_right_after_active(tmp_path: Path) -> None:
    pruned: list[str] = []
    layout, _, _, result = _activate(tmp_path, healthy=True, pruned=pruned)
    assert result.status == "active" and pruned == ["rel-new"]
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-new").resolve()


def test_the_updater_loads_a_spec_without_any_decision_fields(tmp_path: Path) -> None:
    layout, _, _, _ = _activate(tmp_path, healthy=True)
    spec = ActivateSpec(
        release_id="rel-new",
        commit_sha=_NEW,
        host_home=str(layout.host_home),
        config_path="c",
        user_home="u",
        uid=1,
        port=1,
        browser_port=None,
        web_port=2,
        host_label=_HOST,
        web_label=None,
        deploy_label="d",
        plist_path=None,
    )
    path = tmp_path / "spec.json"
    write_activate_spec(path, spec)
    assert load_activate_spec(path) == spec


def test_bridge_startup_is_accepted_before_the_update_is_active(tmp_path: Path) -> None:
    layout, _, supervisor, result = _activate(tmp_path, healthy=True, bridge_startup="running")
    assert result.status == "active"
    for label in _BRIDGES:
        assert len(_reloads(supervisor, label)) == 1
        assert supervisor.current(ServiceRef(label, 501)).state is ServiceState.RUNNING
    assert layout.current_link.resolve() == layout.releases_dir / "rel-new"


@pytest.mark.parametrize(
    "bridge_startup",
    ["old-release", "old-pid", "import-error", "app-exit", "app-disappears", "app-restart"],
)
def test_bridge_startup_failure_stops_where_it_is_without_pruning(
    tmp_path: Path, bridge_startup: _BridgeStartup
) -> None:
    pruned: list[str] = []
    layout, _, _, result = _activate(
        tmp_path, healthy=True, bridge_startup=bridge_startup, pruned=pruned
    )
    assert result.status == "failed" and pruned == []
    assert layout.current_link.resolve() == layout.releases_dir / "rel-new"
    assert layout.previous_link.resolve() == layout.releases_dir / "rel-old"
    doc = json.loads((layout.deploy_runs_dir / "rel-new.json").read_text(encoding="utf-8"))
    assert doc["failed_service"].startswith("io.meiva.bridge.antigravity")
    assert doc["restarted_services"][0] == "host"


@pytest.mark.parametrize("bridge_startup", ["print-error", "print-incomplete"])
def test_bridge_acceptance_retries_an_unknown_pid_sample(
    tmp_path: Path, bridge_startup: _BridgeStartup
) -> None:
    _, _, supervisor, result = _activate(tmp_path, healthy=True, bridge_startup=bridge_startup)
    assert result.status == "active"
    assert supervisor.scripted_status_returns == len(_BRIDGES)


def test_bridge_acceptance_logs_when_every_pid_recheck_sample_is_unknown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        _, _, supervisor, result = _activate(
            tmp_path, healthy=True, bridge_startup="print-error-all"
        )
    assert result.status == "active"
    assert supervisor.scripted_status_returns == 3 * len(_BRIDGES)
    for label in _BRIDGES:
        assert f"Could not recheck the startup PID of bridge {label}" in caplog.messages
