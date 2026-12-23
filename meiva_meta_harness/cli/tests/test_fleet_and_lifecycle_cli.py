from __future__ import annotations

import argparse
import json
import plistlib
import subprocess
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.host.root import (
    ROOT_ACTIVATE_PATH,
    ROOT_RELEASE_ID_HEADER,
    ROOT_STAGE_PATH,
    ROOT_START_PATH,
    ROOT_STATUS_PATH,
    ROOT_STOP_PATH,
    RootActivateReply,
    RootErrorReply,
    RootLifecycleReply,
    RootServiceState,
    RootStageReply,
    RootStatusReply,
)
from meiva_meta_harness.cli.commands.fleet import (
    cmd_fleet_status,
    name_differing_releases,
)
from meiva_meta_harness.cli.commands.host_lifecycle import (
    cmd_host_start,
    cmd_host_stop,
    cmd_host_update,
)
from meiva_meta_harness.cli.commands.root import cmd_root_install
from meiva_meta_harness.cli.database.runtime import CommandRuntime, UserSession
from meiva_meta_harness.cli.database.tests.command_inputs import (
    command_runtime as command_runtime,
)
from meiva_meta_harness.cli.database.tests.command_inputs import inert_terminal
from meiva_meta_harness.cli.parsers import build_parser, command_options
from meiva_meta_harness.host.system.tests.fake_commands import (
    DARWIN_ARM64,
    FakeCommands,
    Reply,
    fake_host,
)
from meiva_meta_harness.host_root.client import RootControlClient
from meiva_meta_harness.host_root.orchestrate import FleetOperationResult, HostOperationResult


def _setup_runtime(runtime: CommandRuntime, tmp_path: Path) -> tuple[CommandRuntime, Path]:
    user_home = tmp_path / "user"
    host_home = user_home / ".meiva" / "host"
    host_home.mkdir(parents=True, exist_ok=True)
    host_json = {
        "node": "mini",
        "cluster": "home",
        "port": 18281,
        "peer": {
            "host": "127.0.0.1",
            "port": 18282,
            "endpoints": {"air": "http://10.0.0.2:18282"},
        },
        "deploy": {
            "python_bin": "/opt/toolchain/bin/python3.12",
            "uv_bin": "/opt/toolchain/bin/uv",
            "host_label": "meiva.host.mini",
            "root_port": 18283,
            "host": {"browser_session_db": str(host_home / "state" / "sessions.sqlite3")},
        },
    }
    _ = (host_home / "host.json").write_text(json.dumps(host_json), encoding="utf-8")
    token_path = host_home / "meiva.token"
    _ = token_path.write_text("cli-test-token\n", encoding="utf-8")
    token_path.chmod(0o600)
    updated = replace(
        runtime,
        host=fake_host(environ={"HOME": str(user_home)}, uid=runtime.host.uid),
        session=UserSession(user_home=user_home, login_shell="/bin/zsh", interactive=False),
        terminal=inert_terminal(),
    )
    return updated, host_home


_JSON_DICT = TypeAdapter(dict[str, object])


