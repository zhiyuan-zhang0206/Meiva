from __future__ import annotations

from pathlib import Path

from meiva_meta_harness.cli.commands.agents.node_client import runtime_arguments


def _argv(user_home: Path, env: dict[str, str] | None = None) -> str:
    return runtime_arguments(["meiva", "agents"], env or {}, user_home=user_home)[-1]


def test_fresh_home_defaults_to_host_json(tmp_path: Path) -> None:
    assert _argv(tmp_path) == str(tmp_path / ".meiva/host/host.json")


def test_explicit_node_home_is_honored(tmp_path: Path) -> None:
    custom = tmp_path / "custom"
    custom.mkdir()
    _ = (custom / "host.json").write_text("{}", encoding="utf-8")
    assert _argv(tmp_path, {"MEIVA_NODE_HOME": str(custom)}) == str(custom / "host.json")
