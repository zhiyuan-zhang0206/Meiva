from __future__ import annotations

import json
import plistlib
from collections.abc import Sequence
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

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
_BRIDGE = "io.meiva.bridge.antigravity.18"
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


def _activate(
    tmp_path: Path,
    *,
    healthy: bool,
    pruned: list[str] | None = None,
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
    bridge = ServiceRef(_BRIDGE, 501)
    _ = (agents / f"{_BRIDGE}.plist").write_bytes(b"<independent bridge definition/>")
    supervisor = FakeProcessSupervisor(
        initial={
            ServiceRef(_HOST, 501): ProcessStatus(ServiceState.RUNNING, 100),
            bridge: ProcessStatus(ServiceState.RUNNING, 101),
        }
    )
    mono = [0.0]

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


def test_activation_leaves_independent_bridge_running(tmp_path: Path) -> None:
    _, host_plist, supervisor, result = _activate(tmp_path, healthy=True)
    bridge = ServiceRef(_BRIDGE, 501)
    assert result.status == "active"
    assert supervisor.status(bridge).pid == 101
    assert not _reloads(supervisor, _BRIDGE)
    assert (
        host_plist.with_name(f"{_BRIDGE}.plist").read_bytes() == b"<independent bridge definition/>"
    )
