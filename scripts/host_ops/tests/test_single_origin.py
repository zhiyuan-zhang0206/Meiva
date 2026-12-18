# meiva:note
# The single-origin switch edits installed launchd plists in place and runs one shell script per
# phase. The planner is pure over the plist bytes; the scripts run for real against a temp home with
# fake launchctl/curl/pgrep, so the success, rollback and refusal paths are exercised, not described.
from __future__ import annotations

import dataclasses
import json
import os
import plistlib
import shlex
import stat
import subprocess
from pathlib import Path
from typing import cast

import pytest
import yaml

from scripts.host_ops.host_deploy.cutover_bootstrap import Ops
from scripts.host_ops.host_deploy.fleet_config import (
    CloudflaredTarget,
    FleetHostTarget,
    SingleOriginTarget,
    load_fleet_config,
)
from scripts.host_ops.host_deploy.single_origin import (
    apply_target,
    plan_target,
    set_flag,
)
from services.agent_runner.host_deploy.plist import CloudflaredPathRule

_HOST = "io.meiva.host.mini"
_WEB = "io.meiva.web.mini"
_CF = "io.meiva.host.mini.sidecar.cloudflared"


def _plist(path: Path, payload: dict[str, object]) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False)
    _ = path.write_bytes(raw)
    return raw


def _target(
    tmp_path: Path, *, cloudflared: bool = True, retire: tuple[str, ...] = ()
) -> FleetHostTarget:
    return FleetHostTarget(
        name="mini",
        ssh_target=None,
        host_home=str(tmp_path / "host"),
        python_bin="/opt/py/bin/python3",
        uv_bin="/opt/uv/bin/uv",
        node_bin="/opt/node/bin/node",
        pnpm_bin="/opt/pnpm/bin/pnpm",
        host_label=_HOST,
        web_label=_WEB,
        browser_port=18280,
        web_port=18290,
        health_timeout_s=2.0,
        single_origin=SingleOriginTarget(
            cloudflared=CloudflaredTarget(
                bin="/opt/cloudflared/bin/cloudflared",
                tunnel="tunnel-1",
                credentials_file=str(tmp_path / "cf" / "tunnel-1.json"),
                hostnames=("meiva.example.test",),
            )
            if cloudflared
            else None,
            retire_labels=retire,
        ),
    )


def _install(tmp_path: Path) -> tuple[Path, bytes, bytes]:
    agents = tmp_path / "Library" / "LaunchAgents"
    host = _plist(
        agents / f"{_HOST}.plist",
        {
            "Label": _HOST,
            "ProgramArguments": ["/py", "/entry", "--home", "/h", "--browser-port", "8280"],
            "EnvironmentVariables": {"MEIVA_HOME": "/h"},
        },
    )
    web = _plist(
        agents / f"{_WEB}.plist",
        {
            "Label": _WEB,
            "ProgramArguments": ["/py", "/web", "--port", "8290", "--gateway-port", "8280"],
            "EnvironmentVariables": {
                "NODE_ENV": "production",
                "MEIVA_NODE_GATEWAY_URL": "http://127.0.0.1:8280",
            },
        },
    )
    return agents, host, web


def _local_ops(target: FleetHostTarget, home: Path, fake: Path) -> Ops:
    """Runs the generated scripts for real, under a fake PATH and a temp user home."""

    def run(script: str, stdin: bytes) -> tuple[int, bytes]:
        env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}
        done = subprocess.run(  # noqa: S603
            ["sh", "-c", script],
            input=stdin,
            capture_output=True,
            env=env,
            check=False,
        )
        return done.returncode, done.stdout

    return Ops(target, runner=run, home=str(home))


def _fake_tools(
    tmp_path: Path, *, healthy: bool, foreign_cloudflared: bool = False
) -> tuple[Path, Path]:
    fake = tmp_path / "fakebin"
    fake.mkdir()
    log = tmp_path / "launchctl.log"
    state = tmp_path / "loaded"
    q = shlex.quote
    _ = (fake / "launchctl").write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {q(str(log))}\n'
        'case "$1" in\n'
        f'  bootstrap) basename "$3" .plist >> {q(str(state))};;\n'
        f'  bootout) grep -v "^$(basename "$2")$" {q(str(state))} > {q(str(state))}.n 2>/dev/null; mv {q(str(state))}.n {q(str(state))} 2>/dev/null;;\n'
        f'  print) grep -q "^$(basename "$2")$" {q(str(state))} 2>/dev/null; exit $?;;\n'
        f'  list) while read l; do echo "4242 0 $l"; done < {q(str(state))} 2>/dev/null;;\n'
        "esac\nexit 0\n"
    )
    curl = 'case "$*" in *"%{http_code}"*) printf 200;; *) exit 0;; esac' if healthy else "exit 22"
    _ = (fake / "curl").write_text(f"#!/bin/sh\n{curl}\n")
    _ = (fake / "pgrep").write_text(f"#!/bin/sh\nexit {0 if foreign_cloudflared else 1}\n")
    _ = (fake / "sleep").write_text("#!/bin/sh\nexit 0\n")
    for tool in fake.iterdir():
        tool.chmod(0o755)
    return fake, log


