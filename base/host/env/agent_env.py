# meiva:note
# The environment variable that carries an agent's id to a child. It is not a Settings field: it is
# a process-bound carrier the launcher writes and the child boot consumes. An exec child's settings
# travel in its request file, not here.

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Literal

__all__ = [
    "AGENT_ID_ENV",
    "CHROME_MCP_SOCKET_ENV",
    "COMPUTER_MCP_SOCKET_ENV",
    "GATEWAY_URL_ENV",
    "HOMEBREW_PREFIXES",
    "HOST_NAME_ENV",
    "HOST_SCHEDULE_SDK_SOCKET_ENV",
    "HOST_SDK_SOCKET_ENV",
    "MACOS_GNU_BIN_DIRS",
    "MEIVA_HOME_ENV",
    "MEIVA_PYTHON_ENV",
    "MEIVA_PYTHON_EXECUTABLE_ENV",
    "ModelOverrides",
    "PromptCacheTtl",
    "built_from_values",
    "host_schedule_sdk_socket_from",
    "host_sdk_socket_from",
]

AGENT_ID_ENV = "MEIVA_AGENT_ID"
SCHEDULE_ID_ENV = "MEIVA_SCHEDULE_ID"
SCHEDULED_FOR_ENV = "MEIVA_SCHEDULED_FOR"
MEIVA_HOME_ENV = "MEIVA_HOME"
MEIVA_PYTHON_ENV = "MEIVA_PYTHON"
MEIVA_PYTHON_EXECUTABLE_ENV = "MEIVA_PYTHON_EXECUTABLE"

# meiva:note
# The two Homebrew prefixes in precedence order: Apple Silicon installs under `/opt/homebrew`,
# an Intel Mac under `/usr/local`, and a host can carry both — the native one must win over the
# other architecture's. A non-login shell reads only `~/.zshenv`, where neither is on PATH, so a
# host that resolved `fd` for its login shell could not resolve it for `ssh host fd`.
HOMEBREW_PREFIXES: tuple[str, ...] = ("/opt/homebrew", "/usr/local")

MACOS_GNU_BIN_DIRS: tuple[str, ...] = (
    "/opt/homebrew/opt/coreutils/libexec/gnubin",
    "/opt/homebrew/opt/gnu-sed/libexec/gnubin",
    "/opt/homebrew/opt/grep/libexec/gnubin",
    "/opt/homebrew/opt/findutils/libexec/gnubin",
    "/opt/homebrew/opt/gawk/libexec/gnubin",
    "/opt/homebrew/opt/gnu-tar/libexec/gnubin",
    "/usr/local/opt/coreutils/libexec/gnubin",
    "/usr/local/opt/gnu-sed/libexec/gnubin",
    "/usr/local/opt/grep/libexec/gnubin",
    "/usr/local/opt/findutils/libexec/gnubin",
    "/usr/local/opt/gawk/libexec/gnubin",
    "/usr/local/opt/gnu-tar/libexec/gnubin",
)


HOST_NAME_ENV = "MEIVA_MACHINE_NAME"
GATEWAY_URL_ENV = "MEIVA_NODE_GATEWAY_URL"
HOST_SDK_SOCKET_ENV = "MEIVA_HOST_SDK_SOCKET"
HOST_SCHEDULE_SDK_SOCKET_ENV = "MEIVA_HOST_SCHEDULE_SDK_SOCKET"
CHROME_MCP_SOCKET_ENV = "MEIVA_CHROME_MCP_SOCKET"
COMPUTER_MCP_SOCKET_ENV = "MEIVA_COMPUTER_MCP_SOCKET"


def host_sdk_socket_from(environ: Mapping[str, str]) -> str | None:
    return environ.get(HOST_SDK_SOCKET_ENV) or None


def host_schedule_sdk_socket_from(environ: Mapping[str, str]) -> str | None:
    return environ.get(HOST_SCHEDULE_SDK_SOCKET_ENV)


# meiva:note
# A frozen dataclass of `slice_type` holding `values` by field name. The values are `object` (a pin
# or a live default, already validated by the settings that produced it), and a constructor call
# cannot take them without naming `Any`, so the fields are set directly; like the constructor call
# it replaces, this does not re-validate them. The caller names every field.
def built_from_values[S](slice_type: type[S], values: Mapping[str, object]) -> S:
    built = object.__new__(slice_type)
    for name, value in values.items():
        object.__setattr__(built, name, value)
    return built


# How long Anthropic keeps a prompt-cache entry after its last use.
PromptCacheTtl = Literal["5m", "1h"]


@dataclass(frozen=True)
class ModelOverrides:
    llm_stream_ttft_timeout_seconds: float | None
    llm_stream_total_timeout_seconds: float | None
    llm_stream_inter_chunk_timeout_seconds: float | None
    reasoning_effort: str | None
    claude_thinking_budget_tokens: int | None
    auto_compact_fraction: float | None
    auto_compact_ceiling_tokens: int | None
    compact_reminder_fraction: float | None

    @classmethod
    def from_pins(cls, pins: Mapping[str, object] | None) -> ModelOverrides:
        raw = pins or {}
        return built_from_values(cls, {f.name: raw.get(f.name) for f in fields(cls)})
