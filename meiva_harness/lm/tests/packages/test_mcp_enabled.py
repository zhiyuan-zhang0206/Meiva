from pathlib import Path

import pytest

from meiva.support.packages.mcp_enabled import (
    McpEnabledConfigError,
    local_config_path,
    read_enabled,
    set_mcp_enabled,
)


def test_set_mcp_enabled_preserves_other_entries(unit_home: Path):
    set_mcp_enabled("fs", enabled=False, home=unit_home)
    set_mcp_enabled("github", enabled=True, home=unit_home)
    assert read_enabled(home=unit_home) == {"fs": False, "github": True}


@pytest.mark.parametrize("content", ["", '{"mcp_servers":null}'])
def test_present_invalid_overlay_cannot_default_on_or_be_overwritten(
    unit_home: Path, content: str
) -> None:
    overlay = local_config_path(home=unit_home)
    overlay.write_text(content)
    with pytest.raises(McpEnabledConfigError):
        read_enabled(home=unit_home)
    with pytest.raises(McpEnabledConfigError):
        set_mcp_enabled("fs", enabled=True, home=unit_home)
    assert overlay.read_text() == content
