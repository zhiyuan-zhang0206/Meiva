from __future__ import annotations

from pathlib import Path

from services.agent_runner.host_deploy.contracts import HostLayout, resolve_host_config_path


def test_fresh_home_uses_host_json(tmp_path: Path) -> None:
    assert resolve_host_config_path(tmp_path) == tmp_path / "host.json"
    assert HostLayout(tmp_path).config_path == tmp_path / "host.json"


def test_legacy_node_json_is_read_while_it_is_the_only_config(tmp_path: Path) -> None:
    _ = (tmp_path / "node.json").write_text("{}", encoding="utf-8")
    assert resolve_host_config_path(tmp_path) == tmp_path / "node.json"
    assert HostLayout(tmp_path).config_path == tmp_path / "node.json"


def test_host_json_wins_when_both_exist(tmp_path: Path) -> None:
    _ = (tmp_path / "node.json").write_text("{}", encoding="utf-8")
    _ = (tmp_path / "host.json").write_text("{}", encoding="utf-8")
    assert resolve_host_config_path(tmp_path) == tmp_path / "host.json"
