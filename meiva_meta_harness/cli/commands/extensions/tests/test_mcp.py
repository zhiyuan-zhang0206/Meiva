"""`meiva mcp add/list/remove` — edit the machine MCP config at $MEIVA_HOME/mcp.json.
`unit_home` isolates ~/.meiva per test."""

import json
from pathlib import Path
from typing import cast

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.cli.commands.extensions.mcp import (
    cmd_mcp_add,
    cmd_mcp_list,
    cmd_mcp_remove,
)


def _config(home: Path) -> dict[str, object]:
    loaded = object_of(json.loads, (home / "mcp.json").read_text())
    assert is_object_dict(loaded)
    return loaded


def _servers(home: Path) -> dict[str, dict[str, object]]:
    return cast("dict[str, dict[str, object]]", _config(home)["mcpServers"])


def test_add_from_command_flags(unit_home: Path) -> None:
    assert cmd_mcp_add("bar", None, "uvx", ["server-bar"], ["TOKEN=abc"], home=unit_home) == 0
    assert _servers(unit_home)["bar"] == {
        "command": "uvx",
        "args": ["server-bar"],
        "env": {"TOKEN": "abc"},
    }


def test_add_merges_without_clobbering(unit_home: Path) -> None:
    cmd_mcp_add("a", None, "cmd-a", [], [], home=unit_home)
    cmd_mcp_add("b", None, "cmd-b", [], [], home=unit_home)
    servers = _servers(unit_home)
    assert set(servers) == {"a", "b"}


def test_add_rejects_both_forms(unit_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cmd_mcp_add("x", '{"command": "c"}', "c", [], [], home=unit_home) == 1
    assert "not both" in capsys.readouterr().err
    assert not (unit_home / "mcp.json").exists()


# ── parse-layer discipline: a malformed invocation never reaches command code ─


def test_list_reports_invalid_overlay_without_successful_disabled_listing(
    unit_home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    content = '{"mcp_servers":{"foo":{"enabled":[]}}}'
    assert cmd_mcp_add("foo", None, "npx", ["server-foo"], [], home=unit_home) == 0
    capsys.readouterr()
    (unit_home / "mcp_enabled.json").write_text(content)
    assert cmd_mcp_list(home=unit_home) == 1
    output = capsys.readouterr()
    assert "mcp_enabled.json" in output.err
    assert "[disabled]" not in output.out
    assert output.out == ""


def test_remove_machine_entry(unit_home: Path) -> None:
    cmd_mcp_add("foo", None, "npx", [], [], home=unit_home)
    assert cmd_mcp_remove("foo", home=unit_home) == 0
    assert _config(unit_home).get("mcpServers", {}) == {}


def test_remove_unknown_errors(unit_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cmd_mcp_remove("nope", home=unit_home) == 1
    assert "not a machine-config server" in capsys.readouterr().err