def test_set_flag_replaces_or_appends_only_the_named_flag() -> None:
    assert set_flag(["a", "--port", "1", "--x", "2"], "--port", "9") == [
        "a",
        "--port",
        "9",
        "--x",
        "2",
    ]
    assert set_flag(["a"], "--port", "9") == ["a", "--port", "9"]
    assert set_flag(["a", "--port"], "--port", "9") == ["a", "--port", "--port", "9"]


def test_plan_edits_ports_in_place_and_keeps_everything_else(tmp_path: Path) -> None:
    _agents, _host, _web = _install(tmp_path)
    target = _target(tmp_path)
    plan = plan_target(_local_ops(target, tmp_path, tmp_path), target)
    host = plistlib.loads(plan.host_plist)
    web = plistlib.loads(plan.web_plist)
    assert host["ProgramArguments"] == [
        "/py",
        "/entry",
        "--home",
        "/h",
        "--browser-port",
        "18280",
        "--web-upstream-port",
        "18290",
    ]
    assert host["EnvironmentVariables"] == {"MEIVA_HOME": "/h"}
    assert web["ProgramArguments"] == [
        "/py",
        "/web",
        "--port",
        "18290",
        "--gateway-port",
        "18280",
        "--host",
        "127.0.0.1",
    ]
    assert web["EnvironmentVariables"]["MEIVA_NODE_GATEWAY_URL"] == "http://127.0.0.1:18280"
    assert web["EnvironmentVariables"]["NODE_ENV"] == "production"
    assert plan.changes == ("host", "web", "cloudflared")
    assert plan.cloudflared_config is not None
    assert "service: http://127.0.0.1:18280" in plan.cloudflared_config
    assert plan.cloudflared_config.rstrip().endswith("service: http_status:404")


def test_plan_renders_the_configured_path_rules(tmp_path: Path) -> None:
    _ = _install(tmp_path)
    target = _target(tmp_path)
    assert target.single_origin is not None and target.single_origin.cloudflared is not None
    cloudflared = dataclasses.replace(
        target.single_origin.cloudflared,
        path_rules=(("meiva.example.test", (CloudflaredPathRule(path="^/mcp($|/)", port=18280),)),),
    )
    target = dataclasses.replace(
        target, single_origin=dataclasses.replace(target.single_origin, cloudflared=cloudflared)
    )
    plan = plan_target(_local_ops(target, tmp_path, tmp_path), target)
    assert plan.cloudflared_config is not None
    assert plan.cloudflared_config.endswith(
        "  - hostname: meiva.example.test\n    path: '^/mcp($|/)'\n"
        "    service: http://127.0.0.1:18280\n"
        "  - hostname: meiva.example.test\n    service: http_status:404\n"
        "  - service: http_status:404\n"
    )


def test_plan_is_idempotent_on_an_already_switched_host(tmp_path: Path) -> None:
    agents, _host, _web = _install(tmp_path)
    target = _target(tmp_path, cloudflared=False)
    first = plan_target(_local_ops(target, tmp_path, tmp_path), target)
    _ = (agents / f"{_HOST}.plist").write_bytes(first.host_plist)
    _ = (agents / f"{_WEB}.plist").write_bytes(first.web_plist)
    again = plan_target(_local_ops(target, tmp_path, tmp_path), target)
    assert again.changes == ()
    assert again.host_plist == first.host_plist


def test_plan_refuses_unsafe_or_incomplete_targets(tmp_path: Path) -> None:
    _ = _install(tmp_path)
    ops = _local_ops(_target(tmp_path), tmp_path, tmp_path)
    for bad in (
        dataclasses.replace(_target(tmp_path), web_port=18280),
        dataclasses.replace(_target(tmp_path), web_label=None),
        dataclasses.replace(_target(tmp_path), single_origin=None),
        _target(tmp_path, retire=("io.meiva.host.mini",)),
    ):
        with pytest.raises(ValueError):
            _ = plan_target(ops, bad)
    with pytest.raises(ValueError, match="installed first"):
        _ = plan_target(
            ops, dataclasses.replace(_target(tmp_path), host_label="io.meiva.host.absent")
        )


