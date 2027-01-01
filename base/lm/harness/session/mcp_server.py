# meiva:note
# One stdio MCP server a harness CLI is asked to mount; each provider formats it its own way.
# meiva:link base/lm/harness/docs/harness.md

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True, slots=True)
class StdioMcpServer:
    name: str
    command: Path
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.name or not self.command.is_absolute():
            raise ValueError("a stdio MCP server requires a name and an absolute executable path")

    def as_wire(self) -> dict[str, object]:
        return {
            "name": self.name,
            "command": str(self.command),
            "args": list(self.args),
            "env": [{"name": name, "value": value} for name, value in self.env],
        }


def matches_mcp_url(value: object, urls: tuple[str, ...]) -> bool:
    """Match an HTTP endpoint independently of the configured MCP server name."""
    if not isinstance(value, str):
        return False
    return (endpoint := _endpoint(value)) is not None and any(
        endpoint == _endpoint(url) for url in urls
    )


def _endpoint(url: str) -> tuple[str, str, int, str] | None:
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not hostname:
        return None
    default_port = 443 if parsed.scheme == "https" else 80
    return (
        parsed.scheme,
        hostname.rstrip("."),
        default_port if port is None else port,
        parsed.path.rstrip("/"),
    )