class _FleetParsedArgs(argparse.Namespace):
    hosts: list[str]
    all_hosts: bool
    as_json: bool


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.name", "Meiva Test"],
        ["git", "config", "user.email", "test@meiva.invalid"],
    ):
        _ = subprocess.run(cmd, cwd=repo, check=True, capture_output=True, text=True)  # noqa: S603
    _ = (repo / "pyproject.toml").write_text("[project]\nname='meiva'\n", encoding="utf-8")
    _ = subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    _ = subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _mock_transport(
    calls: list[tuple[str, str, dict[str, object] | None]],
    *,
    stage_fail: set[str] | None = None,
    host_healthy: bool = True,
) -> httpx.MockTransport:
    by_ip = {"127.0.0.1": "mini", "10.0.0.2": "air"}

    def handler(request: httpx.Request) -> httpx.Response:
        node = by_ip[request.url.host]
        path = request.url.path
        parsed_body: dict[str, object] | None = None
        if path == ROOT_STAGE_PATH:
            _ = request.read()
        elif request.content:
            parsed_body = _JSON_DICT.validate_json(request.content)
        calls.append((node, path, parsed_body))
        if path == ROOT_STATUS_PATH:
            return httpx.Response(
                200,
                json=RootStatusReply(
                    node=node,
                    root_pid=50,
                    root_sha="1" * 40,
                    current_release="rel-old",
                    previous_release=None,
                    host_healthy=host_healthy,
                    web_healthy=False,
                    services=(
                        RootServiceState(
                            name="host", label=f"meiva.host.{node}", running=host_healthy
                        ),
                    ),
                    bridges=(),
                ).model_dump(mode="json"),
            )
        if path in {ROOT_STOP_PATH, ROOT_START_PATH}:
            action = "stop" if path == ROOT_STOP_PATH else "start"
            return httpx.Response(
                200,
                json=RootLifecycleReply(
                    node=node, ok=True, action=action, stopped_or_started=(f"meiva.host.{node}",)
                ).model_dump(mode="json"),
            )
        if path == ROOT_STAGE_PATH:
            if stage_fail and node in stage_fail:
                return httpx.Response(
                    500, json=RootErrorReply(error="stage failed").model_dump(mode="json")
                )
            return httpx.Response(
                200,
                json=RootStageReply(
                    node=node,
                    ok=True,
                    release_id=request.headers[ROOT_RELEASE_ID_HEADER],
                    sha="1" * 40,
                ).model_dump(mode="json"),
            )
        if path == ROOT_ACTIVATE_PATH:
            assert parsed_body is not None
            rel = str(parsed_body["release_id"])
            return httpx.Response(
                200,
                json=RootActivateReply(
                    node=node,
                    ok=True,
                    release_id=rel,
                    current_release=rel,
                    previous_release="rel-old",
                    restarted_services=("host",),
                ).model_dump(mode="json"),
            )
        raise AssertionError(path)

    return httpx.MockTransport(handler)


def test_unified_and_fleet_parser_contracts() -> None:
    opts = command_options()
    assert {"--timeout-s", "--skip-bridges", "--json"} <= opts[("meiva", "start")]
    assert {"--timeout-s", "--force", "--skip-bridges", "--json"} <= opts[("meiva", "stop")]
    assert {
        "--repo",
        "--ref",
        "--stage-only",
        "--force",
        "--skip-bridges",
        "--timeout-s",
        "--json",
    } <= opts[("meiva", "update")]
    for verb in ("start", "stop", "update"):
        assert {"--hosts", "--all"} <= opts[("meiva", verb)]
    assert {"--hosts", "--json"} <= opts[("meiva", "fleet", "status")]

    parser = build_parser()
    parsed = _FleetParsedArgs()
    target = ["--repo", ".", "--ref", "HEAD"]
    _ = parser.parse_args(
        ["update", *target, "--hosts", "mini,air", "--hosts", "air", "--json"], namespace=parsed
    )
    assert parsed.hosts == ["mini,air", "air"]
    assert parsed.all_hosts is False
    assert parsed.as_json is True
    with pytest.raises(SystemExit):
        _ = parser.parse_args(["update", *target, "--all", "--hosts", "air"])

    for bad in ("0", "-5", "nan", "inf"):
        with pytest.raises(SystemExit) as exited:
            _ = parser.parse_args(["start", "--timeout-s", bad])
        assert exited.value.code == 2


def test_local_start_and_stop_commands(command_runtime: CommandRuntime, tmp_path: Path) -> None:
    rt, _host_home = _setup_runtime(command_runtime, tmp_path)
    calls: list[tuple[str, str, dict[str, object] | None]] = []
    with httpx.Client(transport=_mock_transport(calls)) as http:
        client = RootControlClient(client=http)
        assert (
            cmd_host_stop(rt, force=True, skip_bridges=True, as_json=True, root_client=client) == 0
        )
        assert calls[-1][1] == ROOT_STOP_PATH
        assert calls[-1][2] is not None
        assert calls[-1][2]["drain_timeout_s"] == 0.0
        assert calls[-1][2]["include_bridges"] is False

        assert cmd_host_start(rt, timeout_s=45.0, as_json=False, root_client=client) == 0
        assert calls[-1][1] == ROOT_START_PATH
        assert calls[-1][2] is not None
        assert calls[-1][2]["health_timeout_s"] == 45.0


def test_local_update_command(command_runtime: CommandRuntime, tmp_path: Path) -> None:
    rt, _host_home = _setup_runtime(command_runtime, tmp_path)
    repo = tmp_path / "repo"
    sha = _init_repo(repo)
    calls: list[tuple[str, str, dict[str, object] | None]] = []
    with httpx.Client(transport=_mock_transport(calls)) as http:
        client = RootControlClient(client=http)
        rc = cmd_host_update(
            rt,
            repo=repo,
            ref="HEAD",
            as_json=True,
            root_client=client,
        )
        assert rc == 0
        assert [(c[0], c[1]) for c in calls] == [
            ("mini", ROOT_STAGE_PATH),
            ("mini", ROOT_ACTIVATE_PATH),
        ]
        assert calls[-1][2] is not None
        assert calls[-1][2]["release_id"] == f"rel-{sha[:10]}"


