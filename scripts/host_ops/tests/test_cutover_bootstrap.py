from __future__ import annotations

import dataclasses
import json
import os
import plistlib
import shlex
import stat
import subprocess
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from scripts.host_ops.host_deploy.cluster_token import (
    MANAGED_BIRTHS,
    TOKEN_FILE_NAME,
    choose_cluster_token,
    plan_config_files,
    plan_host_config,
    read_held_token,
)
from scripts.host_ops.host_deploy.cutover_bootstrap import (
    Ops,
    ShellRunner,
    apply_target,
    cutover_script,
    extract_daemon_args,
    match_sidecar,
    plan_target,
    run_cutover,
)
from scripts.host_ops.host_deploy.fleet_config import FleetHostTarget
from scripts.host_ops.host_deploy.owner_only import write_private
from services.agent_runner.agent_host.invocation.host_runtime.host_json import host_json_document
from services.agent_runner.host_deploy.plist import sidecar_plist_label

_LEGACY_CODE = (
    "import sys,runpy;sys.path.insert(0,sys.argv[1]);runpy.run_module('m',run_name='__main__')"
)
_OBJ = TypeAdapter(dict[str, object])
_DAEMON_ARGS = ["--home", "/h", "--cdp-port", "9222", "--chrome-profile", "/p"]


def _fake_ops(target: FleetHostTarget, home: Path) -> Ops:
    """Serves reads from a temp `$HOME`; any other shell call (a mutation) fails the test."""

    def runner(script: str, _stdin: bytes) -> tuple[int, bytes]:
        if "getpwuid" in script:
            return 0, str(home).encode()
        words = shlex.split(script)
        if words[:2] == ["ls", "-1"]:
            d = Path(words[2])
            names = sorted(p.name for p in d.iterdir()) if d.is_dir() else []
            return 0, "\n".join(names).encode()
        if words[:1] == ["cat"] and len(words) == 2:
            p = Path(words[1])
            return (0, p.read_bytes()) if p.is_file() else (1, b"")
        if words[:2] == ["launchctl", "print"]:
            return 1, b""
        raise AssertionError(f"unexpected shell call: {script}")

    return Ops(target, runner=runner)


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
                "MEIVA_CONFIG_FETCH": "skip",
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
        "io.meiva.metaharness.sidecar.unknown-kind.plist",
        "io.meiva.bridge.antigravity.18.plist",
        "io.meiva.host.other.sidecar.browser.plist",
    ):
        assert match_sidecar(name, "mini") is None
    assert match_sidecar("io.meiva.metaharness.sidecar.otel-collector.plist", "mini") == (
        "otel-collector",
        True,
    )


def test_legacy_sidecar_is_migrated_with_env_preserved(tmp_path: Path) -> None:
    agents = tmp_path / "Library" / "LaunchAgents"
    _legacy_browser(agents)
    untouchable = _untouchable(agents)
    target = _target(tmp_path)
    plan = plan_target(_fake_ops(target, tmp_path), target)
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
    assert "MEIVA_CONFIG_FETCH" not in env
    assert env["PATH"] == target.extra_path
    assert ".codex/staging" not in env["PYTHONPATH"]
    assert all((agents / name).is_file() for name in untouchable)
    assert plan.report()["sidecars"] != []


def test_rerun_on_migrated_plist_is_idempotent(tmp_path: Path) -> None:
    agents = tmp_path / "Library" / "LaunchAgents"
    _legacy_browser(agents)
    target = _target(tmp_path)
    first = plan_target(_fake_ops(target, tmp_path), target).sidecars[0]
    _ = (agents / "io.meiva.host.mini.sidecar.browser.plist").write_bytes(first.rendered)
    (agents / "io.meiva.metaharness.sidecar.browser.plist").unlink()
    second = plan_target(_fake_ops(target, tmp_path), target).sidecars[0]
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
    home = target.host_home
    entry = [f"{home}/bin/node_entry.py", "--home", home, "--config", f"{home}/host.json"]
    _ = _write_plist(
        agents,
        "io.meiva.host.mini.plist",
        {
            "Label": "io.meiva.host.mini",
            "ProgramArguments": [target.python_bin, *entry],
            "EnvironmentVariables": {"CLAUDE_CODE_OAUTH_TOKEN": "t"},
        },
    )
    plan = plan_target(_fake_ops(target, tmp_path), target)
    assert plan.web_rendered is not None
    web = _OBJ.validate_python(plistlib.loads(plan.web_rendered))
    assert web["WorkingDirectory"] == target.host_home
    assert web["ProgramArguments"] == ["/py", "/e.py", "--flag"]
    assert web["EnvironmentVariables"] == {"KEEP": "1"}
    assert plan.host.error is None and plan.host.rendered is not None
    assert _env(_OBJ.validate_python(plistlib.loads(plan.host.rendered)))["CLAUDE_CODE_OAUTH_TOKEN"]


