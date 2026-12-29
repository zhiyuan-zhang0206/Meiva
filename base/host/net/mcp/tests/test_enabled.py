from pathlib import Path

import pytest

from base.host.net.mcp.enabled import (
    McpEnabledConfigError,
    local_config_path,
    read_enabled,
    set_mcp_enabled,
)


def test_set_mcp_enabled_preserves_other_entries(tmp_path: Path):
    set_mcp_enabled("fs", enabled=False, home=tmp_path)
    set_mcp_enabled("github", enabled=True, home=tmp_path)
    assert read_enabled(home=tmp_path) == {"fs": False, "github": True}


@pytest.mark.parametrize("content", ["", '{"mcp_servers":null}'])
def test_present_invalid_overlay_cannot_default_on_or_be_overwritten(
    tmp_path: Path, content: str
) -> None:
    overlay = local_config_path(home=tmp_path)
    overlay.write_text(content)
    with pytest.raises(McpEnabledConfigError):
        read_enabled(home=tmp_path)
    with pytest.raises(McpEnabledConfigError):
        set_mcp_enabled("fs", enabled=True, home=tmp_path)
    assert overlay.read_text() == content
