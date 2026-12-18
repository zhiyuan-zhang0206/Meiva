"""The cutover derives the host plist with the target release and makes launchd load it."""

from __future__ import annotations

import os
import plistlib
import shlex
import stat
import subprocess
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from scripts.host_ops.host_deploy import cli
from scripts.host_ops.host_deploy.cutover_bootstrap import (
    Ops,
    cutover_script,
    plan_target,
    run_cutover,
)
from scripts.host_ops.host_deploy.fleet_config import FleetHostTarget
from services.agent_runner.agent_host.invocation.host_runtime.__main__ import build_arg_parser

_HOST = "io.meiva.host.mini"
_WEB = "io.meiva.web.mini"
_REMOVED = ["--live-chat-labels-file", "live-directory-abc.json"]
_ROWS = TypeAdapter(list[dict[str, object]])
_OBJ = TypeAdapter(dict[str, object])


def _target(tmp_path: Path, *, web: bool = False) -> FleetHostTarget:
    return FleetHostTarget(
        name="mini",
        ssh_target=None,
        host_home=str(tmp_path / "host"),
        python_bin="/opt/py/bin/python3",
        uv_bin="/opt/uv/bin/uv",
        node_bin="/opt/node/bin/node",
        pnpm_bin="/opt/pnpm/bin/pnpm",
        host_label=_HOST,
        web_label=_WEB if web else None,
        health_timeout_s=2.0,
    )


def _host_args(target: FleetHostTarget, *flags: str) -> list[str]:
    home = target.host_home
    entry = [f"{home}/bin/node_entry.py", "--home", home, "--config", f"{home}/host.json"]
    origin = ["--browser-origin", "http://localhost:8290"]
    return [target.python_bin, *entry, "--browser-port", "8280", *flags, *origin]


def _write_plist(agents: Path, label: str, args: list[str]) -> bytes:
    agents.mkdir(parents=True, exist_ok=True)
    payload = {
        "Label": label,
        "ProgramArguments": args,
        "EnvironmentVariables": {"MEIVA_CONFIG_FETCH": "skip", "MEIVA_OTEL_ENDPOINT": "http://o"},
    }
    raw = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False)
    _ = (agents / f"{label}.plist").write_bytes(raw)
    return raw


def _fakes(tmp_path: Path, *, healthy_sha: str | None = None) -> tuple[Path, Path]:
    """`launchctl` logs its calls and prints `loaded/<label>` as a job's loaded arguments."""
    fake, log, loaded = tmp_path / "fakebin", tmp_path / "launchctl.log", tmp_path / "loaded"
    fake.mkdir()
    loaded.mkdir()
    _ = (fake / "launchctl").write_text(
        f'#!/bin/sh\necho "$@" >> {shlex.quote(str(log))}\n[ "$1" = print ] || exit 0\n'
        f'f={shlex.quote(str(loaded))}/"$(basename "$2")"; [ -f "$f" ] || exit 1\n'
        "printf '%s = {\\n\\tstate = running\\n\\targuments = {\\n' \"$2\"\n"
        'while IFS= read -r a; do printf \'\\t\\t%s\\n\' "$a"; done < "$f"\n'
        "printf '\\t}\\n}\\n'\n"
    )
    # Mirrors real curl: `-w %{http_code}` prints the status, healthz prints the commit.
    curl = "exit 22"
    if healthy_sha is not None:
        curl = (
            'case "$*" in *"%{http_code}"*) printf 200;; '
            f'*8280/healthz*) echo \'{{"ok":true,"sha":"{healthy_sha}"}}\';; esac'
        )
    _ = (fake / "curl").write_text(f"#!/bin/sh\n{curl}\n")
    for tool in fake.iterdir():
        tool.chmod(0o755)
    return fake, log


def _loaded(tmp_path: Path, label: str, args: list[str]) -> None:
    _ = (tmp_path / "loaded" / label).write_text("\n".join(args) + "\n", encoding="utf-8")


def _ops(target: FleetHostTarget, tmp_path: Path, fake: Path) -> Ops:
    """The target is this machine with `fake` first on PATH; `$HOME` is `tmp_path`."""
    env = {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}

    def runner(script: str, stdin: bytes) -> tuple[int, bytes]:
        done = subprocess.run(  # noqa: S603
            ["sh", "-c", script], input=stdin, env=env, capture_output=True, check=False
        )
        return done.returncode, done.stdout

    return Ops(target, runner=runner, home=str(tmp_path))


