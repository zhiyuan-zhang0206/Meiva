from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from services.agent_runner.host_deploy.contracts import (
    ActivateSpec,
    HostLayout,
    deploy_decision_path,
)
from services.agent_runner.host_deploy.fs_ops import atomic_symlink
from services.agent_runner.host_deploy.node_deploy import host_plist_path
from services.agent_runner.host_deploy.plist import deploy_plist_label
from services.agent_runner.host_deploy.updater import run_transient_update

_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)
_OLD, _NEW = "1" * 40, "2" * 40
_HOST = "io.meiva.host.mini"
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

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.pids: dict[str, int | None] = {f"gui/501/{_HOST}": 100}

    def __call__(
        self, args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        self.calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            pid = self.pids.get(args[2])
            return (0, f"\tstate = running\n\tpid = {pid}\n") if pid else (1, "")
        if args[:2] == ["launchctl", "bootout"]:
            self.pids[args[2]] = None
        elif args[:2] == ["launchctl", "bootstrap"]:
            self.pids[f"gui/501/{Path(args[3]).stem}"] = 200
        elif args[0] == "kill":
            return 1, ""
        return 0, ""


def _activate(
    tmp_path: Path,
    *,
    healthy: bool,
    commit_timeout_s: float | None = None,
    decision: str | None = None,
    pruned: list[str] | None = None,
) -> tuple[HostLayout, Path, _Launchd, str]:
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
    if decision is not None:
        _ = deploy_decision_path(layout, "rel-new").write_text(decision, encoding="utf-8")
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
        backup_host_db=False,
        force=True,
        darwin=False,
        commit_timeout_s=commit_timeout_s,
    )
    launchd, mono = _Launchd(), [0.0]

    def prune(spec: ActivateSpec, _layout: HostLayout) -> dict[str, list[str]]:
        if pruned is not None:
            pruned.append(spec.release_id)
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


def test_a_fleet_commit_keeps_the_release_and_only_then_prunes(tmp_path: Path) -> None:
    pruned: list[str] = []
    layout, _, _, status = _activate(
        tmp_path, healthy=True, commit_timeout_s=60.0, decision="commit", pruned=pruned
    )
    assert status == "active" and pruned == ["rel-new"]
    assert layout.current_link.resolve() == (layout.releases_dir / "rel-new").resolve()
    assert not deploy_decision_path(layout, "rel-new").exists()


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
