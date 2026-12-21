from __future__ import annotations

import argparse
import json
from pathlib import Path
from uuid import UUID

import pytest

from meiva_meta_harness.agent_host.invocation.host_runtime.serve.launch_args import (
    build_arg_parser,
)
from meiva_meta_harness.cli.parsers import node_connection, parse_args
from meiva_meta_harness.host.host_bootstrap import LocalHostConnection


def test_explicit_connection_wins(tmp_path: Path) -> None:
    argv = ["agents", "--node-config", "explicit.json", "ls"]
    env = {"MEIVA_NODE_CLIENT_CONFIG": "other.json"}
    assert node_connection(argv, env, user_home=tmp_path) == (argv, None)
    assert parse_args(argv).node_config == Path("explicit.json")


def test_environment_connection_is_used(tmp_path: Path) -> None:
    argv = [
        "agents",
        "timeline",
        "0190a000-0000-7000-8000-00000000f00d",
        "--after",
        "seq1:2",
    ]
    selected = node_connection(
        argv, {"MEIVA_NODE_CLIENT_CONFIG": "~/connection.json"}, user_home=tmp_path
    )
    assert selected is not None
    args = parse_args(selected[0], node_connection=selected[1])
    assert args.node_config == tmp_path / "connection.json"
    assert args.agent_id == UUID(argv[2])
    assert args.after == "seq1:2"


@pytest.mark.parametrize(
    "argv",
    [
        ["ls"],
        ["timeline", "2"],
        ["send", "2", "hello", "--new-operation"],
        ["label", "2", ""],
        ["questions", "2"],
        ["answer", "2", "--skip-all"],
    ],
)
def test_a_configured_node_home_uses_local_node(tmp_path: Path, argv: list[str]) -> None:
    token = _token(tmp_path / "meiva.token")
    env = {"MEIVA_NODE_HOME": str(tmp_path)}

    command = ["agents", *argv]
    connection = node_connection(command, env, user_home=tmp_path)
    assert connection == (command, LocalHostConnection(token, 8280))
    assert connection is not None
    args = parse_args(command, node_connection=connection[1])
    assert args.node_connection == connection[1]
    assert args.func.__name__ == "_h_node"


# meiva:note
# The Node gateway is the only server of these verbs, so a command with no connection is refused at
# parse time with how to name one, instead of falling back to a client of a retired server.
def test_no_node_token_is_a_usage_error_that_names_the_connection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = {"MEIVA_NODE_HOME": str(tmp_path)}
    argv = ["agents", "ls"]
    assert node_connection(argv, env, user_home=tmp_path) is None
    with pytest.raises(SystemExit, match="2"):
        _ = parse_args(argv)
    assert "--node-config" in capsys.readouterr().err


