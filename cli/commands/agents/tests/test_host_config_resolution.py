from __future__ import annotations

import json
from pathlib import Path

from cli.commands.agents.node_client import _readable_host_config, runtime_arguments


def _argv(user_home: Path, env: dict[str, str] | None = None) -> str:
    return runtime_arguments(["meiva", "agents"], env or {}, user_home=user_home)[-1]


def test_fresh_home_defaults_to_host_json(tmp_path: Path) -> None:
    assert _argv(tmp_path) == str(tmp_path / ".meiva/host/host.json")


def test_node_json_is_used_while_it_is_the_only_config(tmp_path: Path) -> None:
    home = tmp_path / ".meiva/host"
    home.mkdir(parents=True)
    _ = (home / "node.json").write_text("{}", encoding="utf-8")
    assert _argv(tmp_path) == str(home / "node.json")
    _ = (home / "host.json").write_text("{}", encoding="utf-8")
    assert _argv(tmp_path) == str(home / "host.json")


def test_legacy_node_home_is_kept_when_it_is_the_only_home(tmp_path: Path) -> None:
    legacy = tmp_path / ".meiva-node"
    legacy.mkdir()
    _ = (legacy / "node.json").write_text("{}", encoding="utf-8")
    assert _argv(tmp_path) == str(legacy / "node.json")


def test_explicit_node_home_is_honored(tmp_path: Path) -> None:
    custom = tmp_path / "custom"
    custom.mkdir()
    _ = (custom / "host.json").write_text("{}", encoding="utf-8")
    assert _argv(tmp_path, {"MEIVA_NODE_HOME": str(custom)}) == str(custom / "host.json")


def test_host_json_path_reads_the_sibling_node_json(tmp_path: Path) -> None:
    _ = (tmp_path / "node.json").write_text(json.dumps({"port": 1}), encoding="utf-8")
    assert _readable_host_config(tmp_path / "host.json") == tmp_path / "node.json"
    _ = (tmp_path / "host.json").write_text(json.dumps({"port": 2}), encoding="utf-8")
    assert _readable_host_config(tmp_path / "host.json") == tmp_path / "host.json"
