import json
from pathlib import Path
from typing import Any

import pytest

import meiva.support.packages.mcp_config as cfg_mod
from base.host.system.hostport import Platform

# meiva:note
# The two platforms this module's cases choose between; they drive the branch a machine takes, so
# they are inputs, not this process's platform.
_MACOS = Platform(
    # meiva:note
    # host-ok: the two platforms this module's cases choose between; a value that must equal the one this process is observed on reads `Platform.current()` (`base/native_process/os_platform.py`)
    "darwin",
    "arm64",
    "/usr/bin/python3",
)
_LINUX = Platform(
    # meiva:note
    # host-ok: the two platforms this module's cases choose between; a value that must equal the one this process is observed on reads `Platform.current()` (`base/native_process/os_platform.py`)
    "linux",
    "x86_64",
    "/usr/bin/python3",
)


def _write(path: Path, servers: dict[str, dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def test_machine_config_path_uses_meiva_home(unit_home: Path) -> None:
    assert cfg_mod.machine_config_path(home=unit_home) == unit_home / "mcp.json"


def test_read_servers_empty_when_no_file(tmp_path: Path) -> None:
    assert cfg_mod.read_servers(tmp_path / "absent.json") == {}


def test_read_servers_empty_when_no_section(tmp_path: Path) -> None:
    p = tmp_path / "mcp.json"
    p.write_text(json.dumps({"other": {}}), encoding="utf-8")
    assert cfg_mod.read_servers(p) == {}


def test_read_servers_parses_section(tmp_path: Path) -> None:
    p = tmp_path / "mcp.json"
    _write(p, {"fs": {"command": "x"}, "github": {"command": "y"}})
    assert cfg_mod.read_servers(p) == {"fs": {"command": "x"}, "github": {"command": "y"}}


def test_read_servers_raises_on_bad_json(tmp_path: Path) -> None:
    p = tmp_path / "mcp.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(cfg_mod.MCPError, match="Failed to read"):
        cfg_mod.read_servers(p)


def test_read_servers_raises_when_section_not_dict(tmp_path: Path) -> None:
    p = tmp_path / "mcp.json"
    p.write_text(json.dumps({"mcpServers": [1, 2, 3]}), encoding="utf-8")
    with pytest.raises(cfg_mod.MCPError, match="mcpServers field is not a dict"):
        cfg_mod.read_servers(p)


def test_read_servers_raises_when_top_level_not_object(tmp_path: Path) -> None:
    p = tmp_path / "mcp.json"
    p.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    with pytest.raises(cfg_mod.MCPError, match="is not a JSON object"):
        cfg_mod.read_servers(p)


def test_read_servers_empty_when_section_null(tmp_path: Path) -> None:
    p = tmp_path / "mcp.json"
    p.write_text(json.dumps({"mcpServers": None}), encoding="utf-8")
    assert cfg_mod.read_servers(p) == {}


def test_a_home_plugin_directory_contributes_no_server(unit_home: Path) -> None:
    """There is no plugin layer: `$MEIVA_HOME/plugins/<name>/.mcp.json` is not loaded."""
    _write(unit_home / "plugins" / "stray" / ".mcp.json", {"stray": {"command": "x"}})
    assert "stray" not in cfg_mod.load_mcp_config(home=unit_home)


def test_load_has_only_the_repo_declared_servers_when_the_home_configures_none(
    unit_home: Path,
) -> None:
    repo_declared: dict[str, dict[str, object]] = {}
    for path in cfg_mod.builtin_mcp_paths():
        repo_declared.update(cfg_mod.read_servers(path))

    assert cfg_mod.load_mcp_config(include_disabled=True, home=unit_home) == repo_declared


def test_load_returns_machine_servers(unit_home: Path) -> None:
    _write(unit_home / "mcp.json", {"fs": {"command": "machine"}})
    assert cfg_mod.load_mcp_config(home=unit_home)["fs"] == {"command": "machine"}


def test_builtin_mcps_folder_surfaces_chrome(unit_home: Path) -> None:
    merged = cfg_mod.load_mcp_config(home=unit_home)
    assert "chrome" in merged
    assert merged["chrome"]["command"] == ".venv/bin/python"
    chrome_args = merged["chrome"]["args"]
    assert isinstance(chrome_args, list)
    assert "meiva_meta_harness.desktop.browser.mcp_wrapper" in chrome_args
    assert merged["chrome"]["requires"] == {"display": True}


def test_builtin_command_is_not_uv(unit_home: Path) -> None:
    for name, spec in cfg_mod.load_mcp_config(home=unit_home).items():
        assert spec["command"] != "uv", f"built-in {name} still launches via uv"


def test_machine_config_overrides_builtin(unit_home: Path) -> None:
    _write(unit_home / "mcp.json", {"chrome": {"command": "OVERRIDE"}})
    assert cfg_mod.load_mcp_config(home=unit_home)["chrome"] == {"command": "OVERRIDE"}


def test_a_directory_under_the_home_mcps_dir_contributes_no_server(unit_home: Path) -> None:
    """There is no installed-package layer: `$MEIVA_HOME/mcps/<name>/.mcp.json` is not loaded."""
    _write(unit_home / "mcps" / "stray" / ".mcp.json", {"stray": {"command": "x"}})
    assert "stray" not in cfg_mod.load_mcp_config(home=unit_home)


def test_server_cwd_builtin_is_repo_root(unit_home: Path) -> None:
    from base.paths import repo_root

    assert cfg_mod.server_cwd("chrome", home=unit_home) == repo_root()


def test_server_cwd_machine_entry_is_none(unit_home: Path) -> None:
    _write(unit_home / "mcp.json", {"solo": {"command": "npx"}})
    assert cfg_mod.server_cwd("solo", home=unit_home) is None


def test_server_cwd_machine_overriding_builtin_is_none(unit_home: Path) -> None:
    _write(unit_home / "mcp.json", {"chrome": {"command": "/abs/python"}})
    assert cfg_mod.server_cwd("chrome", home=unit_home) is None


def test_server_cwd_unknown_is_none(unit_home: Path) -> None:
    assert cfg_mod.server_cwd("nosuchserver", home=unit_home) is None


# meiva:note
# On a headless Linux host a probe-first order would report a missing display instead, so the
# declaration is validated on its own.
@pytest.mark.parametrize(
    "requires",
    [
        [],
        ["display"],
        "",
        "display",
        0,
        1,
        False,
        {"gpu": False},
        {"gpu": True},
        {"display": "false"},
        {"display": 1},
        {"unix_socket": True},
    ],
)
def test_invalid_requirements_fail_as_declarations(requires: object) -> None:
    with pytest.raises(cfg_mod.MCPError):
        cfg_mod.validate_requirements({"requires": requires})


@pytest.mark.parametrize("spec", [{}, {"requires": None}, {"requires": {}}])
def test_absent_requirements_are_empty(spec: dict[str, Any]) -> None:
    assert cfg_mod.validate_requirements(spec) == {}
