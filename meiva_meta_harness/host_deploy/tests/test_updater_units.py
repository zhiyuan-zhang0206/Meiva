from __future__ import annotations

import json
import plistlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import override
from uuid import UUID

from pydantic import TypeAdapter

from base.api_contracts.host.health import (
    BesideCoreHealth,
    HostHealth,
    SideServiceHealth,
    UnstartedAgent,
)
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
)
from meiva_meta_harness.host_deploy.config import (
    HostUnitConfig,
    LocalDeployConfig,
    SidecarsConfig,
)
from meiva_meta_harness.host_deploy.contracts import DeployResult, HostLayout
from meiva_meta_harness.host_deploy.fs_ops import atomic_symlink
from meiva_meta_harness.host_deploy.host_check import SettingsRead
from meiva_meta_harness.host_deploy.internal.installed import find_installed
from meiva_meta_harness.host_deploy.node_deploy import ConvergeHelper, converge_permissions_helper
from meiva_meta_harness.host_deploy.plist import sidecar_plist_label
from meiva_meta_harness.host_deploy.tests.service_fixture import (
    DEFAULT_PORT,
    RunningServices,
    install_and_run,
    write_host_json,
)
from meiva_meta_harness.host_deploy.tests.unit_fixture import LAUNCHERS, units_of, wrap_units
from meiva_meta_harness.host_deploy.updater import ActivateSpec, run_transient_update

_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
_OBJ = TypeAdapter(dict[str, object])
_OLD, _NEW = "1" * 40, "2" * 40
_HOST = "meiva.host.mini"
_BRIDGE = "meiva.bridge.antigravity.18"


def _release(layout: HostLayout, release_id: str, commit: str) -> Path:
    release = layout.releases_dir / release_id
    release.mkdir(parents=True)
    _ = (release / RELEASE_RECORD).write_text(
        ReleaseRecord(commit=commit, code_version=1, committed_at=_NOW.isoformat()).to_json(),
        encoding="utf-8",
    )
    return release


def _activate(
    tmp_path: Path,
    *,
    healthy: bool,
    beside: BesideCoreHealth | None = None,
    ends: bool = False,
    supervised: type[RunningServices] = RunningServices,
    unwritable: str | None = None,
    sidecars: Mapping[str, object] | None = None,
    installed: Sequence[str] = (),
    wrapped: bool = False,
    converge_helper: ConvergeHelper = converge_permissions_helper,
) -> tuple[HostLayout, Path, RunningServices, DeployResult]:
    home, user_home = tmp_path / "host", tmp_path / "user"
    agents = user_home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    layout = HostLayout(home)
    _ = _release(layout, "rel-old", _OLD)
    _ = _release(layout, "rel-new", _NEW)
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-old")
    layout.bin_dir.mkdir(parents=True)
    _ = (layout.bin_dir / "node_entry.py").write_text("# installed\n", encoding="utf-8")
    layout.deploy_runs_dir.mkdir(parents=True)
    _ = write_host_json(home)
    supervisor = supervised(home)
    for label in (_HOST, *(sidecar_plist_label("mini", kind) for kind in installed)):
        _ = install_and_run(supervisor, agents, label)
    deploy = LocalDeployConfig(
        python_bin=Path("/opt/toolchain/bin/python"),
        uv_bin=Path("/opt/uv"),
        host_label=_HOST,
        browser_port=8280,
        web_port=8290,
        host=HostUnitConfig(browser_session_db=home / "state" / "sessions.sqlite3"),
        sidecars=SidecarsConfig.model_validate_json(json.dumps(dict(sidecars or {}))),
    )
    units = units_of(deploy, home=home, user_home=user_home, agents=agents)
    spec = ActivateSpec(
        release_id="rel-new",
        commit_sha=_NEW,
        host_home=str(home),
        user_home=str(user_home),
        launch_agents_dir=str(agents),
        uid=501,
        deploy=deploy,
        units=wrap_units(units) if wrapped else units,
        installed=find_installed(agents, home, uid=501),
        settings=SettingsRead(home / "host.json", (home / "host.json").read_bytes(), DEFAULT_PORT),
        health_timeout_s=0.5,
        force=True,
    )
    bridge = ServiceRef(_BRIDGE, 501)
    _ = (agents / f"{_BRIDGE}.plist").write_bytes(b"<independent bridge definition/>")
    supervisor.set_running(bridge, 101)
    supervisor.calls.clear()
    supervisor.beside = beside or BesideCoreHealth()
    supervisor.host_is_silent = not healthy
    if unwritable is not None:
        supervisor.unwritable = {sidecar_plist_label("mini", unwritable)}
    mono = [0.0]
    answers = [0]

    def probe(url: str, timeout: float) -> HostHealth | None:
        health = supervisor.health(url, timeout)
        answers[0] += health is not None
        return None if ends and answers[0] > 1 else health

    result = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=lambda: mono[0],
        sleep=lambda s: mono.__setitem__(0, mono[0] + s),
        supervisor=supervisor,
        run_subprocess=supervisor.run,
        probe_health=probe,
        probe_url=lambda _u, _t: True,
        converge_helper=converge_helper,
    )
    return layout, agents / f"{_HOST}.plist", supervisor, result


def _reloads(supervisor: RunningServices, label: str | None = None) -> list[Path | None]:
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
    assert _reloads(supervisor, _HOST) == [plist]
    rendered = _OBJ.validate_python(plistlib.loads(plist.read_bytes()))
    assert rendered["Label"] == _HOST
    assert (layout.bin_dir / "node_entry.py").read_text() == LAUNCHERS["node_entry.py"]
    assert (layout.bin_dir / "web_entry.py").is_file()


