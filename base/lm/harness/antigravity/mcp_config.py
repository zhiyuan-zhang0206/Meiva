from __future__ import annotations

import json
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.session.mcp_server import matches_mcp_url

_CONFIG = "config"
_MCP_CONFIG = "mcp_config.json"
_APP_DATA = "antigravity-cli"


@contextmanager
def session_gemini_dir(
    home: Path,
    denied_urls: tuple[str, ...],
    new_directory: Callable[[], AbstractContextManager[str]],
) -> Generator[Path | None]:
    """Give ACP a private MCP config and keep its other settings and conversation store live."""
    gemini = home / ".gemini"
    config = gemini / _CONFIG
    filtered = _filtered_config(config / _MCP_CONFIG, denied_urls) if denied_urls else None
    if filtered is None:
        yield None
        return

    # ACP reads its user MCP file from --gemini-dir before it installs the session's servers.
    # Keep the app data at its native path so a later process can still resume this conversation.
    (gemini / _APP_DATA).mkdir(mode=0o700, exist_ok=True)
    with new_directory() as directory:
        projected = Path(directory)
        _link_entries(gemini, projected, except_name=_CONFIG)
        projected_config = projected / _CONFIG
        projected_config.mkdir()
        _link_entries(config, projected_config, except_name=_MCP_CONFIG)
        _ = (projected_config / _MCP_CONFIG).write_text(json.dumps(filtered), encoding="utf-8")
        yield projected


def _filtered_config(path: Path, denied_urls: tuple[str, ...]) -> dict[str, object] | None:
    try:
        document = object_of(json.loads, path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        # An absent or invalid file is also ignored by ACP (including an empty file).
        return None
    if not is_object_dict(document) or not is_object_dict(servers := document.get("mcpServers")):
        return None
    kept = {
        name: server
        for name, server in servers.items()
        if not (is_object_dict(server) and matches_mcp_url(server.get("serverUrl"), denied_urls))
    }
    return {**document, "mcpServers": kept} if len(kept) != len(servers) else None


def _link_entries(source: Path, target: Path, *, except_name: str) -> None:
    for entry in source.iterdir():
        if entry.name != except_name:
            (target / entry.name).symlink_to(entry)