def test_fleet_status_stop_start_cli(command_runtime: CommandRuntime, tmp_path: Path) -> None:
    rt, _host_home = _setup_runtime(command_runtime, tmp_path)
    calls: list[tuple[str, str, dict[str, object] | None]] = []

    with httpx.Client(transport=_mock_transport(calls, host_healthy=False)) as http:
        client = RootControlClient(client=http)
        assert cmd_fleet_status(rt, as_json=True, root_client=client) == 1
        assert cmd_fleet_status(rt, hosts=("unknown",), as_json=False, root_client=client) == 1

    calls.clear()
    with httpx.Client(transport=_mock_transport(calls, host_healthy=True)) as http:
        client = RootControlClient(client=http)
        assert cmd_fleet_status(rt, root_client=client) == 0
        assert cmd_host_stop(rt, all_hosts=True, root_client=client) == 0
        stop_nodes = [n for n, p, _ in calls if p == ROOT_STOP_PATH]
        assert stop_nodes == ["air", "mini"]
        assert cmd_host_start(rt, all_hosts=True, root_client=client) == 0


def test_fleet_update_cli_stage_abort_and_remote_before_local(
    command_runtime: CommandRuntime, tmp_path: Path
) -> None:
    rt, _host_home = _setup_runtime(command_runtime, tmp_path)
    repo = tmp_path / "repo"
    _ = _init_repo(repo)
    calls: list[tuple[str, str, dict[str, object] | None]] = []

    with httpx.Client(transport=_mock_transport(calls, stage_fail={"air"})) as http:
        client = RootControlClient(client=http)
        assert (
            cmd_host_update(
                rt, repo=repo, ref="HEAD", all_hosts=True, as_json=True, root_client=client
            )
            == 1
        )
        assert all(p == ROOT_STAGE_PATH for _, p, _ in calls)

    calls.clear()
    with httpx.Client(transport=_mock_transport(calls)) as http:
        client = RootControlClient(client=http)
        assert (
            cmd_host_update(rt, repo=repo, ref="HEAD", hosts=("mini,air",), root_client=client) == 0
        )
        act_nodes = [n for n, p, _ in calls if p == ROOT_ACTIVATE_PATH]
        assert act_nodes == ["air", "mini"]


def test_fleet_status_says_when_hosts_run_different_releases() -> None:
    def host(node: str, release: str) -> HostOperationResult:
        return HostOperationResult(
            node, "url", False, True, "healthy", "", {"current_release": release}
        )

    mixed = FleetOperationResult(
        "status", True, (host("air", "rel-a"), host("mini", "rel-b")), summary="2/2"
    )
    assert name_differing_releases(mixed).summary == (
        "2/2; releases differ: rel-a on air; rel-b on mini"
    )
    same = FleetOperationResult("status", True, (host("air", "rel-a"), host("mini", "rel-a")))
    assert name_differing_releases(same) == same


def test_root_install_defaults_to_the_selected_release_interpreter(
    command_runtime: CommandRuntime, tmp_path: Path
) -> None:
    rt, host_home = _setup_runtime(command_runtime, tmp_path)
    commands = FakeCommands()
    commands.on("launchctl", Reply(), repeat=True)
    rt = replace(
        rt,
        host=fake_host(commands, platform=DARWIN_ARM64, environ=rt.host.environ, uid=rt.host.uid),
    )

    assert cmd_root_install(rt, allow_non_aqua=True) == 1

    release_python = host_home / "releases" / "rel-a" / ".venv" / "bin" / "python"
    release_python.parent.mkdir(parents=True)
    _ = release_python.write_text("", encoding="utf-8")
    (host_home / "current").symlink_to(host_home / "releases" / "rel-a")

    assert cmd_root_install(rt, allow_non_aqua=True) == 0
    unit = rt.session.user_home / "Library/LaunchAgents/meiva.root.mini.plist"
    program = plistlib.loads(unit.read_bytes())["ProgramArguments"][0]
    assert program == str(host_home / "current" / ".venv" / "bin" / "python")