def test_wrapped_activation_converges_before_host_reload_and_proves_host_health(
    tmp_path: Path,
) -> None:
    seen: list[tuple[Path, bool]] = []

    def converge(release: Path, /, **_kwargs: object) -> None:
        # The stopped Host's definition has yet to be replaced.
        installed = find_installed(
            tmp_path / "user" / "Library" / "LaunchAgents", tmp_path / "host", uid=501
        )
        argv = installed.hosts()[0].definition["ProgramArguments"]
        seen.append((release, "--run" in TypeAdapter(list[str]).validate_python(argv)))

    layout, plist, supervisor, result = _activate(
        tmp_path, healthy=True, wrapped=True, converge_helper=converge
    )
    assert result.status == "active" and result.degraded == ()
    assert seen == [(layout.releases_dir / "rel-new", False)]
    assert _reloads(supervisor, _HOST) == [plist]
    picked = find_installed(plist.parent, layout.host_home, uid=501)
    assert picked.hosts()[0].service.label == _HOST


def test_a_failed_host_health_check_stops_where_it_is(tmp_path: Path) -> None:
    layout, plist, supervisor, result = _activate(tmp_path, healthy=False)
    assert result.status == "failed"
    # Nothing is restored: the pointers, the plist and the entrypoints keep the new release.
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-new").resolve()
    assert layout.previous_link.resolve() == (layout.releases_dir / "rel-old").resolve()
    rendered = _OBJ.validate_python(plistlib.loads(plist.read_bytes()))
    assert rendered["Label"] == _HOST
    assert (layout.bin_dir / "node_entry.py").read_text() == LAUNCHERS["node_entry.py"]
    assert len(_reloads(supervisor, _HOST)) == 1
    assert (layout.releases_dir / "rel-old").is_dir()
    doc = _OBJ.validate_json((layout.deploy_runs_dir / "rel-new.json").read_text(encoding="utf-8"))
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
    layout, _, _, result = _activate(tmp_path, healthy=True, ends=True)
    assert result.status == "failed"
    assert result.message.startswith("the Host stopped serving after it had started")
    doc = _OBJ.validate_json((layout.deploy_runs_dir / "rel-new.json").read_bytes())
    assert doc["ok"] is False and doc["failed_service"] == "host"


def test_a_release_that_opens_no_agents_database_fails_the_update(tmp_path: Path) -> None:
    agent = UUID("0190a000-0000-7000-8000-00000000f001")
    beside = BesideCoreHealth(
        unstarted_agents=(UnstartedAgent(agent=agent, reason="its database did not open"),),
        no_agent_database_opens=True,
    )
    _, _, _, result = _activate(tmp_path, healthy=True, beside=beside)
    assert result.status == "failed"
    assert "opens the database of no Agent here" in result.message
    assert f"agent {agent}: its database did not open" in result.message


def test_a_sidecar_that_cannot_be_installed_is_listed_and_the_others_start(tmp_path: Path) -> None:
    _, _, supervisor, result = _activate(tmp_path, healthy=True, unwritable="pty-sessions")
    assert result.status == "active"
    assert result.degraded == ("pty-sessions: unit file not writable",)
    others = set(_DEFAULT_SIDECARS) - {"pty-sessions"}
    assert {_state(supervisor, kind) for kind in others} == {ServiceState.RUNNING}


def test_a_sidecar_that_does_not_stay_up_is_listed(tmp_path: Path) -> None:
    _, _, _, result = _activate(tmp_path, healthy=True, supervised=_PtyEndsAtOnce)
    assert result.status == "active"
    assert result.degraded == ("pty-sessions: it is not running after its restart",)


class _PtyEndsAtOnce(RunningServices):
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


def _state(supervisor: RunningServices, kind: str) -> ServiceState:
    return supervisor.status(ServiceRef(sidecar_plist_label("mini", kind), 501)).state


def _installed(host_plist: Path) -> set[str]:
    return {path.stem for path in host_plist.parent.glob("*.plist")}


def test_a_first_update_installs_and_starts_every_default_sidecar(tmp_path: Path) -> None:
    _, plist, supervisor, result = _activate(tmp_path, healthy=True)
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
    doc = _OBJ.validate_json((layout.deploy_runs_dir / "rel-new.json").read_text(encoding="utf-8"))
    assert doc["removed_services"] == ["mcp-daemon", "memory-search"]


def test_a_malformed_definition_of_someone_else_is_named_and_the_rest_are_found(
    tmp_path: Path,
) -> None:
    home, agents = tmp_path / "host", tmp_path / "agents"
    agents.mkdir()
    arguments = ["/old/interpreter", f"{home}/bin/node_entry.py", "--home", str(home)]
    _ = (agents / f"{_HOST}.plist").write_bytes(
        plistlib.dumps({"Label": _HOST, "ProgramArguments": arguments})
    )
    # `plistlib` answers these with an IndexError and a LookupError.
    _ = (agents / "other.key.plist").write_bytes(b"<plist><key>Label</key></plist>")
    _ = (agents / "other.encoding.plist").write_bytes(
        b'<?xml version="1.0" encoding="no-such"?><plist/>'
    )
    found = find_installed(agents, home, uid=501)
    assert [one.service.label for one in found.hosts()] == [_HOST]
    assert [one.label for one in found.unreadable] == ["other.encoding", "other.key"]
