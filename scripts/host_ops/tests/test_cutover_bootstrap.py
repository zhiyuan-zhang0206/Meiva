from __future__ import annotations

import plistlib
import subprocess
from pathlib import Path
from typing import override

import pytest
from pydantic import TypeAdapter

from scripts.host_ops.host_deploy.cutover_bootstrap import (
    Ops,
    extract_daemon_args,
    match_sidecar,
    plan_target,
    run_cutover,
)
from scripts.host_ops.host_deploy.fleet_config import FleetHostTarget
from services.agent_runner.host_deploy.plist import sidecar_plist_label

_LEGACY_CODE = (
    "import sys,runpy;sys.path.insert(0,sys.argv[1]);runpy.run_module('m',run_name='__main__')"
)
_OBJ = TypeAdapter(dict[str, object])
_DAEMON_ARGS = ["--home", "/h", "--cdp-port", "9222", "--chrome-profile", "/p"]


class _FakeOps(Ops):
    """Reads a temp `$HOME` directly; any shell call (a mutation) fails the test."""

    def __init__(self, target: FleetHostTarget, home: Path) -> None:
        super().__init__(target)
        self.home: Path = home

    @override
    def sh(self, script: str, stdin: bytes = b"") -> tuple[int, bytes]:
        raise AssertionError(f"unexpected shell call: {script}")

    @override
    def user_home(self) -> str:
        return str(self.home)

    @override
    def read(self, path: str) -> bytes | None:
        p = Path(path)
        return p.read_bytes() if p.is_file() else None

    @override
    def ls(self, directory: str) -> list[str]:
        d = Path(directory)
        return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


def _target(tmp_path: Path) -> FleetHostTarget:
    base: dict[str, str | None] = {
        "name": "mini",
        "ssh_target": None,
        "host_home": str(tmp_path / "host"),
        "python_bin": "/opt/py/bin/python3",
        "uv_bin": "/opt/uv/bin/uv",
        "node_bin": "/opt/node/bin/node",
        "pnpm_bin": "/opt/pnpm/bin/pnpm",
        "host_label": "io.meiva.host.mini",
        "web_label": "io.meiva.web.mini",
    }
    return FleetHostTarget(**base)  # pyright: ignore[reportArgumentType]


def _write_plist(directory: Path, name: str, payload: dict[str, object]) -> bytes:
    directory.mkdir(parents=True, exist_ok=True)
    raw = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False)
    _ = (directory / name).write_bytes(raw)
    return raw


def _legacy_browser(directory: Path) -> None:
    _ = _write_plist(
        directory,
        "io.meiva.metaharness.sidecar.browser.plist",
        {
            "Label": "io.meiva.metaharness.sidecar.browser",
            "ProgramArguments": ["/old/py", "-IB", "-c", _LEGACY_CODE, "/old/src", *_DAEMON_ARGS],
            "EnvironmentVariables": {
                "HOME": "/Users/x",
                "PATH": "/usr/bin",
                "PYTHONPATH": "/Users/x/.codex/staging/src",
                "MEIVA_MACHINE_NAME": "mini",
                "MEIVA_PERMISSIONS_HELPER_ENABLED": "1",
            },
        },
    )


def _strs(value: object) -> list[str]:
    return TypeAdapter(list[str]).validate_python(value)


def _env(plist: dict[str, object]) -> dict[str, str]:
    return TypeAdapter(dict[str, str]).validate_python(plist["EnvironmentVariables"])


def _snapshot(root: Path, skip: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file() and skip not in p.parents}


def _untouchable(directory: Path) -> list[str]:
    names = [
        "io.meiva.metaharness.sidecar.otel-collector.plist",
        "io.meiva.metaharness.sidecar.lgtm-grafana.plist",
        "io.meiva.metaharness.sidecar.lgtm-prometheus.plist",
        "io.meiva.bridge.antigravity.18.plist",
    ]
    for name in names:
        _ = _write_plist(directory, name, {"Label": name.removesuffix(".plist")})
    return names


