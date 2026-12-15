from __future__ import annotations

from dataclasses import dataclass, field
from datetime import tzinfo
from pathlib import Path

from base.lm.harness.claude.auth import AuthConfig

DEFAULT_MODEL = "claude-sonnet-5-5"


# meiva:note
# Every bound here is a knob and its reason lives in the component doc — a limit
# without a stated reason is a defect, not a default. `DEFAULT_MODEL` is the full
# id from the model table of the CLI bundled with the SDK, never an alias, so an
# SDK upgrade cannot silently move the bridge onto another model.
# meiva:link base/lm/harness/claude/docs/claude.md
@dataclass(frozen=True, slots=True)
class LocalMcpTools:
    name: str
    command: Path
    arguments: tuple[str, ...]
    environment: tuple[tuple[str, str], ...]
    allowed: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BridgeConfig:
    cwd: Path
    model: str = DEFAULT_MODEL
    reasoning_effort: str | None = None
    cli_path: str | None = None
    tools: tuple[str, ...] | None = None
    permission_mode: str = "bypassPermissions"
    auth: AuthConfig = field(default_factory=AuthConfig)
    cancel_settle_seconds: float = 5.0
    max_buffered_events: int = 256
    max_buffer_size: int = 64 * 1024 * 1024
    # meiva:note
    # The zone the CLI process interprets a cron expression in: its own `TZ` when the launcher gives it
    # one, else the host process's local zone, which the CLI inherits. The launcher knows it and hands
    # it down as a value; None means unknown, and a one-shot cron is then not dated from its expression.
    # meiva:link base/lm/harness/claude/docs/background-tasks.md
    cron_timezone: tzinfo | None = None
    otlp_endpoint: str | None = None
    agent_id: int | None = None
    trace_enabled: bool = False
    oom_score_adj: int | None = None
    new_session_id: str | None = None
    system_prompt_append: str | None = None
    local_mcp: LocalMcpTools | None = None
    allowed_tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.oom_score_adj is not None and (
            type(self.oom_score_adj) is not int or not (0 <= self.oom_score_adj <= 1000)
        ):
            raise ValueError(
                f"oom_score_adj must be an integer between 0 and 1000, got {self.oom_score_adj!r}"
            )
        if (
            isinstance(self.max_buffer_size, bool)
            or not isinstance(self.max_buffer_size, int)
            or self.max_buffer_size <= 0
        ):
            raise ValueError("max_buffer_size must be a positive integer")
