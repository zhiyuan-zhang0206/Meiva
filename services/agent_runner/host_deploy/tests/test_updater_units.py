from __future__ import annotations

import argparse
import plistlib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest
from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from services.agent_runner.host_deploy.contracts import (
    ActivateSpec,
    HostLayout,
    deploy_decision_path,
)
from services.agent_runner.host_deploy.fs_ops import atomic_symlink
from services.agent_runner.host_deploy.node_deploy import host_plist_path
from services.agent_runner.host_deploy.plist import deploy_plist_label, render_unit_plist
from services.agent_runner.host_deploy.updater import run_transient_update

_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
_OLD, _NEW = "1" * 40, "2" * 40
_HOST = "io.meiva.host.mini"
_BRIDGES = ("io.meiva.bridge.antigravity.18", "io.meiva.bridge.antigravity.27")
_BridgeStartup = Literal[
    "running", "old-release", "old-pid", "import-error", "app-exit", "app-restart", "print-error"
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

    def __init__(
        self,
        layout: HostLayout,
        bridge_startup: _BridgeStartup | None,
        *,
        legacy_release: str | None,
    ) -> None:
        self.layout = layout
        self.bridge_startup = bridge_startup
        self.calls: list[list[str]] = []
        self.pids: dict[str, int | None] = {f"gui/501/{_HOST}": 100}
        self.bridge_releases: dict[int, Path] = {}
        self.legacy_release = legacy_release
        self.parser_exits: list[str] = []
        self.print_failures = 0
        self.fail_next_print = False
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
            if self.fail_next_print:
                self.fail_next_print = False
                self.print_failures += 1
                return 1, "Transient launchctl failure"
            pid = self.pids.get(args[2])
            return (0, f"\tstate = running\n\tpid = {pid}\n") if pid else (0, "state = not running")
        if args[:2] == ["launchctl", "bootout"]:
            self.pids[args[2]] = None
        elif args[:2] == ["launchctl", "bootstrap"]:
            target = f"gui/501/{Path(args[3]).stem}"
            if target in self.initial_bridge_pids:
                self.start_bridge(target)
                if self.layout.current_link.resolve().name == self.legacy_release:
                    self.parse_legacy_bridge(target, Path(args[3]))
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

    def parse_legacy_bridge(self, target: str, plist: Path) -> None:
        payload = TypeAdapter(dict[str, object]).validate_python(
            object_of(plistlib.loads, plist.read_bytes())
        )
        argv = TypeAdapter(list[str]).validate_python(payload["ProgramArguments"])
        parser = argparse.ArgumentParser(add_help=False)
        for flag in ("mcp-url", "token-file", "agent-uuid", "session-id", "state-dir"):
            _ = parser.add_argument(f"--{flag}")
        _, unknown = parser.parse_known_args(argv[argv.index("--") + 1 :])
        assert unknown[::2] == ["--binding-id", "--pairing-file"]
        self.parser_exits.append(target)
        self.pids[target] = None

    def import_bridge(self, cwd: Path | None) -> tuple[int, str]:
        if cwd != self.layout.releases_dir / "rel-new":
            return 0, ""
        if self.bridge_startup == "import-error":
            return 1, "ImportError: bridge dependency is missing"
        if self.bridge_startup == "print-error":
            self.fail_next_print = True
        if self.bridge_startup in ("app-exit", "app-restart"):
            for target in self.initial_bridge_pids:
                pid = self.pids[target]
                if pid is not None and self.bridge_releases.get(pid) == cwd:
                    if self.bridge_startup == "app-restart":
                        self.start_bridge(target)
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
    commit_timeout_s: float | None = None,
    decision: str | None = None,
    pruned: list[str] | None = None,
    bridge_startup: _BridgeStartup | None = None,
    legacy_release: str | None = None,
    committed_rollback: bool = False,
    manual_rollback: bool = False,
) -> tuple[HostLayout, Path, _Launchd, str]:
    home, user_home = tmp_path / "host", tmp_path / "user"
    agents = user_home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    layout = HostLayout(home)
    _ = _release(layout, "rel-old", _OLD)
    _ = _release(layout, "rel-new", _NEW)
    restoring = committed_rollback or manual_rollback
    prior, target = ("rel-new", "rel-old") if restoring else ("rel-old", "rel-new")
    atomic_symlink(layout.current_link, layout.releases_dir / prior)
    if restoring:
        atomic_symlink(layout.previous_link, layout.releases_dir / target)
    layout.bin_dir.mkdir(parents=True)
    _ = (layout.bin_dir / "node_entry.py").write_text("# installed\n", encoding="utf-8")
    _ = (agents / f"{_HOST}.plist").write_bytes(b"<old plist/>")
    layout.deploy_runs_dir.mkdir(parents=True)
    _ = host_plist_path(layout, target).write_bytes(b"<derived plist/>")
    if decision is not None:
        _ = deploy_decision_path(layout, "rel-new").write_text(decision, encoding="utf-8")
    config = home / "host.json"
    _ = config.write_text('{"node":"mini","agents":[]}', encoding="utf-8")
    label = deploy_plist_label("mini", target)
    spec = ActivateSpec(
        release_id=target,
        commit_sha=_OLD if restoring else _NEW,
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
        backup_host_db=False,
        force=True,
        darwin=False,
        commit_timeout_s=commit_timeout_s,
        rollback_from=prior if committed_rollback else None,
        manual_rollback=manual_rollback,
    )
    if bridge_startup is not None:
        for bridge in _BRIDGES:
            _ = (agents / f"{bridge}.plist").write_bytes(
                render_unit_plist(
                    label=bridge,
                    program_arguments=[
                        "/toolchain/bin/interpreter",
                        str(layout.node_entry_script),
                        "--home",
                        str(home),
                        "--module",
                        "services.external_bridge",
                        "--",
                        "--mcp-url",
                        "https://fixture.example/mcp",
                        "--token-file",
                        str(home / "token"),
                        "--agent-uuid",
                        "fixture-agent",
                        "--binding-id",
                        "fixture-binding",
                        "--pairing-file",
                        str(home / "pairing"),
                        "--session-id",
                        "fixture-session",
                        "--state-dir",
                        str(home / "bridge"),
                    ],
                    working_directory=home,
                    stdout_path=home / "bridge.log",
                    stderr_path=home / "bridge.err",
                    environment={},
                    allowed_roots=(home,),
                )
            )
    launchd, mono = _Launchd(layout, bridge_startup, legacy_release=legacy_release), [0.0]

    def prune(release_id: str, _keep: int, _layout: HostLayout) -> dict[str, list[str]]:
        if pruned is not None:
            pruned.append(release_id)
        return {}

    result = run_transient_update(
        spec,
        clock=lambda: _NOW,
        monotonic=lambda: mono[0],
        sleep=lambda s: mono.__setitem__(0, mono[0] + s),
        run_subprocess=launchd,
        probe_health=lambda _u, _t: (True, _NEW if healthy and not restoring else _OLD),
        probe_url=lambda _u, _t: True,
        prune=prune,
    )
    return layout, agents / f"{_HOST}.plist", launchd, result.status