def test_dry_run_reports_full_plan_without_mutation(tmp_path: Path) -> None:
    agents = tmp_path / "Library" / "LaunchAgents"
    _legacy_browser(agents)
    _ = _untouchable(agents)
    repo = tmp_path / "repo"
    sha = _git_repo(repo)
    target = _target(tmp_path)
    before = _snapshot(tmp_path, repo)
    report = run_cutover(
        [target], repo, "HEAD", apply=False, ops_factory=lambda t, _cfg: _fake_ops(t, tmp_path)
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
        _ = sidecar_plist_label("mini", "bogus-kind")


def _seed_release_tree(home: Path) -> Path:
    for rel in ("rel-old", "rel-prev"):
        (home / "releases" / rel).mkdir(parents=True)
    staged_python = home / "releases" / "rel-new" / ".venv" / "bin" / "python"
    staged_python.parent.mkdir(parents=True)
    log = shlex.quote(str(home / "staged-python.args"))
    _ = staged_python.write_text(
        f'#!/bin/sh\necho "$@" >> {log}\n[ -f {log}.fail ] && exit 1\nexit 0\n'
    )
    staged_python.chmod(0o755)
    (home / "current").symlink_to("releases/rel-old")
    (home / "previous").symlink_to("releases/rel-prev")
    (home / "bin").mkdir()
    stage = home / "state" / "deploy-staging" / "cutover-rel-new"
    (stage / "plists").mkdir(parents=True)
    for entry in ("node_entry.py", "web_entry.py"):
        _ = (home / "bin" / entry).write_text("old", encoding="utf-8")
        _ = (stage / entry).write_text("new", encoding="utf-8")
    return stage


def _fake_tools(tmp_path: Path, *, healthy_sha: str | None = None) -> tuple[Path, Path]:
    fake = tmp_path / "fakebin"
    fake.mkdir()
    log = tmp_path / "launchctl.log"
    _ = (fake / "launchctl").write_text(
        f'#!/bin/sh\necho "$@" >> {shlex.quote(str(log))}\n[ "$1" = print ] && exit 1\nexit 0\n'
    )
    curl = "exit 22"
    if healthy_sha is not None:
        # Mirrors real curl: `-w %{http_code}` prints the status, healthz prints the commit.
        curl = (
            'case "$*" in *"%{http_code}"*) printf 200;; '
            f'*8280/healthz*) echo \'{{"ok":true,"sha":"{healthy_sha}"}}\';; esac'
        )
    _ = (fake / "curl").write_text(f"#!/bin/sh\n{curl}\n")
    for tool in fake.iterdir():
        tool.chmod(0o755)
    return fake, log


def _assert_services_restored(calls: str) -> None:
    lines = calls.rstrip().splitlines()
    assert any(line.startswith("bootout gui/") for line in lines)
    assert any(
        "bootstrap" in line and "metaharness.sidecar.browser.plist" in line for line in lines
    )
    assert lines[-1].startswith("kickstart gui/")
    assert lines[-1].endswith("io.meiva.host.mini")


@pytest.mark.requires_host("darwin")
def test_failed_healthz_rolls_back_entrypoints_plists_and_services(tmp_path: Path) -> None:
    agents = tmp_path / "Library" / "LaunchAgents"
    _legacy_browser(agents)
    web_old = _write_plist(
        agents,
        "io.meiva.web.mini.plist",
        {"Label": "io.meiva.web.mini", "WorkingDirectory": str(tmp_path / "host" / "web")},
    )
    legacy_old = (agents / "io.meiva.metaharness.sidecar.browser.plist").read_bytes()
    target = dataclasses.replace(_target(tmp_path), health_timeout_s=2.0)
    plan = plan_target(_fake_ops(target, tmp_path), target)
    home = Path(target.host_home)
    stage = _seed_release_tree(home)
    installs = [f"{c.new_label}.plist" for c in plan.sidecars]
    _ = (stage / "plists" / installs[0]).write_bytes(plan.sidecars[0].rendered)
    assert plan.web_rendered is not None
    _ = (stage / "plists" / "io.meiva.web.mini.plist").write_bytes(plan.web_rendered)
    installs.append("io.meiva.web.mini.plist")
    fake, log = _fake_tools(tmp_path)
    script = cutover_script(target, plan, installs, str(agents), "a" * 40, "rel-new", str(tmp_path))
    env = {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}
    done = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert done.returncode != 0
    assert (home / "current").readlink() == Path("releases/rel-old")
    assert (home / "previous").readlink() == Path("releases/rel-prev")
    assert [
        (home / "bin" / e).read_text(encoding="utf-8") for e in ("node_entry.py", "web_entry.py")
    ] == ["old", "old"]
    assert (agents / "io.meiva.metaharness.sidecar.browser.plist").read_bytes() == legacy_old
    assert (agents / "io.meiva.web.mini.plist").read_bytes() == web_old
    assert not (agents / "io.meiva.host.mini.sidecar.browser.plist").exists()
    _assert_services_restored(log.read_text(encoding="utf-8"))


def _staged_cutover(tmp_path: Path, *, install_web: bool) -> tuple[FleetHostTarget, str, Path]:
    agents = tmp_path / "Library" / "LaunchAgents"
    target = dataclasses.replace(_target(tmp_path), health_timeout_s=2.0)
    _ = _write_plist(agents, "io.meiva.web.mini.plist", {"Label": "io.meiva.web.mini"})
    plan = plan_target(_fake_ops(target, tmp_path), target)
    stage = _seed_release_tree(Path(target.host_home))
    installs = ["io.meiva.web.mini.plist"] if install_web and plan.web_rendered else []
    for name in installs:
        _ = (stage / "plists" / name).write_bytes(plan.web_rendered or b"")
    script = cutover_script(target, plan, installs, str(agents), "a" * 40, "rel-new", str(tmp_path))
    return target, script, agents


def test_web_check_is_rendered_with_single_braces(tmp_path: Path) -> None:
    _unused, script, _agents = _staged_cutover(tmp_path, install_web=True)
    assert "%{http_code}" in script
    assert "{{" not in script.replace("${{", "")


@pytest.mark.requires_host("darwin")
def test_healthy_cutover_succeeds_and_failed_one_reloads_unchanged_services(
    tmp_path: Path,
) -> None:
    target, script, _agents = _staged_cutover(tmp_path, install_web=False)
    home = Path(target.host_home)
    fake, log = _fake_tools(tmp_path, healthy_sha="a" * 40)
    env = {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}
    ok = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert ok.returncode == 0, ok.stderr
    assert (home / "current").readlink() == Path("releases/rel-new")
    assert (tmp_path / ".local" / "bin" / "meiva").readlink() == home / "current" / "bin" / "meiva"
    log.unlink()
    (home / "current").unlink()
    (home / "current").symlink_to("releases/rel-old")
    _ = (fake / "curl").write_text("#!/bin/sh\nexit 22\n")
    failed = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert failed.returncode != 0
    web_boots = [
        line
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.startswith("bootstrap") and line.endswith("io.meiva.web.mini.plist")
    ]
    assert len(web_boots) == 2


def test_cutover_reloads_the_host_through_bootout_never_with_kickstart_k(tmp_path: Path) -> None:
    _unused, script, _agents = _staged_cutover(tmp_path, install_web=False)
    assert 'launchctl bootout "gui/$U/io.meiva.host.mini"' in script
    assert not [line for line in script.splitlines() if "kickstart -k" in line and "host" in line]


_TOKEN = "c" * 43
_CONFIG: dict[str, object] = {
    "node": "mini",
    "port": 18281,
    "operator_peer_grants": [{"payload": "{}", "signature": "00"}],
    "machine_schedule_peer_grants": [{"payload": "{}", "signature": "01"}],
    "peer": {"port": 18282, "node_key_file": "/h/node-key", "endpoints": {"air": "http://a"}},
}


def test_plan_removes_grants_and_points_the_peer_at_the_token_file() -> None:
    plan = plan_host_config("host.json", json.dumps(_CONFIG).encode(), "/h/")
    assert plan.changes == (
        "remove operator_peer_grants",
        "remove machine_schedule_peer_grants",
        "set peer.cluster_token_file",
    )
    assert plan.token_path == f"/h/{TOKEN_FILE_NAME}"
    assert plan.rendered is not None
    rendered = _OBJ.validate_json(plan.rendered)
    assert "operator_peer_grants" not in rendered
    assert "machine_schedule_peer_grants" not in rendered
    assert _OBJ.validate_python(rendered["peer"])["cluster_token_file"] == plan.token_path
    assert list(rendered) == ["node", "port", "peer"]
    again = plan_host_config("host.json", plan.rendered, "/h")
    assert (again.changes, again.rendered, again.token_path) == ((), None, plan.token_path)
    assert _TOKEN not in json.dumps(plan.report())


def test_plan_keeps_an_existing_token_path_and_skips_hosts_without_a_peer() -> None:
    peer = {"port": 18282, "node_key_file": "/h/node-key", "cluster_token_file": "/h/own.token"}
    kept = plan_host_config("host.json", json.dumps({"node": "x", "peer": peer}).encode(), "/h")
    assert (kept.token_path, kept.changes, kept.rendered) == ("/h/own.token", (), None)
    solo = plan_host_config("node.json", b'{"node":"x","operator_peer_grants":[]}', "/h")
    assert (solo.token_path, solo.changes) == (None, ("remove operator_peer_grants",))


def test_plan_drops_the_retired_deploy_block_the_new_release_refuses() -> None:
    raw = json.dumps({"node": "mini", "deploy": {"host_label": "io.meiva.host.mini"}}).encode()
    with pytest.raises(ValueError, match="'deploy' is not a node bootstrap field"):
        _ = host_json_document(raw, home=Path("/h"))
    plan = plan_host_config("host.json", raw, "/h")
    assert plan.changes == ("remove deploy",)
    assert plan.rendered is not None
    assert host_json_document(plan.rendered, home=Path("/h"))["node"] == "mini"


def test_one_token_is_reused_minted_once_or_refused_when_targets_disagree() -> None:
    minted: list[str] = []

    def mint() -> str:
        minted.append(_TOKEN)
        return _TOKEN

    assert choose_cluster_token([None, "h" * 40, "h" * 40], mint) == "h" * 40
    assert minted == []
    assert choose_cluster_token([None, None], mint) == _TOKEN
    assert minted == [_TOKEN]
    with pytest.raises(RuntimeError, match="different cluster tokens"):
        _ = choose_cluster_token(["h" * 40, "i" * 40], mint)
    with pytest.raises(RuntimeError, match="token format"):
        _ = choose_cluster_token([], lambda: "short")


def test_private_write_is_mode_0600_and_keeps_the_value_off_the_command_line(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    scripts: list[str] = []
    real = Ops(target)

    def runner(script: str, stdin: bytes) -> tuple[int, bytes]:
        scripts.append(script)
        return real.sh(script, stdin)

    ops = Ops(target, runner=runner)
    path = tmp_path / "home" / "private" / TOKEN_FILE_NAME
    stale = path.with_name("stale")
    old_umask = os.umask(0o022)  # the mode must not depend on the caller's umask
    try:
        write_private(ops, str(path), _TOKEN.encode())
        _ = stale.write_bytes(b"old")
        stale.chmod(0o644)
        write_private(ops, str(stale), _TOKEN.encode())
    finally:
        _ = os.umask(old_umask)
    assert path.read_text(encoding="ascii") == stale.read_text(encoding="ascii") == _TOKEN
    # A world-readable file already there is replaced by a new owner-only one, not rewritten.
    assert stat.S_IMODE(path.stat().st_mode) == stat.S_IMODE(stale.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert sorted(p.name for p in path.parent.iterdir()) == sorted([TOKEN_FILE_NAME, "stale"])
    assert all(_TOKEN not in script for script in scripts)
    assert read_held_token(ops, str(path)) == _TOKEN
    assert read_held_token(ops, str(tmp_path / "missing")) is None


def test_apply_sends_the_token_only_on_stdin_to_the_configured_path(tmp_path: Path) -> None:
    target = _target(tmp_path)
    home = Path(target.host_home)
    home.mkdir(parents=True)
    _ = (home / "host.json").write_text(json.dumps(_CONFIG), encoding="utf-8")
    plan = plan_target(_fake_ops(target, tmp_path), target)
    assert plan.host_config is not None
    calls: list[tuple[str, bytes]] = []

    def runner(script: str, stdin: bytes) -> tuple[int, bytes]:
        calls.append((script, stdin))
        return (0, str(tmp_path).encode()) if "getpwuid" in script else (0, b"")

    bundle = tmp_path / "rel.bundle"
    _ = bundle.write_bytes(b"bundle")
    report = apply_target(
        Ops(target, runner=runner),
        target,
        plan,
        sha="a" * 40,
        rid="rel-new",
        bundle=bundle,
        detached_local=False,
        cluster_token=_TOKEN,
    )
    token_writes = [s for s, data in calls if data == _TOKEN.encode()]
    assert len(token_writes) == 1
    assert f"{home}/{TOKEN_FILE_NAME}" in token_writes[0]
    assert all(_TOKEN not in script for script, _ in calls)
    assert _TOKEN not in json.dumps(report)
    staged = [data for s, data in calls if "cutover-rel-new/host.json" in s]
    assert staged == [plan.host_config.rendered]


def test_apply_stages_every_file_owner_only_in_owner_only_directories(tmp_path: Path) -> None:
    """The staged plists carry the installed ones' environment, credentials included."""
    target = _target(tmp_path)
    agents = tmp_path / "Library" / "LaunchAgents"
    _legacy_browser(agents)
    home = Path(target.host_home)
    entry = [f"{home}/bin/node_entry.py", "--home", str(home), "--config", f"{home}/host.json"]
    host_env = {"CLAUDE_CODE_OAUTH_TOKEN": "t"}
    host: dict[str, object] = {
        "Label": target.host_label,
        "ProgramArguments": [target.python_bin, *entry],
        "EnvironmentVariables": host_env,
    }
    _ = _write_plist(agents, f"{target.host_label}.plist", host)
    _ = _write_plist(agents, "io.meiva.web.mini.plist", {"Label": "io.meiva.web.mini"})
    home.mkdir(parents=True)
    _ = (home / "host.json").write_text(json.dumps(_CONFIG), encoding="utf-8")
    plan = plan_target(_fake_ops(target, tmp_path), target)
    assert plan.host.rendered is not None and plan.web_rendered is not None
    assert [c.kind for c in plan.sidecars if c.changed] == ["browser"]
    bundle = tmp_path / "rel.bundle"
    _ = bundle.write_bytes(b"bundle")

    def runner(script: str, stdin: bytes) -> tuple[int, bytes]:
        """Every write runs for real; the release build, drain and cutover are stand-ins."""
        if "private_copy" in script:
            done = subprocess.run(  # noqa: S603
                ["sh", "-c", script], input=stdin, capture_output=True, check=False
            )
            return done.returncode, done.stdout
        return (0, str(tmp_path).encode()) if "getpwuid" in script else (0, b"")

    old_umask = os.umask(0o022)  # the modes must not depend on the deployer's umask
    try:
        _ = apply_target(
            Ops(target, runner=runner),
            target,
            plan,
            sha="a" * 40,
            rid="rel-new",
            bundle=bundle,
            detached_local=False,
            cluster_token=_TOKEN,
        )
    finally:
        _ = os.umask(old_umask)

    stage = home / "state" / "deploy-staging" / "cutover-rel-new"
    dirs = [stage.parent, stage, stage / "plists"]
    assert {d: stat.S_IMODE(d.stat().st_mode) for d in dirs} == dict.fromkeys(dirs, 0o700)
    files = sorted(p for p in stage.rglob("*") if p.is_file())
    assert [p.relative_to(stage).as_posix() for p in files] == [
        "cutover.sh",
        "host.json",
        "node_entry.py",
        "plists/io.meiva.host.mini.plist",
        "plists/io.meiva.host.mini.sidecar.browser.plist",
        "plists/io.meiva.web.mini.plist",
        "rel.bundle",
        "web_entry.py",
    ]
    assert {p: stat.S_IMODE(p.stat().st_mode) for p in files} == dict.fromkeys(files, 0o600)
    staged_host = _OBJ.validate_python(
        plistlib.loads((stage / "plists" / "io.meiva.host.mini.plist").read_bytes())
    )
    assert _env(staged_host)["CLAUDE_CODE_OAUTH_TOKEN"] == host_env["CLAUDE_CODE_OAUTH_TOKEN"]
    assert stat.S_IMODE((home / TOKEN_FILE_NAME).stat().st_mode) == 0o600


def _backup_runner(calls: list[str], home: Path, backup_rc: int) -> ShellRunner:
    def runner(script: str, _stdin: bytes) -> tuple[int, bytes]:
        calls.append(script)
        if "PRAGMA quick_check" in script:
            return backup_rc, b"quick_check of the copy: [('*** in database main ***',)]"
        return (0, str(home).encode()) if "getpwuid" in script else (0, b"")

    return runner


def test_apply_copies_host_db_after_the_drain_and_a_failed_copy_changes_nothing(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    home = Path(target.host_home)
    home.mkdir(parents=True)
    _ = (home / "host.json").write_text(json.dumps(_CONFIG), encoding="utf-8")
    plan = plan_target(_fake_ops(target, tmp_path), target)
    bundle = tmp_path / "rel.bundle"
    _ = bundle.write_bytes(b"bundle")
    calls: list[str] = []

    def apply(backup_rc: int) -> dict[str, object]:
        ops = Ops(target, runner=_backup_runner(calls, tmp_path, backup_rc))
        return apply_target(
            ops,
            target,
            plan,
            sha="a" * 40,
            rid="rel-new",
            bundle=bundle,
            detached_local=False,
            cluster_token=_TOKEN,
        )

    report = apply(0)
    assert report["host_db_backup"] == f"{home}/state/backups/cutover-rel-new/host.db"
    steps = [
        s for s in calls if "/host-local/quiesce" in s or "quick_check" in s or "cutover.sh" in s
    ]
    assert "/host-local/quiesce" in steps[0]
    assert f"{home}/state/host.db" in steps[1]
    assert "cutover.sh" in steps[-1]
    calls.clear()
    with pytest.raises(
        RuntimeError, match=r"host\.db backup failed \(exit 1\); nothing was changed"
    ):
        _ = apply(1)
    assert not [s for s in calls if "cutover.sh" in s or TOKEN_FILE_NAME in s]


def _cutover(tmp_path: Path, config: bytes, managed: bytes | None = None) -> tuple[Path, str]:
    agents = tmp_path / "Library" / "LaunchAgents"
    target = dataclasses.replace(_target(tmp_path), health_timeout_s=2.0)
    _ = _write_plist(agents, "io.meiva.web.mini.plist", {"Label": "io.meiva.web.mini"})
    home = Path(target.host_home)
    home.mkdir(parents=True)
    _ = (home / "host.json").write_bytes(config)
    (home / "host.json").chmod(0o600)
    if managed is not None:
        (home / "state").mkdir()
        _ = (home / MANAGED_BIRTHS).write_bytes(managed)
    plan = plan_target(_fake_ops(target, tmp_path), target)
    stage = _seed_release_tree(home)
    assert plan.host_config is not None and plan.host_config.rendered is not None
    _ = (stage / "host.json").write_bytes(plan.host_config.rendered)
    if plan.managed_births is not None and plan.managed_births.rendered is not None:
        (stage / MANAGED_BIRTHS).parent.mkdir(parents=True, exist_ok=True)
        _ = (stage / MANAGED_BIRTHS).write_bytes(plan.managed_births.rendered)
    script = cutover_script(target, plan, [], str(agents), "a" * 40, "rel-new", str(tmp_path))
    return home, script


@pytest.mark.requires_host("darwin")
def test_cutover_installs_the_new_config_and_rollback_restores_the_backup(
    tmp_path: Path,
) -> None:
    original = json.dumps(_CONFIG).encode()
    home, script = _cutover(tmp_path, original)
    fake, _log = _fake_tools(tmp_path, healthy_sha="a" * 40)
    env = {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}
    ok = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert ok.returncode == 0, ok.stderr
    installed = _OBJ.validate_json((home / "host.json").read_bytes())
    assert "operator_peer_grants" not in installed
    assert "machine_schedule_peer_grants" not in installed
    peer = _OBJ.validate_python(installed["peer"])
    assert peer["cluster_token_file"] == f"{home}/{TOKEN_FILE_NAME}"
    assert stat.S_IMODE((home / "host.json").stat().st_mode) == 0o600

    (home / "current").unlink()
    (home / "current").symlink_to("releases/rel-old")
    _ = (home / "host.json").write_bytes(original)
    _ = (fake / "curl").write_text("#!/bin/sh\nexit 22\n")
    failed = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert failed.returncode != 0
    assert (home / "host.json").read_bytes() == original
    assert (home / "current").readlink() == Path("releases/rel-old")


@pytest.mark.requires_host("darwin")
def test_cutover_refuses_a_config_that_changed_since_the_plan(tmp_path: Path) -> None:
    home, script = _cutover(tmp_path, json.dumps(_CONFIG).encode())
    _ = (home / "host.json").write_text('{"node":"edited"}', encoding="utf-8")
    fake, log = _fake_tools(tmp_path, healthy_sha="a" * 40)
    env = {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}
    done = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert done.returncode != 0
    assert (home / "host.json").read_text(encoding="utf-8") == '{"node":"edited"}'
    assert (home / "current").readlink() == Path("releases/rel-old")
    assert not log.exists()


@pytest.mark.requires_host("darwin")
def test_token_file_migrate_runs_before_activation_and_a_failure_restores_the_config(
    tmp_path: Path,
) -> None:
    original = json.dumps(_CONFIG).encode()
    home, script = _cutover(tmp_path, original)
    fake, log = _fake_tools(tmp_path, healthy_sha="a" * 40)
    env = {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}
    ok = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert ok.returncode == 0, ok.stderr
    args = (home / "staged-python.args").read_text(encoding="utf-8").splitlines()
    assert args == [f"-m scripts.host_ops.host_deploy host token-file migrate --home {home}"]

    (home / "current").unlink()
    (home / "current").symlink_to("releases/rel-old")
    _ = (home / "host.json").write_bytes(original)
    _ = (home / "staged-python.args.fail").write_text("", encoding="utf-8")
    log.unlink()
    failed = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert failed.returncode != 0
    assert (home / "host.json").read_bytes() == original
    assert (home / "current").readlink() == Path("releases/rel-old")
    assert not log.exists()


def test_managed_births_snapshot_is_migrated_with_the_host_token_path() -> None:
    peer = {"port": 18282, "node_key_file": "/h/k", "cluster_token_file": "/h/own.token"}
    files = {
        "/h/host.json": json.dumps({"node": "mini", "peer": peer}).encode(),
        f"/h/{MANAGED_BIRTHS}": json.dumps(_CONFIG).encode(),
    }
    host, managed = plan_config_files(files.get, "/h")
    assert host is not None and host.rendered is None
    assert managed is not None and managed.rendered is not None
    assert managed.name == MANAGED_BIRTHS
    assert managed.token_path == "/h/own.token"  # noqa: S105 -- a path, not a secret
    snapshot = _OBJ.validate_json(managed.rendered)
    assert "operator_peer_grants" not in snapshot
    assert "machine_schedule_peer_grants" not in snapshot
    assert plan_config_files({"/h/host.json": b"{}"}.get, "/h")[1] is None


@pytest.mark.requires_host("darwin")
def test_managed_births_snapshot_is_installed_and_restored_with_host_json(
    tmp_path: Path,
) -> None:
    original, managed = json.dumps(_CONFIG).encode(), json.dumps({**_CONFIG, "agents": []}).encode()
    home, script = _cutover(tmp_path, original, managed)
    fake, _log = _fake_tools(tmp_path, healthy_sha="a" * 40)
    env = {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}
    ok = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert ok.returncode == 0, ok.stderr
    installed = _OBJ.validate_json((home / MANAGED_BIRTHS).read_bytes())
    assert "operator_peer_grants" not in installed
    assert _OBJ.validate_python(installed["peer"])["cluster_token_file"] == (
        f"{home}/{TOKEN_FILE_NAME}"
    )

    (home / "current").unlink()
    (home / "current").symlink_to("releases/rel-old")
    _ = (home / "host.json").write_bytes(original)
    _ = (home / MANAGED_BIRTHS).write_bytes(managed)
    _ = (home / "staged-python.args.fail").write_text("", encoding="utf-8")
    failed = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert failed.returncode != 0
    assert (home / "host.json").read_bytes() == original
    assert (home / MANAGED_BIRTHS).read_bytes() == managed
