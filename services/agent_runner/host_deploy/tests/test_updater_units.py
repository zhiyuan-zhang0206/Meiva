from __future__ import annotations

import json
import logging
import plistlib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest

from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from services.agent_runner.host_deploy.contracts import (
    ActivateSpec,
    DeployResult,
    HostLayout,
)
from services.agent_runner.host_deploy.fs_ops import atomic_symlink
from services.agent_runner.host_deploy.node_deploy import host_plist_path
from services.agent_runner.host_deploy.plist import deploy_plist_label
from services.agent_runner.host_deploy.updater import (
    load_activate_spec,
    run_transient_update,
    write_activate_spec,
)

_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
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
_ENTRY_SOURCE = Path("scripts") / "host_ops" / "host_deploy"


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


class _Launchd:
    """A fake launchctl: one running pid per label; bootout stops it, bootstrap starts it."""

    def __init__(self, layout: HostLayout, bridge_startup: _BridgeStartup | None) -> None:
        self.layout = layout
        self.bridge_startup = bridge_startup
        self.calls: list[list[str]] = []
        self.pids: dict[str, int | None] = {f"gui/501/{_HOST}": 100}
        self.bridge_releases: dict[int, Path] = {}
        self.next_print: tuple[int, str] | None = None
        self.unknown_prints = 0
        self.inconclusive_samples = 0
        self.initial_bridge_pids = {
            f"gui/501/{label}": index for index, label in enumerate(_BRIDGES, start=101)
        }
        if bridge_startup is not None:
            self.pids.update(self.initial_bridge_pids)

    def __call__(
        self, args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        self.calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            if self.unknown_prints:
                self.unknown_prints -= 1
                self.inconclusive_samples += 1
                return 1, "Transient launchctl failure"
            if self.next_print is not None:
                sample, self.next_print = self.next_print, None
                self.inconclusive_samples += 1
                return sample
            if args[2] not in self.pids:
                return 113, "Could not find service"
            pid = self.pids[args[2]]
            return (0, f"\tstate = running\n\tpid = {pid}\n") if pid else (0, "state = not running")
        if args[:2] == ["launchctl", "bootout"]:
            self.pids[args[2]] = None
        elif args[:2] == ["launchctl", "bootstrap"]:
            target = f"gui/501/{Path(args[3]).stem}"
            if target in self.initial_bridge_pids:
                self.start_bridge(target)
            else:
                self.pids[target] = 200
        elif args[0] == "kill":
            return 1, ""
        elif args[0] == "/bin/ps":
            release = self.bridge_releases[int(args[3])]
            return (
                0,
                f"{release}/.venv/bin/python -m services.external_bridge --provider antigravity",
            )
        elif args[-1] == "import services.external_bridge.__main__":
            return self.import_bridge(cwd)
        return 0, ""

    def import_bridge(self, cwd: Path | None) -> tuple[int, str]:
        if cwd != self.layout.releases_dir / "rel-new":
            return 0, ""
        if self.bridge_startup == "import-error":
            return 1, "ImportError: bridge dependency is missing"
        if self.bridge_startup == "print-error":
            self.next_print = (1, "Transient launchctl failure")
        if self.bridge_startup == "print-incomplete":
            self.next_print = (0, "state = running")
        if self.bridge_startup == "print-error-all":
            self.unknown_prints = 3
        if self.bridge_startup in ("app-exit", "app-disappears", "app-restart"):
            for target in self.initial_bridge_pids:
                pid = self.pids[target]
                if pid is not None and self.bridge_releases.get(pid) == cwd:
                    if self.bridge_startup == "app-restart":
                        self.start_bridge(target)
                    elif self.bridge_startup == "app-disappears":
                        del self.pids[target]
                    else:
                        self.pids[target] = None
        return 0, ""

    def start_bridge(self, target: str) -> None:
        release = self.layout.current_link.resolve()
        pid = 200 + len(self.calls)
        if release.name == "rel-new":
            if self.bridge_startup == "old-release":
                release = self.layout.releases_dir / "rel-old"
            if self.bridge_startup == "old-pid":
                pid = self.initial_bridge_pids[target]
        self.pids[target] = pid
        self.bridge_releases[pid] = release


def _activate(
    tmp_path: Path,
    *,
    healthy: bool,
    pruned: list[str] | None = None,
    bridge_startup: _BridgeStartup | None = None,
) -> tuple[HostLayout, Path, _Launchd, DeployResult]:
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
    _ = host_plist_path(layout, "rel-new").write_bytes(b"<derived plist/>")
    config = home / "host.json"
    _ = config.write_text('{"node":"mini","agents":[]}', encoding="utf-8")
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
                            "services.external_bridge",
                            "--",
                            "--provider",
                            "antigravity",
                        ],
                    }
                )
            )
    launchd, mono = _Launchd(layout, bridge_startup), [0.0]

    def prune(_keep: int, prune_layout: HostLayout) -> dict[str, list[str]]:
        if pruned is not None:
            pruned.append(prune_layout.current_link.resolve().name)
        return {}

    result = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=lambda: mono[0],
        sleep=lambda s: mono.__setitem__(0, mono[0] + s),
        run_subprocess=launchd,
        probe_health=lambda _u, _t: (True, _NEW if healthy else _OLD),
        probe_url=lambda _u, _t: True,
        prune=prune,
    )
    return layout, agents / f"{_HOST}.plist", launchd, result