def _fleet_doc(
    *, cloudflared: dict[str, object] | None = None, **block: object
) -> dict[str, object]:
    tunnel: dict[str, object] = {
        "bin": "/cf",
        "tunnel": "t-1",
        "credentials_file": "/c.json",
        "hostnames": ["a.example.test"],
    }
    tunnel.update(cloudflared or {})
    single: dict[str, object] = {
        "cloudflared": tunnel,
        "retire_labels": ["com.meiva.chat.local-3000"],
    }
    single.update(block)
    host: dict[str, object] = {
        "host_home": "/h",
        "python_bin": "/p",
        "uv_bin": "/u",
        "node_bin": "/n",
        "pnpm_bin": "/pn",
        "host_label": _HOST,
        "web_label": _WEB,
        "single_origin": single,
    }
    return {"hosts": {"mini": host}}


def test_fleet_config_parses_the_single_origin_block(tmp_path: Path) -> None:
    path = tmp_path / "fleet.json"
    _ = path.write_text(json.dumps(_fleet_doc()))
    parsed = load_fleet_config(path).hosts["mini"].single_origin
    assert parsed is not None and parsed.retire_labels == ("com.meiva.chat.local-3000",)
    assert parsed.cloudflared is not None and parsed.cloudflared.hostnames == ("a.example.test",)
    assert parsed.cloudflared.path_rules == ()


def test_fleet_config_keeps_path_rules_in_order(tmp_path: Path) -> None:
    rules = [{"path": "^/mcp($|/)", "port": 8280}, {"path": "^/login$", "port": 8290}]
    path = tmp_path / "fleet.json"
    _ = path.write_text(
        json.dumps(_fleet_doc(cloudflared={"path_rules": {"a.example.test": rules}}))
    )
    parsed = load_fleet_config(path).hosts["mini"].single_origin
    assert parsed is not None and parsed.cloudflared is not None
    assert parsed.cloudflared.path_rules == (
        (
            "a.example.test",
            (
                CloudflaredPathRule(path="^/mcp($|/)", port=8280),
                CloudflaredPathRule(path="^/login$", port=8290),
            ),
        ),
    )


def test_fleet_plan_scopes_access_to_the_selected_hostname(tmp_path: Path) -> None:
    _ = _install(tmp_path)
    path = tmp_path / "fleet.json"
    _ = path.write_text(
        json.dumps(
            _fleet_doc(
                cloudflared={
                    "hostnames": ["mcp.example.test", "app.example.test"],
                    "path_rules": {
                        "mcp.example.test": [{"path": "^/mcp$", "port": 8280}],
                        "app.example.test": [{"path": "^/$", "port": 8280}],
                    },
                    "access_team": "team",
                    "access_aud": ["aud"],
                    "access_hostnames": ["app.example.test"],
                }
            )
        )
    )
    target = load_fleet_config(path).hosts["mini"]
    plan = plan_target(_local_ops(target, tmp_path, tmp_path), target)
    assert plan.cloudflared_config is not None
    rendered = cast("dict[str, object]", yaml.safe_load(plan.cloudflared_config))
    access = {"access": {"required": True, "teamName": "team", "audTag": ["aud"]}}
    assert "originRequest" not in rendered
    assert rendered["ingress"] == [
        {"hostname": "mcp.example.test", "path": "^/mcp$", "service": "http://127.0.0.1:8280"},
        {"hostname": "mcp.example.test", "service": "http_status:404"},
        {
            "hostname": "app.example.test",
            "path": "^/$",
            "service": "http://127.0.0.1:8280",
            "originRequest": access,
        },
        {"hostname": "app.example.test", "service": "http_status:404", "originRequest": access},
        {"service": "http_status:404"},
    ]


@pytest.mark.parametrize(
    "doc",
    [
        _fleet_doc(extra=1),
        _fleet_doc(cloudflared={"hostnames": []}),
        _fleet_doc(cloudflared={"tunnel": "a b"}),
        _fleet_doc(cloudflared={"access_hostnames": ["a.example.test"]}),
        _fleet_doc(
            cloudflared={"access_team": "team", "access_aud": ["aud"], "access_hostnames": []}
        ),
        _fleet_doc(
            cloudflared={"access_team": "team", "access_aud": ["aud"], "access_hostnames": ["typo"]}
        ),
        _fleet_doc(retire_labels=["x; rm -rf /"]),
        _fleet_doc(retire_labels="not-a-list"),
        _fleet_doc(cloudflared={"path_rules": {"b.example.test": []}}),
        _fleet_doc(cloudflared={"path_rules": {"a.example.test": [{"path": "/x", "port": 8280}]}}),
        _fleet_doc(cloudflared={"path_rules": {"a.example.test": [{"path": "^/x"}]}}),
        _fleet_doc(
            cloudflared={
                "path_rules": {"a.example.test": [{"path": "^/x", "port": 8280, "method": "GET"}]}
            }
        ),
        _fleet_doc(cloudflared={"path_rules": {"a.example.test": {"path": "^/x", "port": 8280}}}),
    ],
)
def test_fleet_config_rejects_a_bad_single_origin_block(
    tmp_path: Path, doc: dict[str, object]
) -> None:
    path = tmp_path / "fleet.json"
    _ = path.write_text(json.dumps(doc))
    with pytest.raises((ValueError, TypeError)):
        _ = load_fleet_config(path)


