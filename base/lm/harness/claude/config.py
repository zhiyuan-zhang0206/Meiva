from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import tzinfo
from pathlib import Path

from base.lm.harness.session.mcp_server import StdioMcpServer

DEFAULT_MODEL = "claude-sonnet-5-6"
MIN_AUTOCOMPACT_TOKENS = 100_000


def claude_usage_command(executable: Path) -> tuple[str, ...]:
    """Build a headless usage probe with access to the CLI's existing login."""
    # /usage needs the built-in slash command and the stored login. Disable tools,
    # external MCP and settings so the probe can run without the user's extensions.
    return (
        str(executable),
        "-p",
        "/usage",
        "--output-format",
        "json",
        "--no-session-persistence",
        "--max-turns",
        "1",
        "--tools",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--setting-sources",
        "",
    )


def _validate_autocompact_tokens(tokens: int | None) -> None:
    if tokens is not None and (type(tokens) is not int or tokens < MIN_AUTOCOMPACT_TOKENS):
        raise ValueError(
            f"autocompact_tokens must be an integer >= {MIN_AUTOCOMPACT_TOKENS}, got {tokens!r}"
        )


def _validate_fallback_model(model: str | None) -> None:
    if model is not None and any(not part.strip() for part in model.split(",")):
        raise ValueError(
            "fallback_model must be a non-empty model name or comma-separated list of model names"
        )


# meiva:note
# Every bound here is a knob and its reason lives in the component doc — a limit
# without a stated reason is a defect, not a default. `DEFAULT_MODEL` is the full
# id from the model table of the CLI bundled with the SDK, never an alias, so an
# SDK upgrade cannot silently move the bridge onto another model.
# meiva:link base/lm/harness/claude/docs/claude.md
@dataclass(frozen=True, slots=True)
class BridgeConfig:
    cwd: Path
    model: str = DEFAULT_MODEL
    reasoning_effort: str | None = None
    cli_path: str | None = None
    tools: tuple[str, ...] | None = None
    permission_mode: str = "bypassPermissions"
    cancel_settle_seconds: float = 5.0
    # meiva:note
    # Grace after the CLI confirms an on-demand compaction for the `compact_boundary` event to arrive
    # on the stream. Both facts come from the CLI's stream but the result can precede the boundary;
    # after this grace a confirmed compaction without a boundary fails with `HarnessCompactError`.
    # meiva:link base/lm/harness/claude/docs/claude.md
    compact_boundary_seconds: float = 5.0
    max_buffered_events: int = 256
    max_buffer_size: int = 64 * 1024 * 1024
    # meiva:note
    # The zone the CLI process interprets a cron expression in: its own `TZ` when the launcher gives it
    # one, else the host process's local zone, which the CLI inherits. The launcher knows it and hands
    # it down as a value; None means unknown, and a one-shot cron is then not dated from its expression.
    # meiva:link base/lm/harness/claude/docs/background-tasks.md
    cron_timezone: tzinfo | None = None
    oom_score_adj: int | None = None
    new_session_id: str | None = None
    fork_session: bool = False
    system_prompt_append: str | None = None
    exclude_dynamic_system_prompt_sections: bool = False
    autocompact_tokens: int | None = None
    fallback_model: str | None = None
    mcp_servers: tuple[StdioMcpServer, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    denied_mcp_urls: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.oom_score_adj is not None and (
            type(self.oom_score_adj) is not int or not (0 <= self.oom_score_adj <= 1000)
        ):
            raise ValueError(
                f"oom_score_adj must be an integer between 0 and 1000, got {self.oom_score_adj!r}"
            )
        _validate_autocompact_tokens(self.autocompact_tokens)
        _validate_fallback_model(self.fallback_model)
        if (
            isinstance(self.max_buffer_size, bool)
            or not isinstance(self.max_buffer_size, int)
            or self.max_buffer_size <= 0
        ):
            raise ValueError("max_buffer_size must be a positive integer")
        if (
            isinstance(self.compact_boundary_seconds, bool)
            or not math.isfinite(self.compact_boundary_seconds)
            or self.compact_boundary_seconds <= 0
        ):
            raise ValueError("compact_boundary_seconds must be a finite positive number")