def _bootstraps(launchd: _Launchd) -> list[list[str]]:
    return [c for c in launchd.calls if c[:2] == ["launchctl", "bootstrap"]]


def test_activation_installs_the_derived_host_plist_and_entrypoints_and_reloads_the_host(
    tmp_path: Path,
) -> None:
    layout, plist, launchd, result = _activate(tmp_path, healthy=True)
    assert result.status == "active"
    # The host is reloaded from its plist file, never restarted by a signal with cached arguments.
    assert ["launchctl", "bootout", f"gui/501/{_HOST}"] in launchd.calls
    assert _bootstraps(launchd) == [["launchctl", "bootstrap", "gui/501", str(plist)]]
    assert not [c for c in launchd.calls if c[:3] == ["launchctl", "kill", "SIGTERM"]]
    assert plist.read_bytes() == b"<derived plist/>"
    assert (layout.bin_dir / "node_entry.py").read_text(encoding="utf-8") == "# rel-new\n"
    assert (layout.bin_dir / "web_entry.py").is_file()


def test_a_failed_host_health_check_stops_where_it_is(tmp_path: Path) -> None:
    pruned: list[str] = []
    layout, plist, launchd, result = _activate(tmp_path, healthy=False, pruned=pruned)
    assert result.status == "failed" and pruned == []
    # Nothing is restored: the pointers, the plist and the entrypoints keep the new release.
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-new").resolve()
    assert layout.previous_link.resolve() == (layout.releases_dir / "rel-old").resolve()
    assert plist.read_bytes() == b"<derived plist/>"
    assert (layout.bin_dir / "node_entry.py").read_text(encoding="utf-8") == "# rel-new\n"
    assert len(_bootstraps(launchd)) == 1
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
    layout, _, launchd, result = _activate(tmp_path, healthy=True, bridge_startup="running")
    assert result.status == "active"
    for label in _BRIDGES:
        assert sum(Path(call[3]).stem == label for call in _bootstraps(launchd)) == 1
    assert set(launchd.bridge_releases.values()) == {layout.releases_dir / "rel-new"}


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
    _, _, launchd, result = _activate(tmp_path, healthy=True, bridge_startup=bridge_startup)
    assert result.status == "active"
    assert launchd.inconclusive_samples == len(_BRIDGES)


def test_bridge_acceptance_logs_when_every_pid_recheck_sample_is_unknown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        _, _, launchd, result = _activate(tmp_path, healthy=True, bridge_startup="print-error-all")
    assert result.status == "active"
    assert launchd.inconclusive_samples == 3 * len(_BRIDGES)
    for label in _BRIDGES:
        assert f"Could not recheck the startup PID of bridge {label}" in caplog.messages
