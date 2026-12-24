from __future__ import annotations

import json
import plistlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import override
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.api_contracts.host.health import (
    HOST_NAME,
    BesideCoreHealth,
    HostHealth,
    SideServiceHealth,
    UnstartedAgent,
)
from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
    UnitSpec,
)
from meiva_meta_harness.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from meiva_meta_harness.host_deploy.config import (
    HostUnitConfig,
    LocalDeployConfig,
    SidecarsConfig,
)
from meiva_meta_harness.host_deploy.contracts import ActivateSpec, DeployResult, HostLayout
from meiva_meta_harness.host_deploy.fs_ops import atomic_symlink
from meiva_meta_harness.host_deploy.plist import SIDECAR_MODULES, sidecar_plist_label
from meiva_meta_harness.host_deploy.updater import run_transient_update

_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
_OBJ = TypeAdapter(dict[str, object])
_OLD, _NEW = "1" * 40, "2" * 40
_HOST = "meiva.host.mini"
_BRIDGE = "meiva.bridge.antigravity.18"
_ENTRY_SOURCE = Path("meiva_meta_harness") / "entrypoints"


def _source_of(kind: str) -> str:
    return f"{SIDECAR_MODULES[kind].replace('.', '/')}.py"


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


def _activate(
    tmp_path: Path,
    *,
    healthy: bool,
    beside: BesideCoreHealth | None = None,
    ends: bool = False,
    supervised: type[FakeProcessSupervisor] = FakeProcessSupervisor,
    pruned: list[str] | None = None,
    sidecars: Mapping[str, object] | None = None,
    installed: Sequence[str] = (),
    contained: Sequence[str] = (),
) -> tuple[HostLayout, Path, FakeProcessSupervisor, DeployResult]:
    home, user_home = tmp_path / "host", tmp_path / "user"
    agents = user_home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    layout = HostLayout(home)
    _ = _release(layout, "rel-old", _OLD)
    release = _release(layout, "rel-new", _NEW)
    for kind in contained:
        module = release / ".venv/lib/python3.12/site-packages" / _source_of(kind)
        module.parent.mkdir(parents=True, exist_ok=True)
        module.touch()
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
        sidecars=SidecarsConfig.model_validate_json(json.dumps(dict(sidecars or {}))),
    )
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
        web_port=8290,
        host_label=_HOST,
        web_label=None,
        health_timeout_s=0.5,
        force=True,
        deploy=deploy,
    )
    bridge = ServiceRef(_BRIDGE, 501)
    _ = (agents / f"{_BRIDGE}.plist").write_bytes(b"<independent bridge definition/>")
    services = [ServiceRef(sidecar_plist_label("mini", kind), 501) for kind in installed]
    for service in services:
        _ = (agents / f"{service.label}.plist").write_bytes(b"<old plist/>")
    supervisor = supervised(
        initial={
            ServiceRef(_HOST, 501): ProcessStatus(ServiceState.RUNNING, 100),
            bridge: ProcessStatus(ServiceState.RUNNING, 101),
            **{service: ProcessStatus(ServiceState.RUNNING, 200) for service in services},
        }
    )
    mono = [0.0]
    answers = [0]

    def probe(_url: str, _timeout: float) -> HostHealth | None:
        answers[0] += 1
        if ends and answers[0] > 1:
            return None
        sha = _NEW if healthy else _OLD
        said = {} if beside is None else beside.model_dump()
        return HostHealth.model_validate({"name": HOST_NAME, "home": str(home), "sha": sha, **said})

    def prune(_keep: int, prune_layout: HostLayout) -> dict[str, list[str]]:
        if pruned is not None:
            pruned.append(prune_layout.current_link.resolve().name)
        return {}

    def run(
        args: Sequence[str],
        _env: dict[str, str] | None,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        pytest.fail(f"Unexpected {operation} command in {cwd}: {args}")

    result = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=lambda: mono[0],
        sleep=lambda s: mono.__setitem__(0, mono[0] + s),
        supervisor=supervisor,
        run_subprocess=run,
        probe_health=probe,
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


def test_what_the_host_reports_beside_its_core_is_listed_on_an_active_update(
    tmp_path: Path,
) -> None:
    agent = UUID(int=7)
    beside = BesideCoreHealth(
        side_services=(
            SideServiceHealth(name="shells", state="up"),
            SideServiceHealth(name="browser", state="degraded", reason="port in use"),
            SideServiceHealth(name="balances", state="starting"),
        ),
        unstarted_agents=(UnstartedAgent(agent=agent, reason="its database is newer"),),
    )
    layout, _, _, result = _activate(tmp_path, healthy=True, beside=beside)
    expected = (
        "browser: port in use",
        "balances: still starting",
        f"agent {agent}: its database is newer",
    )
    assert result.status == "active" and result.degraded == expected
    doc = _OBJ.validate_json((layout.deploy_runs_dir / "rel-new.json").read_bytes())
    assert doc["ok"] is True and doc["degraded"] == list(expected)


def test_a_host_that_ends_after_its_first_answer_fails_the_update(tmp_path: Path) -> None:
    layout, _, _, result = _activate(tmp_path, healthy=True, contained=_DEFAULT_SIDECARS, ends=True)
    assert result.status == "failed"
    assert result.message == "the Host stopped serving after it had started"
    doc = _OBJ.validate_json((layout.deploy_runs_dir / "rel-new.json").read_bytes())
    assert doc["ok"] is False and doc["failed_service"] == "host"


def test_a_release_that_opens_no_agents_database_fails_the_update(tmp_path: Path) -> None:
    agent = UUID("0190a000-0000-7000-8000-00000000f001")
    beside = BesideCoreHealth(
        unstarted_agents=(UnstartedAgent(agent=agent, reason="its database did not open"),),
        no_agent_database_opens=True,
    )
    _, _, _, result = _activate(tmp_path, healthy=True, contained=_DEFAULT_SIDECARS, beside=beside)
    assert result.status == "failed"
    assert "opens the database of no Agent here" in result.message
    assert f"agent {agent}: its database did not open" in result.message


class _RefusesPtyUnit(FakeProcessSupervisor):
    @override
    def install(self, unit: UnitSpec) -> None:
        if unit.service.label == sidecar_plist_label("mini", "pty-sessions"):
            raise OSError("unit file not writable")
        super().install(unit)


def test_a_sidecar_that_cannot_be_installed_is_listed_and_the_others_start(tmp_path: Path) -> None:
    _, _, supervisor, result = _activate(
        tmp_path, healthy=True, contained=_DEFAULT_SIDECARS, supervised=_RefusesPtyUnit
    )
    assert result.status == "active"
    assert result.degraded == ("pty-sessions: unit file not writable",)
    others = set(_DEFAULT_SIDECARS) - {"pty-sessions"}
    assert {_state(supervisor, kind) for kind in others} == {ServiceState.RUNNING}


def test_a_sidecar_that_does_not_stay_up_is_listed(tmp_path: Path) -> None:
    _, _, _, result = _activate(
        tmp_path, healthy=True, contained=_DEFAULT_SIDECARS, supervised=_PtyEndsAtOnce
    )
    assert result.status == "active"
    assert result.degraded == ("pty-sessions: it is not running after its restart",)


class _PtyEndsAtOnce(FakeProcessSupervisor):
    @override
    def status(self, service: ServiceRef) -> ProcessStatus:
        if service.label == sidecar_plist_label("mini", "pty-sessions"):
            return ProcessStatus(ServiceState.STOPPED)
        return super().status(service)


def test_activation_leaves_independent_bridge_running(tmp_path: Path) -> None:
    _, host_plist, supervisor, result = _activate(tmp_path, healthy=True)
    bridge = ServiceRef(_BRIDGE, 501)
    assert result.status == "active"
    assert supervisor.status(bridge).pid == 101
    assert not _reloads(supervisor, _BRIDGE)
    assert (
        host_plist.with_name(f"{_BRIDGE}.plist").read_bytes() == b"<independent bridge definition/>"
    )


_DEFAULT_SIDECARS = ("browser", "computer-mcp", "mcp-daemon", "pty-sessions")


def _state(supervisor: FakeProcessSupervisor, kind: str) -> ServiceState:
    return supervisor.status(ServiceRef(sidecar_plist_label("mini", kind), 501)).state


def _installed(host_plist: Path) -> set[str]:
    return {path.stem for path in host_plist.parent.glob("*.plist")}


def test_a_first_update_installs_and_starts_every_default_sidecar(tmp_path: Path) -> None:
    _, plist, supervisor, result = _activate(tmp_path, healthy=True, contained=_DEFAULT_SIDECARS)
    assert result.status == "active"
    labels = {sidecar_plist_label("mini", kind) for kind in _DEFAULT_SIDECARS}
    assert _installed(plist) == {_HOST, _BRIDGE, *labels}
    assert {_state(supervisor, kind) for kind in _DEFAULT_SIDECARS} == {ServiceState.RUNNING}


# meiva:note
# `host.json` decides both ways: a sidecar set to `null`, or whose section is gone when it has no default, is stopped and its unit file removed. Only the exact labels of this host's own sidecars are touched.
def test_a_sidecar_without_configuration_is_stopped_and_removed(tmp_path: Path) -> None:
    layout, plist, supervisor, result = _activate(
        tmp_path,
        healthy=True,
        sidecars={"mcp-daemon": None},
        installed=("mcp-daemon", "memory-search"),
        contained=tuple(SIDECAR_MODULES),
    )
    assert result.status == "active"
    kept = {sidecar_plist_label("mini", kind) for kind in ("browser", "computer-mcp")}
    assert _installed(plist) == {
        _HOST,
        _BRIDGE,
        *kept,
        sidecar_plist_label("mini", "pty-sessions"),
    }
    assert _state(supervisor, "mcp-daemon") is ServiceState.NOT_LOADED
    assert _state(supervisor, "memory-search") is ServiceState.NOT_LOADED
    assert supervisor.status(ServiceRef(_BRIDGE, 501)).pid == 101
    doc = json.loads((layout.deploy_runs_dir / "rel-new.json").read_text(encoding="utf-8"))
    assert doc["removed_services"] == ["mcp-daemon", "memory-search"]


# meiva:note
# Going back to a release from before a sidecar existed: its unit would start a module that is not there, over and over.
def test_a_release_without_a_sidecars_module_has_that_sidecar_removed(tmp_path: Path) -> None:
    _, plist, supervisor, result = _activate(
        tmp_path,
        healthy=True,
        installed=("browser", "mcp-daemon"),
        contained=("browser",),
    )
    assert result.status == "active"
    assert _installed(plist) == {_HOST, _BRIDGE, sidecar_plist_label("mini", "browser")}
    assert _state(supervisor, "mcp-daemon") is ServiceState.NOT_LOADED