def _run(
    tmp_path: Path,
    *,
    healthy: bool,
    phase: str = "switch",
    foreign: bool = False,
    retire: tuple[str, ...] = (),
) -> tuple[dict[str, object], Path, Path]:
    agents, _host, _web = _install(tmp_path)
    target = _target(tmp_path, retire=retire)
    fake, log = _fake_tools(tmp_path, healthy=healthy, foreign_cloudflared=foreign)
    ops = _local_ops(target, tmp_path, fake)
    plan = plan_target(ops, target)
    return apply_target(ops, target, plan, phase=phase, rid="r1"), agents, log


def test_switch_installs_plists_config_and_starts_cloudflared(tmp_path: Path) -> None:
    result, agents, log = _run(tmp_path, healthy=True)
    assert result["ok"] is True
    host = plistlib.loads((agents / f"{_HOST}.plist").read_bytes())
    assert host["ProgramArguments"][-2:] == ["--web-upstream-port", "18290"]
    assert (agents / f"{_CF}.plist").is_file()
    config = (tmp_path / "host" / "cloudflared" / "config.yml").read_text()
    assert "http://127.0.0.1:18280" in config
    assert f"bootstrap gui/{os.getuid()} {agents}/{_CF}.plist" in log.read_text()
    state = tmp_path / "host" / "state"
    dirs = [state / "deploy-staging" / "single-origin-r1", state / "backups" / "single-origin-r1"]
    owner_only = [
        *(agents / f"{label}.plist" for label in (_HOST, _WEB, _CF)),
        tmp_path / "host" / "cloudflared" / "config.yml",
        *(path for directory in dirs for path in directory.iterdir()),
    ]
    modes = {p: stat.S_IMODE(p.stat().st_mode) for p in [*owner_only, *dirs]}
    assert modes == {**dict.fromkeys(owner_only, 0o600), **dict.fromkeys(dirs, 0o700)}


def test_failed_check_rolls_back_every_plist_and_never_starts_cloudflared(tmp_path: Path) -> None:
    agents, host_old, web_old = _install(tmp_path)
    result, _agents, log = _run(tmp_path, healthy=False)
    assert result["ok"] is False
    assert (agents / f"{_HOST}.plist").read_bytes() == host_old
    assert (agents / f"{_WEB}.plist").read_bytes() == web_old
    restored = [agents / f"{_HOST}.plist", agents / f"{_WEB}.plist"]
    assert [stat.S_IMODE(p.stat().st_mode) for p in restored] == [0o600, 0o600]
    assert not (agents / f"{_CF}.plist").exists()
    assert not (tmp_path / "host" / "cloudflared" / "config.yml").exists()
    assert _CF not in "".join(line for line in log.read_text().splitlines() if "bootstrap" in line)


def test_a_foreign_cloudflared_blocks_the_switch_before_anything_changes(tmp_path: Path) -> None:
    agents, host_old, _web_old = _install(tmp_path)
    result, _agents, log = _run(tmp_path, healthy=True, foreign=True)
    assert result["ok"] is False
    assert (agents / f"{_HOST}.plist").read_bytes() == host_old
    assert not log.exists() or "bootstrap" not in log.read_text()


def test_retire_moves_only_the_listed_plists_aside(tmp_path: Path) -> None:
    agents = tmp_path / "Library" / "LaunchAgents"
    for label in ("com.meiva.chat.local-3000", "com.example.keep"):
        _ = _plist(agents / f"{label}.plist", {"Label": label})
    result, _agents, log = _run(
        tmp_path, healthy=True, phase="retire", retire=("com.meiva.chat.local-3000",)
    )
    assert result["ok"] is True
    assert not (agents / "com.meiva.chat.local-3000.plist").exists()
    assert (agents / "com.example.keep.plist").exists()
    assert (
        tmp_path
        / "host"
        / "state"
        / "backups"
        / "single-origin-r1"
        / "retired"
        / "com.meiva.chat.local-3000.plist"
    ).is_file()
    assert f"bootout gui/{os.getuid()}/com.meiva.chat.local-3000" in log.read_text()