def _git_repo(path: Path) -> str:
    def git(*args: str) -> str:
        done = subprocess.run(  # noqa: S603
            ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    path.mkdir()
    _ = git("init", "-q")
    _ = (path / "a.txt").write_text("x", encoding="utf-8")
    _ = git("add", "a.txt")
    _ = git("commit", "-qm", "init")
    return git("rev-parse", "HEAD")


def test_extract_daemon_args_all_forms() -> None:
    assert extract_daemon_args(["/py", "-IB", "-c", _LEGACY_CODE, "/src", *_DAEMON_ARGS]) == (
        _DAEMON_ARGS
    )
    assert extract_daemon_args(["/py", "/e.py", "--home", "/h", "--module", "m", "--", "--x"]) == [
        "--x"
    ]
    assert extract_daemon_args(["/py", "-m", "mod", "--a", "1"]) == ["--a", "1"]


def test_match_sidecar_is_exact() -> None:
    assert match_sidecar("io.meiva.metaharness.sidecar.browser.plist", "mini") == ("browser", True)
    assert match_sidecar("io.meiva.host.mini.sidecar.pty-sessions.plist", "mini") == (
        "pty-sessions",
        False,
    )
    for name in (
        "io.meiva.metaharness.sidecar.otel-collector.plist",
        "io.meiva.metaharness.sidecar.lgtm-grafana.plist",
        "io.meiva.bridge.antigravity.18.plist",
        "io.meiva.host.other.sidecar.browser.plist",
    ):
        assert match_sidecar(name, "mini") is None


def test_legacy_sidecar_is_migrated_with_env_preserved(tmp_path: Path) -> None:
    agents = tmp_path / "Library" / "LaunchAgents"
    _legacy_browser(agents)
    untouchable = _untouchable(agents)
    target = _target(tmp_path)
    plan = plan_target(_FakeOps(target, tmp_path), target)
    assert [c.kind for c in plan.sidecars] == ["browser"]
    side = plan.sidecars[0]
    assert side.new_label == "io.meiva.host.mini.sidecar.browser"
    assert side.retire == ("io.meiva.metaharness.sidecar.browser.plist",)
    assert list(side.daemon_args) == _DAEMON_ARGS
    new = _OBJ.validate_python(plistlib.loads(side.rendered))
    assert _strs(new["ProgramArguments"])[-6:] == _DAEMON_ARGS
    env = _env(new)
    assert env["MEIVA_MACHINE_NAME"] == "mini"
    assert env["MEIVA_PERMISSIONS_HELPER_ENABLED"] == "1"
    assert env["MEIVA_CONFIG_FETCH"] == "skip"
    assert env["PATH"] == target.extra_path
    assert ".codex/staging" not in env["PYTHONPATH"]
    assert all((agents / name).is_file() for name in untouchable)
    assert plan.report()["sidecars"] != []


def test_rerun_on_migrated_plist_is_idempotent(tmp_path: Path) -> None:
    agents = tmp_path / "Library" / "LaunchAgents"
    _legacy_browser(agents)
    target = _target(tmp_path)
    first = plan_target(_FakeOps(target, tmp_path), target).sidecars[0]
    _ = (agents / "io.meiva.host.mini.sidecar.browser.plist").write_bytes(first.rendered)
    (agents / "io.meiva.metaharness.sidecar.browser.plist").unlink()
    second = plan_target(_FakeOps(target, tmp_path), target).sidecars[0]
    assert not second.changed
    assert second.retire == ()
    assert second.rendered == first.rendered
    assert second.daemon_args == first.daemon_args


def test_web_working_directory_and_host_check(tmp_path: Path) -> None:
    agents = tmp_path / "Library" / "LaunchAgents"
    target = _target(tmp_path)
    web_payload: dict[str, object] = {
        "Label": "io.meiva.web.mini",
        "ProgramArguments": ["/py", "/e.py", "--flag"],
        "WorkingDirectory": f"{target.host_home}/web",
        "EnvironmentVariables": {"KEEP": "1"},
    }
    _ = _write_plist(agents, "io.meiva.web.mini.plist", web_payload)
    _ = _write_plist(
        agents,
        "io.meiva.host.mini.plist",
        {"Label": "io.meiva.host.mini", "EnvironmentVariables": {"CLAUDE_CODE_OAUTH_TOKEN": "t"}},
    )
    plan = plan_target(_FakeOps(target, tmp_path), target)
    assert plan.web_rendered is not None
    web = _OBJ.validate_python(plistlib.loads(plan.web_rendered))
    assert web["WorkingDirectory"] == target.host_home
    assert web["ProgramArguments"] == ["/py", "/e.py", "--flag"]
    assert web["EnvironmentVariables"] == {"KEEP": "1"}
    assert plan.host_clean is True


def test_dry_run_reports_full_plan_without_mutation(tmp_path: Path) -> None:
    agents = tmp_path / "Library" / "LaunchAgents"
    _legacy_browser(agents)
    _ = _untouchable(agents)
    repo = tmp_path / "repo"
    sha = _git_repo(repo)
    target = _target(tmp_path)
    before = _snapshot(tmp_path, repo)
    report = run_cutover(
        [target], repo, "HEAD", apply=False, ops_factory=lambda t, _cfg: _FakeOps(t, tmp_path)
    )
    after = _snapshot(tmp_path, repo)
    assert before == after
    assert report["mode"] == "dry-run"
    assert report["sha"] == sha
    assert report["release_id"] == f"rel-{sha[:10]}"
    row = TypeAdapter(list[dict[str, object]]).validate_python(report["targets"])[0]
    assert "apply" not in row
    sidecars = TypeAdapter(list[dict[str, object]]).validate_python(row["sidecars"])
    assert sidecars[0]["kind"] == "browser"
    assert not (Path(target.host_home)).exists()


def test_unknown_kind_is_rejected_by_label_guard() -> None:
    with pytest.raises(ValueError, match="Unknown sidecar kind"):
        _ = sidecar_plist_label("mini", "otel-collector")
