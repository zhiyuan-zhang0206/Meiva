# meiva:note
# Session value types and the pure helpers over them.

from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict

AGENT_SHELL_RE = re.compile(r"-agent-(\d+)-shell-(\d+)(?:-(.+))?$")


class ShellInfo(BaseModel):
    """One live persistent-shell session of an agent — a session named
    `…-agent-<id>-shell-<sid>[-<name>]`. `id` is the agent-local session id
    (the int the agent uses to drive it); `name` is the optional slug label
    (a watcher carries the conventional name "watcher"), None when unnamed.
    The agent's own process session has no `-shell-` segment and is excluded.

    `created_at` / `uptime_seconds` come from the session record (the launch
    epoch, resolved to the cluster timezone); `expires_at` is the TTL deadline,
    None when the session has no TTL."""

    model_config = ConfigDict(frozen=True)

    id: int
    name: str | None = None
    created_at: datetime | None = None
    uptime_seconds: int = 0
    expires_at: datetime | None = None


class SessionInfo(BaseModel):
    """A single live session entry — name, creation time, uptime seconds."""

    model_config = ConfigDict(frozen=True)

    name: str
    created_at: datetime | None = None
    uptime_seconds: int = 0


# meiva:note
# Split terminal output into lines and trim blank padding at both extremes.
#
# A cursor-addressed TUI's pyte scrollback is dominated by blank rows (each full-screen redraw
# scrolls cleared rows into the history), so a plain tail can open with dozens of empty
# lines; trailing blank screen rows below the last line of a short session did the mirror-image
# damage. Blank padding at the extremes is never meaningful output; interleaved blanks are
# preserved.
def trim_captured_lines(captured: str) -> list[str]:
    captured_lines = captured.splitlines()
    while captured_lines and not captured_lines[0].strip():
        captured_lines.pop(0)
    while captured_lines and not captured_lines[-1].strip():
        captured_lines.pop()
    return captured_lines
