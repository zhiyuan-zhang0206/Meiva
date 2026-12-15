from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest

from cli.parsers import node_connection, parse_args


def test_explicit_connection_wins(tmp_path: Path) -> None:
    argv = ["agents", "--node-config", "explicit.json", "ls"]
    env = {"MEIVA_NODE_CLIENT_CONFIG": "other.json"}
    assert node_connection(argv, env, user_home=tmp_path) == (argv, None)
    assert parse_args(argv).node_config == Path("explicit.json")


def test_environment_connection_is_used_without_stand_down(tmp_path: Path) -> None:
    argv = ["agents", "timeline", "0190a000-0000-7bfc-84bd-d69b4186f240", "--after-id", "2"]
    selected = node_connection(
        argv, {"MEIVA_NODE_CLIENT_CONFIG": "~/node.json"}, user_home=tmp_path
    )
    assert selected is not None
    args = parse_args(selected[0], node_token_file=selected[1])
    assert args.node_config == tmp_path / "node.json"
    assert args.agent_id == UUID(argv[2])
    assert args.after_id == 2


@pytest.mark.parametrize(
    "argv",
    [["ls"], ["timeline", "2"], ["send", "2", "hello", "--source", "user", "--new-operation"]],
)
def test_stood_down_host_uses_local_node(tmp_path: Path, argv: list[str]) -> None:
    legacy = tmp_path / "legacy"
    marker = legacy / "run/meiva-root/stand-down.json"
    marker.parent.mkdir(parents=True)
    _ = marker.write_text("{}")
    token = tmp_path / "node-gateway.token"
    _ = token.write_text("a" * 40)
    token.chmod(0o600)
    env = {"MEIVA_HOME": str(legacy), "MEIVA_NODE_HOME": str(tmp_path)}

    command = ["agents", *argv]
    assert node_connection(command, env, user_home=tmp_path) == (command, token)
    args = parse_args(command, node_token_file=token)
    assert args.node_token_file == token
    assert args.func.__name__ == "run_node_command"


def test_no_node_token_retains_legacy_dispatch(tmp_path: Path) -> None:
    marker = tmp_path / ".meiva/run/meiva-root/stand-down.json"
    marker.parent.mkdir(parents=True)
    marker.touch()
    env = {"MEIVA_NODE_HOME": str(tmp_path)}
    argv = ["agents", "ls"]
    assert node_connection(argv, env, user_home=tmp_path) is None
    assert parse_args(argv).func.__name__ == "_h_agents_ls"


def test_standard_token_requires_stand_down(tmp_path: Path) -> None:
    token = tmp_path / ".meiva-node/node-gateway.token"
    token.parent.mkdir()
    _ = token.write_text("a" * 40)
    token.chmod(0o600)
    argv = ["agents", "ls"]
    assert node_connection(argv, {}, user_home=tmp_path) is None
    marker = tmp_path / ".meiva/run/meiva-root/stand-down.json"
    marker.parent.mkdir(parents=True)
    marker.touch()
    assert node_connection(argv, {}, user_home=tmp_path) == (argv, token)


def test_explicit_node_config_on_unsupported_command_remains_an_error() -> None:
    with pytest.raises(SystemExit, match="2"):
        _ = parse_args(["agents", "--node-config", "explicit.json", "get", "2"])


def test_env_does_not_intercept_other_agents_commands(tmp_path: Path) -> None:
    argv = ["agents", "get", "2"]
    assert (
        node_connection(argv, {"MEIVA_NODE_CLIENT_CONFIG": "node.json"}, user_home=tmp_path) is None
    )