def _git_repo(path: Path) -> None:
    path.mkdir()
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "init"]):
        _ = subprocess.run(  # noqa: S603
            ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
            capture_output=True,
            check=True,
        )


def _program_arguments(raw: bytes) -> list[str]:
    return TypeAdapter(list[str]).validate_python(
        _OBJ.validate_python(plistlib.loads(raw))["ProgramArguments"]
    )


def test_dry_run_reports_a_removed_host_flag_and_derives_args_the_target_accepts(
    tmp_path: Path,
) -> None:
    tmp_path = tmp_path.resolve()  # the renderer resolves paths; macOS /tmp is a link
    target = _target(tmp_path)
    agents = tmp_path / "Library" / "LaunchAgents"
    old = _host_args(target, *_REMOVED)
    _ = _write_plist(agents, _HOST, old)
    fake, _log = _fakes(tmp_path)
    _loaded(tmp_path, _HOST, old)
    repo = tmp_path / "repo"
    _git_repo(repo)

    report = run_cutover(
        [target], repo, "HEAD", apply=False, ops_factory=lambda t, _c: _ops(t, tmp_path, fake)
    )

    assert report["refused"] == {}
    host = _OBJ.validate_python(_ROWS.validate_python(report["targets"])[0]["host_plist"])
    assert host == {
        "label": _HOST,
        "changed": True,
        "dropped_args": _REMOVED,
        "loaded_differs_from_disk": False,
        "error": None,
    }
    plan = plan_target(_ops(target, tmp_path, fake), target)
    assert plan.host.rendered is not None
    args = _program_arguments(plan.host.rendered)
    assert args == [a for a in old if a not in _REMOVED]
    _ = build_arg_parser().parse_args(args[2:])
    env = _OBJ.validate_python(plistlib.loads(plan.host.rendered))["EnvironmentVariables"]
    assert env == {
        "HOME": str(tmp_path),
        "PATH": target.extra_path,
        "MEIVA_HOME": target.host_home,
        "MEIVA_OTEL_ENDPOINT": "http://o",
    }


