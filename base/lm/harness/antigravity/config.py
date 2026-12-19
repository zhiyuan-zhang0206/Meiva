from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.background import (
    BACKGROUND_COMMAND_TTL_SECONDS,
    BACKGROUND_REPLY_SECONDS,
    DAEMON_COMMAND_TTL_SECONDS,
    SUBAGENT_SILENCE_SECONDS,
    UNBOUNDED_SCHEDULE_SECONDS,
)

# meiva:note
# Use the full model id from `agy models` for ACP session configuration.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
DEFAULT_MODEL = "gemini-4-neon-high"
MINIMUM_ACP_VERSION = (1, 5, 14)
# meiva:note
# Verified against the published `agy` binaries: 1.5.0, the first release with `agy acp`,
# dispatches a leading `/compact` prompt as the CLI's compaction command (1.5.14 through 1.6.1 do
# the same). The existing 1.5.14 startup gate keeps every started session above this floor.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
MINIMUM_COMPACT_VERSION = (1, 5, 0)
# meiva:note
# `agy acp` advertises and implements the standard ACP `session/fork` method from 1.5.23.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
MINIMUM_FORK_VERSION = (1, 5, 23)


def agent_version(initialized: dict[str, object]) -> str | None:
    info = initialized.get("agentInfo")
    version = info.get("version") if is_object_dict(info) else None
    return version if isinstance(version, str) else None


def _version_tuple(version: str | None) -> tuple[int, int, int] | None:
    match = (
        re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:\+.+)?", version) if isinstance(version, str) else None
    )
    return (
        None if match is None else (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    )


def require_steering_version(initialized: dict[str, object]) -> None:
    version = agent_version(initialized)
    parsed = _version_tuple(version)
    if parsed is None or parsed < MINIMUM_ACP_VERSION:
        minimum = ".".join(map(str, MINIMUM_ACP_VERSION))
        raise RuntimeError(
            f"lossless ACP steering requires agy {minimum} or later, got {version!r}"
        )


def require_compact_version(version: str | None) -> None:
    parsed = _version_tuple(version)
    if parsed is None or parsed < MINIMUM_COMPACT_VERSION:
        minimum = ".".join(map(str, MINIMUM_COMPACT_VERSION))
        raise RuntimeError(
            f"Antigravity context compaction over ACP requires agy {minimum} or later, got {version!r}"
        )


def _require_fork_version(initialized: dict[str, object]) -> str:
    version = agent_version(initialized)
    parsed = _version_tuple(version)
    if not isinstance(version, str) or parsed is None or parsed < MINIMUM_FORK_VERSION:
        minimum = ".".join(map(str, MINIMUM_FORK_VERSION))
        raise RuntimeError(f"ACP session/fork requires agy {minimum} or later, got {version!r}")
    return version


def _require_fork_capability(initialized: dict[str, object]) -> None:
    caps = initialized.get("agentCapabilities")
    session_caps = caps.get("sessionCapabilities") if is_object_dict(caps) else None
    fork = session_caps.get("fork") if is_object_dict(session_caps) else None
    if not is_object_dict(fork):
        version = agent_version(initialized)
        raise RuntimeError(
            f"agy {version!r} does not advertise ACP session/fork in "
            f"agentCapabilities.sessionCapabilities.fork"
        )


def require_fork_support(initialized: dict[str, object]) -> str:
    version = _require_fork_version(initialized)
    _require_fork_capability(initialized)
    return version


def resolve_antigravity_cli_model(model: str, reasoning_effort: str | None = None) -> str:
    if not reasoning_effort:
        return model
    base, _, effort = model.rpartition("-")
    return f"{base if effort in {'low', 'medium', 'high', 'xhigh'} else model}-{reasoning_effort}"


# meiva:note
# Everything the adapter decides about one `agy` process. Bounds carry their
# reason in the component doc; a limit without one is a defect.
@dataclass(frozen=True, slots=True)
class AntigravityConfig:
    cwd: Path
    model: str = DEFAULT_MODEL
    # meiva:note
    # An argv prefix rather than a program path, so a test can point the adapter
    # at a fake CLI without a shell.
    executable: tuple[str, ...] = ("agy",)
    # meiva:note
    # ACP permission requests default to rejection. Opting in delegates approval to agy.
    skip_permissions: bool = False
    require_output_attribution: bool = False
    extra_args: tuple[str, ...] = ()
    cancel_settle_seconds: float = 5.0
    startup_request_seconds: float = 30.0
    prompt_write_seconds: float = 5.0
    background_reply_seconds: float = BACKGROUND_REPLY_SECONDS
    max_buffered_events: int = 256
    descendant_rpc_concurrency: int = 4
    descendant_rpc_timeout_seconds: float = 1.5
    max_idle_descendant_probes: int = 8
    background_wait_probe_interval_seconds: float = 2.0
    # meiva:note
    # Upper bound for extending the foreground stall-watchdog silence floor for one explicit timed
    # `schedule(DurationSeconds=...)` call; defaults to `UNBOUNDED_SCHEDULE_SECONDS` (24h).
    max_schedule_timer_seconds: float = UNBOUNDED_SCHEDULE_SECONDS
    subagent_silence_seconds: float = SUBAGENT_SILENCE_SECONDS
    subagent_descendant_refresh_seconds: float = 5.0
    background_command_ttl_seconds: float = BACKGROUND_COMMAND_TTL_SECONDS
    daemon_command_ttl_seconds: float = DAEMON_COMMAND_TTL_SECONDS
    oom_score_adj: int | None = None

    def __post_init__(self) -> None:
        if self.oom_score_adj is not None and (
            type(self.oom_score_adj) is not int or not (0 <= self.oom_score_adj <= 1000)
        ):
            raise ValueError(
                f"oom_score_adj must be an integer between 0 and 1000, got {self.oom_score_adj!r}"
            )
        for name, count in (
            ("descendant_rpc_concurrency", self.descendant_rpc_concurrency),
            ("max_idle_descendant_probes", self.max_idle_descendant_probes),
        ):
            if type(count) is not int or count <= 0:
                raise ValueError(f"{name} must be a positive integer, got {count!r}")
        for name, seconds in (
            ("descendant_rpc_timeout_seconds", self.descendant_rpc_timeout_seconds),
            ("background_wait_probe_interval_seconds", self.background_wait_probe_interval_seconds),
            ("max_schedule_timer_seconds", self.max_schedule_timer_seconds),
            ("subagent_silence_seconds", self.subagent_silence_seconds),
            ("subagent_descendant_refresh_seconds", self.subagent_descendant_refresh_seconds),
            ("background_command_ttl_seconds", self.background_command_ttl_seconds),
            ("daemon_command_ttl_seconds", self.daemon_command_ttl_seconds),
        ):
            if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds <= 0:
                raise ValueError(f"{name} must be a finite positive number, got {seconds!r}")

    def command(self) -> tuple[str, ...]:
        permissions = ("--dangerously-skip-permissions",) if self.skip_permissions else ()
        return (*self.executable, "acp", *permissions, *self.extra_args)