def _bootstraps(launchd: _Launchd) -> list[list[str]]:
    return [c for c in launchd.calls if c[:2] == ["launchctl", "bootstrap"]]


def test_activation_installs_the_derived_host_plist_and_entrypoints_and_reloads_the_host(
    tmp_path: Path,
) -> None:
    layout, plist, launchd, status = _activate(tmp_path, healthy=True)
    assert status == "active"
    # The host is reloaded from its plist file, never restarted by a signal with cached arguments.
    assert ["launchctl", "bootout", f"gui/501/{_HOST}"] in launchd.calls
    assert _bootstraps(launchd) == [["launchctl", "bootstrap", "gui/501", str(plist)]]
    assert not [c for c in launchd.calls if c[:3] == ["launchctl", "kill", "SIGTERM"]]
    assert plist.read_bytes() == b"<derived plist/>"
    assert (layout.bin_dir / "node_entry.py").read_text(encoding="utf-8") == "# rel-new\n"
    assert (layout.bin_dir / "web_entry.py").is_file()


def test_rollback_restores_the_host_plist_and_entrypoints_and_reloads_the_host(
    tmp_path: Path,
) -> None:
    layout, plist, launchd, status = _activate(tmp_path, healthy=False)
    assert status == "rolled_back"
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-old").resolve()
    assert plist.read_bytes() == b"<old plist/>"
    assert (layout.bin_dir / "node_entry.py").read_text(encoding="utf-8") == "# installed\n"
    assert not (layout.bin_dir / "web_entry.py").exists()
    assert len(_bootstraps(launchd)) == 2


def test_a_fleet_commit_preserves_the_old_release_until_the_controller_orders_prune(
    tmp_path: Path,
) -> None:
    pruned: list[str] = []
    layout, _, _, status = _activate(
        tmp_path, healthy=True, commit_timeout_s=60.0, decision="commit", pruned=pruned
    )
    assert status == "active" and pruned == []
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-new").resolve()
    assert not deploy_decision_path(layout, "rel-new").exists()
    assert (layout.releases_dir / "rel-old").is_dir()