def test_the_first_plist_render_plist_prints_for_a_new_host_plans_cleanly(
    tmp_path: Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    """A fresh host has no plist for the cutover to derive from; `host render-plist` prints it."""
    tmp_path = tmp_path.resolve()  # the renderer resolves paths; macOS /tmp is a link
    target = _target(tmp_path)
    flags = ["--browser-port", "8280", "--browser-origin", "http://localhost:8290"]
    argv = ["host", "render-plist", "--home", target.host_home, "--user-home", str(tmp_path)]
    argv += ["--label", _HOST, "--python-bin", target.python_bin, "--extra-path", target.extra_path]
    assert cli.main([*argv, *(f"--extra-arg={flag}" for flag in flags)]) == 0
    agents = tmp_path / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    _ = (agents / f"{_HOST}.plist").write_bytes(capsysbinary.readouterr().out)
    fake, _log = _fakes(tmp_path)

    plan = plan_target(_ops(target, tmp_path, fake), target)

    assert (plan.host.error, plan.host.dropped, plan.host.changed) == (None, (), False)
    assert plan.host.rendered is not None
    _ = build_arg_parser().parse_args(_program_arguments(plan.host.rendered)[2:])


def test_dry_run_reports_loaded_arguments_that_differ_from_the_plist_and_reloads_them(
    tmp_path: Path,
) -> None:
    """The plist was fixed on disk, but launchd still runs the job it loaded before the edit."""
    tmp_path = tmp_path.resolve()  # the renderer resolves paths; macOS /tmp is a link
    target = _target(tmp_path, web=True)
    agents = tmp_path / "Library" / "LaunchAgents"
    on_disk = _host_args(target)
    _ = _write_plist(agents, _HOST, on_disk)
    web = ["/py", f"{target.host_home}/bin/web_entry.py", "--port", "8290"]
    _ = _write_plist(agents, _WEB, web)
    fake, _log = _fakes(tmp_path)
    _loaded(tmp_path, _HOST, _host_args(target, *_REMOVED))
    _loaded(tmp_path, _WEB, [*web, "--gone"])

    plan = plan_target(_ops(target, tmp_path, fake), target)

    row = plan.report()
    assert _OBJ.validate_python(row["host_plist"])["loaded_differs_from_disk"] is True
    assert row["web"] == {"label": _WEB, "changed": True, "loaded_differs_from_disk": True}
    assert plan.host.dropped == ()
    assert plan.web_rendered is not None
    assert _program_arguments(plan.web_rendered) == web


def test_a_host_value_the_target_rejects_fails_the_dry_run_and_refuses_the_apply(
    tmp_path: Path,
) -> None:
    tmp_path = tmp_path.resolve()  # the renderer resolves paths; macOS /tmp is a link
    target = _target(tmp_path)
    agents = tmp_path / "Library" / "LaunchAgents"
    bad = [*_host_args(target), "--browser-port", "not-a-port"]
    _ = _write_plist(agents, _HOST, bad)
    fake, log = _fakes(tmp_path)
    repo = tmp_path / "repo"
    _git_repo(repo)

    def factory(t: FleetHostTarget, _cfg: str | None) -> Ops:
        return _ops(t, tmp_path, fake)

    report = run_cutover([target], repo, "HEAD", apply=False, ops_factory=factory)
    refused = _OBJ.validate_python(report["refused"])
    assert "invalid int value: 'not-a-port'" in str(refused["mini"])
    with pytest.raises(RuntimeError, match="host plist refused; nothing was changed"):
        _ = run_cutover([target], repo, "HEAD", apply=True, ops_factory=factory)
    assert not Path(target.host_home).exists()
    assert all(line.startswith("print ") for line in log.read_text(encoding="utf-8").splitlines())


def _seed_release(home: Path) -> Path:
    for rel in ("rel-old", "rel-new"):
        (home / "releases" / rel).mkdir(parents=True)
    python = home / "releases" / "rel-new" / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    _ = python.write_text("#!/bin/sh\nexit 0\n")
    python.chmod(0o755)
    (home / "current").symlink_to("releases/rel-old")
    (home / "bin").mkdir()
    stage = home / "state" / "deploy-staging" / "cutover-rel-new"
    (stage / "plists").mkdir(parents=True)
    for entry in ("node_entry.py", "web_entry.py"):
        _ = (stage / entry).write_text("new", encoding="utf-8")
    return stage


def _host_reload(log: Path, agents: Path) -> list[str]:
    uid = os.getuid()
    wanted = {f"bootout gui/{uid}/{_HOST}", f"bootstrap gui/{uid} {agents}/{_HOST}.plist"}
    return [line for line in log.read_text(encoding="utf-8").splitlines() if line in wanted]


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.requires_host("darwin")
def test_cutover_installs_the_derived_host_plist_and_rollback_restores_it_both_reloaded(
    tmp_path: Path,
) -> None:
    """Installed, backed-up and restored plists are owner-only, even over a world-readable one."""
    tmp_path = tmp_path.resolve()  # the renderer resolves paths; macOS /tmp is a link
    target = _target(tmp_path)
    agents = tmp_path / "Library" / "LaunchAgents"
    old = _write_plist(agents, _HOST, _host_args(target, *_REMOVED))
    (agents / f"{_HOST}.plist").chmod(0o644)
    fake, log = _fakes(tmp_path, healthy_sha="a" * 40)
    plan = plan_target(_ops(target, tmp_path, fake), target)
    assert plan.host.rendered is not None
    home = Path(target.host_home)
    stage = _seed_release(home)
    _ = (stage / "plists" / f"{_HOST}.plist").write_bytes(plan.host.rendered)
    script = cutover_script(target, plan, [], str(agents), "a" * 40, "rel-new", str(tmp_path))
    env = {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}

    ok = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert ok.returncode == 0, ok.stderr
    installed = (agents / f"{_HOST}.plist").read_bytes()
    assert installed == plan.host.rendered
    backup = home / "state" / "backups" / "cutover-rel-new" / "plists" / f"{_HOST}.plist"
    assert backup.read_bytes() == old
    assert (_mode(agents / f"{_HOST}.plist"), _mode(backup), _mode(backup.parent)) == (
        0o600,
        0o600,
        0o700,
    )
    _ = build_arg_parser().parse_args(_program_arguments(installed)[2:])
    pair = [
        f"bootout gui/{os.getuid()}/{_HOST}",
        f"bootstrap gui/{os.getuid()} {agents}/{_HOST}.plist",
    ]
    assert _host_reload(log, agents) == pair

    log.unlink()
    (home / "current").unlink()
    (home / "current").symlink_to("releases/rel-old")
    _ = (agents / f"{_HOST}.plist").write_bytes(old)
    (agents / f"{_HOST}.plist").chmod(0o644)
    _ = (fake / "curl").write_text("#!/bin/sh\nexit 22\n")
    failed = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert failed.returncode != 0
    assert (agents / f"{_HOST}.plist").read_bytes() == old
    assert _mode(agents / f"{_HOST}.plist") == 0o600
    assert _host_reload(log, agents) == [*pair, *pair]
