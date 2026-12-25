from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from base.host.boundary.options import options
from meiva_meta_harness.cli.parsers import node_connection, parse_args
from meiva_meta_harness.host.host_bootstrap import LocalHostConnection


@dataclass(frozen=True)
class _NodeArgs:
    node_connection: LocalHostConnection | None
    func: Callable[[argparse.Namespace], int]


@dataclass(frozen=True)
class _VisibilityArgs:
    agents_cmd: str
    as_json: bool
    agent_ids: list[object]


def test_a_configured_node_home_uses_local_node(
    tmp_path: Path,
) -> None:
    argv = ["send", "2", "hello", "--new-operation"]
    token = _token(tmp_path / "meiva.token")
    _host_json(tmp_path)
    env = {"MEIVA_NODE_HOME": str(tmp_path)}

    command = ["agents", *argv]
    connection = node_connection(command, env, user_home=tmp_path)
    assert connection == (command, LocalHostConnection(token, 8280))
    assert connection is not None
    args = parse_args(command, node_connection=connection[1])
    parsed = options(args, _NodeArgs)
    assert parsed.node_connection == connection[1]
    assert parsed.func.__name__ == "_h_node"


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
    assert "MEIVA_NODE_HOME" in capsys.readouterr().err


def _token(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("a" * 40)
    path.chmod(0o600)
    return path


def _host_json(home: Path, *, browser_port: int = 8280) -> None:
    deploy = {
        "python_bin": "/usr/bin/python3",
        "uv_bin": "/usr/local/bin/uv",
        "host_label": "meiva.agent-host",
        "browser_port": browser_port,
        "host": {"browser_session_db": str(home / "state" / "sessions.sqlite3")},
    }
    _ = (home / "host.json").write_text(json.dumps({"deploy": deploy}), encoding="utf-8")


# With no connection there is nothing to send a request on: a port is never guessed.
def test_a_home_without_host_json_is_refused_before_any_request(tmp_path: Path) -> None:
    _ = _token(tmp_path / "meiva.token")
    with pytest.raises(ValueError, match="host\\.json"):
        _ = node_connection(
            ["agents", "ls"], {"MEIVA_NODE_HOME": str(tmp_path)}, user_home=tmp_path
        )


def test_the_agent_host_home_token_is_found(tmp_path: Path) -> None:
    host = _token(tmp_path / ".meiva/host/meiva.token")
    _host_json(tmp_path / ".meiva/host")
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
    _host_json(host_home, browser_port=9123)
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


def test_local_host_verbs_take_no_node_connection(tmp_path: Path) -> None:
    argv = ["agents", "configure", "2", "--model", "m"]
    connection = node_connection(argv, {}, user_home=tmp_path)
    assert connection is not None
    assert connection[1] is None


@pytest.mark.parametrize("verb", ["hide", "unhide"])
def test_agents_visibility_verbs_parse_multiple_targets_and_json(verb: str, tmp_path: Path) -> None:
    token = _token(tmp_path / "meiva.token")
    _host_json(tmp_path)
    target_uuid = "0198c1a0-0000-7000-8000-000000000001"
    argv = ["agents", verb, "9126", target_uuid, "--json"]
    connection = node_connection(argv, {"MEIVA_NODE_HOME": str(tmp_path)}, user_home=tmp_path)
    assert connection == (argv, LocalHostConnection(token, 8280))
    assert connection is not None
    args = parse_args(argv, node_connection=connection[1])
    parsed = options(args, _VisibilityArgs)
    assert parsed.agents_cmd == verb
    assert parsed.as_json is True
    assert [str(item) for item in parsed.agent_ids] == ["9126", target_uuid]

    with pytest.raises(SystemExit, match="2"):
        _ = parse_args(["agents", verb], node_connection=connection[1])
