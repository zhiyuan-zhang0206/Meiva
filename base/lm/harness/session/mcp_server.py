# meiva:note
# One stdio MCP server a harness CLI is asked to mount; each provider formats it its own way.
# meiva:link base/lm/harness/docs/harness.md

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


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
