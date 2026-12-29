import json
from pathlib import Path

import pytest

import base.host.net.mcp.config as cfg_mod
from base.host.net.mcp.transport import MCPError


def _write(path: Path, servers: dict[str, dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def test_read_servers_raises_on_bad_json(tmp_path: Path) -> None:
    p = tmp_path / "mcp.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(MCPError, match="Failed to read"):
        cfg_mod.read_servers(p)


def test_read_servers_raises_when_section_not_dict(tmp_path: Path) -> None:
    p = tmp_path / "mcp.json"
    p.write_text(json.dumps({"mcpServers": [1, 2, 3]}), encoding="utf-8")
    with pytest.raises(MCPError, match="mcpServers field is not a dict"):
        cfg_mod.read_servers(p)


def test_a_home_plugin_directory_contributes_no_server(tmp_path: Path) -> None:
    """There is no plugin layer: `$MEIVA_HOME/plugins/<name>/.mcp.json` is not loaded."""
    _write(tmp_path / "plugins" / "stray" / ".mcp.json", {"stray": {"command": "x"}})
    assert "stray" not in cfg_mod.load_mcp_config(home=tmp_path)


def test_machine_config_overrides_builtin(tmp_path: Path) -> None:
    _write(tmp_path / "mcp.json", {"chrome": {"command": "OVERRIDE"}})
    assert cfg_mod.load_mcp_config(home=tmp_path)["chrome"] == {"command": "OVERRIDE"}


def test_server_cwd_builtin_is_repo_root(tmp_path: Path) -> None:
    from base.paths import repo_root

    assert cfg_mod.server_cwd("chrome", home=tmp_path) == repo_root()


def test_server_cwd_machine_overriding_builtin_is_none(tmp_path: Path) -> None:
    _write(tmp_path / "mcp.json", {"chrome": {"command": "/abs/python"}})
    assert cfg_mod.server_cwd("chrome", home=tmp_path) is None


# meiva:note
# On a headless Linux host a probe-first order would report a missing display instead, so the
# declaration is validated on its own.
def test_invalid_requirements_fail_as_declarations() -> None:
    requires = {"display": "false"}
    with pytest.raises(MCPError):
        cfg_mod.validate_requirements({"requires": requires})