def test_a_fleet_rollback_flips_a_healthy_host_back(tmp_path: Path) -> None:
    pruned: list[str] = []
    layout, plist, _, status = _activate(
        tmp_path, healthy=True, commit_timeout_s=60.0, decision="rollback", pruned=pruned
    )
    assert status == "rolled_back" and pruned == []
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-old").resolve()
    assert plist.read_bytes() == b"<old plist/>"


def test_no_commit_within_the_timeout_flips_the_host_back_on_its_own(tmp_path: Path) -> None:
    layout, _, _, status = _activate(tmp_path, healthy=True, commit_timeout_s=5.0)
    assert status == "rolled_back"
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-old").resolve()


def test_bridge_startup_precedes_fleet_commit(tmp_path: Path) -> None:
    pruned: list[str] = []
    layout, _, launchd, status = _activate(
        tmp_path,
        healthy=True,
        bridge_startup="running",
        pruned=pruned,
        commit_timeout_s=60.0,
        decision="commit",
    )
    assert status == "active" and pruned == []
    for label in _BRIDGES:
        assert sum(Path(call[3]).stem == label for call in _bootstraps(launchd)) == 1
    assert set(launchd.bridge_releases.values()) == {layout.releases_dir / "rel-new"}


@pytest.mark.parametrize(
    "bridge_startup", ["old-release", "old-pid", "import-error", "app-exit", "app-restart"]
)
def test_bridge_startup_failure_rolls_back_all_bridge_jobs_without_pruning(
    tmp_path: Path, bridge_startup: _BridgeStartup
) -> None:
    pruned: list[str] = []
    layout, _, launchd, status = _activate(
        tmp_path,
        healthy=True,
        bridge_startup=bridge_startup,
        pruned=pruned,
    )
    assert status == "rolled_back" and pruned == []
    assert layout.current_link.resolve() == layout.releases_dir / "rel-old"
    for label in _BRIDGES:
        pid = launchd.pids[f"gui/501/{label}"]
        assert pid is not None
        assert launchd.bridge_releases[pid] == layout.releases_dir / "rel-old"


def test_fleet_rollback_reloads_the_bridge_jobs_that_passed_on_the_target(tmp_path: Path) -> None:
    pruned: list[str] = []
    layout, _, launchd, status = _activate(
        tmp_path,
        healthy=True,
        bridge_startup="running",
        pruned=pruned,
        commit_timeout_s=60.0,
        decision="rollback",
    )
    assert status == "rolled_back" and pruned == []
    for label in _BRIDGES:
        assert sum(Path(call[3]).stem == label for call in _bootstraps(launchd)) == 2
        pid = launchd.pids[f"gui/501/{label}"]
        assert pid is not None
        assert launchd.bridge_releases[pid] == layout.releases_dir / "rel-old"


def test_forward_activation_rejects_a_bridge_with_incompatible_arguments(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    layout, _, launchd, status = _activate(
        tmp_path, healthy=True, bridge_startup="running", legacy_release="rel-new"
    )
    assert status == "rolled_back"
    assert layout.current_link.resolve() == layout.releases_dir / "rel-old"
    assert "Activation of rel-new failed: bridge" in caplog.text
    assert "Restore the previous bridge plist" not in caplog.text
    assert launchd.parser_exits == [f"gui/501/{_BRIDGES[0]}"]


@pytest.mark.parametrize("mode", ["pre-commit", "committed", "manual"])
def test_paired_plist_rejected_by_legacy_parser_does_not_block_host_rollback(
    tmp_path: Path, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    layout, _, launchd, status = _activate(
        tmp_path,
        healthy=True,
        bridge_startup="running",
        legacy_release="rel-old",
        commit_timeout_s=60.0 if mode == "pre-commit" else None,
        decision="rollback" if mode == "pre-commit" else None,
        committed_rollback=mode == "committed",
        manual_rollback=mode == "manual",
    )
    assert status == ("active" if mode == "manual" else "rolled_back")
    assert layout.current_link.resolve() == layout.releases_dir / "rel-old"
    assert launchd.parser_exits == [f"gui/501/{label}" for label in _BRIDGES]
    for label in _BRIDGES:
        assert launchd.pids[f"gui/501/{label}"] is None
        assert f"launchctl bootout gui/501/{label}" in caplog.text
    assert "launchctl bootstrap gui/501" in caplog.text


def test_bridge_acceptance_retries_a_failed_pid_sample(tmp_path: Path) -> None:
    _, _, launchd, status = _activate(tmp_path, healthy=True, bridge_startup="print-error")
    assert status == "active"
    assert launchd.print_failures == len(_BRIDGES)