def _token(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("a" * 40)
    path.chmod(0o600)
    return path


def test_the_agent_host_home_token_is_found(tmp_path: Path) -> None:
    host = _token(tmp_path / ".meiva/host/meiva.token")
    argv = ["agents", "ls"]
    assert node_connection(argv, {}, user_home=tmp_path) == (
        argv,
        LocalHostConnection(host, 8280),
    )


def test_retired_legacy_token_files_are_not_host_tokens(tmp_path: Path) -> None:
    for name in ("node-gateway.token", "host-local.token", "cluster-peer.token"):
        _ = _token(tmp_path / ".meiva/host" / name)
    argv = ["agents", "ls"]
    assert node_connection(argv, {}, user_home=tmp_path) is None


def test_host_json_deploy_browser_port_uses_unified_meiva_token(tmp_path: Path) -> None:
    host_home = tmp_path / "host"
    token = _token(host_home / "meiva.token")
    _ = (host_home / "host.json").write_text(
        json.dumps(
            {
                "deploy": {
                    "python_bin": "/usr/bin/python3",
                    "uv_bin": "/usr/local/bin/uv",
                    "host_label": "com.meiva.agent-host",
                    "browser_port": 9123,
                    "host": {"browser_session_db": str(host_home / "state" / "sessions.sqlite3")},
                },
            }
        ),
        encoding="utf-8",
    )
    argv = ["agents", "ls"]
    assert node_connection(argv, {"MEIVA_NODE_HOME": str(host_home)}, user_home=tmp_path) == (
        argv,
        LocalHostConnection(token, 9123),
    )


def test_meiva_home_is_not_a_host_home(tmp_path: Path) -> None:
    meiva_home = tmp_path / "custom-meiva"
    _ = _token(meiva_home / "host/meiva.token")
    argv = ["agents", "ls"]
    assert node_connection(argv, {"MEIVA_HOME": str(meiva_home)}, user_home=tmp_path) is None


def test_a_tilde_node_home_expands_against_the_given_user_home(tmp_path: Path) -> None:
    token = _token(tmp_path / "hosts/alpha/meiva.token")
    argv = ["agents", "ls"]
    assert node_connection(argv, {"MEIVA_NODE_HOME": "~/hosts/alpha"}, user_home=tmp_path) == (
        argv,
        LocalHostConnection(token, 8280),
    )


@pytest.mark.parametrize("verb", ["get", "inbox", "restart", "transfer", "interrupt", "release"])
def test_the_retired_gateway_verbs_no_longer_parse(verb: str) -> None:
    with pytest.raises(SystemExit, match="2"):
        _ = parse_args(["agents", "--node-config", "explicit.json", verb, "2"])


def test_env_does_not_intercept_the_local_host_verbs(tmp_path: Path) -> None:
    argv = ["agents", "configure", "2", "--model", "m"]
    connection = node_connection(
        argv, {"MEIVA_NODE_CLIENT_CONFIG": "connection.json"}, user_home=tmp_path
    )
    assert connection is not None
    assert connection[1] is None
    assert "--node-config" not in connection[0]


@pytest.mark.parametrize("argv", [["ls"], ["get", "mac:machine::3"], ["runs", "mac:machine::3"]])
def test_schedules_use_the_same_node_connection(tmp_path: Path, argv: list[str]) -> None:
    token = _token(tmp_path / "meiva.token")
    command = ["schedules", *argv]
    assert node_connection(command, {"MEIVA_NODE_HOME": str(tmp_path)}, user_home=tmp_path) == (
        command,
        LocalHostConnection(token, 8280),
    )
    connection = node_connection(command, {"MEIVA_NODE_HOME": str(tmp_path)}, user_home=tmp_path)
    assert connection is not None
    args = parse_args(command, node_connection=connection[1])
    assert args.node_connection == connection[1]
    assert args.func.__name__ == "_h_schedules"


def test_schedules_without_a_node_connection_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["schedules", "ls"]
    assert node_connection(argv, {"MEIVA_NODE_HOME": str(tmp_path)}, user_home=tmp_path) is None
    with pytest.raises(SystemExit, match="2"):
        _ = parse_args(argv)
    assert "meiva schedules needs a Node gateway connection" in capsys.readouterr().err


@pytest.mark.parametrize("verb", ["create", "update", "verify", "restart", "enable", "cancel"])
def test_the_retired_schedule_verbs_no_longer_parse(verb: str) -> None:
    with pytest.raises(SystemExit, match="2"):
        _ = parse_args(["schedules", "--node-config", "explicit.json", verb, "x"])


def test_agents_label_parses_an_empty_text_as_a_clear() -> None:
    args = parse_args(["agents", "--node-config", "connection.json", "label", "9759", ""])
    assert (args.agents_cmd, args.agent_id, args.text) == ("label", 9759, "")


def test_host_launch_args_reject_removed_browser_token_file_flag(tmp_path: Path) -> None:
    parser = build_arg_parser(exit_on_error=False)
    with pytest.raises(
        argparse.ArgumentError, match="unrecognized arguments: --browser-token-file"
    ):
        _ = parser.parse_args(
            [
                "--home",
                str(tmp_path),
                "--config",
                str(tmp_path / "host.json"),
                "--browser-token-file",
                "x",
            ]
        )
