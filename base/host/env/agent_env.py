# meiva:note
# The environment variable that carries an agent's id to a child. It is not a Settings field: it is
# a process-bound carrier the launcher writes and the child boot consumes. An exec child's settings
# travel in its request file, not here.

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path

__all__ = [
    "AGENT_ID_ENV",
    "CHROME_MCP_SOCKET_ENV",
    "COMPUTER_MCP_SOCKET_ENV",
    "HARNESS_LAUNCH_ENV_KEYS",
    "HOMEBREW_PREFIXES",
    "HOST_PASSTHROUGH_KEYS",
    "HOST_SCHEDULE_SDK_SOCKET_ENV",
    "HOST_SCOPE_ENV_KEYS",
    "HOST_SDK_SOCKET_ENV",
    "MACOS_GNU_BIN_DIRS",
    "MEIVA_HOME_ENV",
    "MEIVA_PYTHON_ENV",
    "MEIVA_PYTHON_EXECUTABLE_ENV",
    "NETWORK_PROXY_KEYS",
    "SESSION_CREDENTIAL_KEYS",
    "TEMP_DIR_KEYS",
    "WEB_CREDENTIAL_NAMES",
    "ModelOverrides",
    "built_from_values",
    "host_schedule_sdk_socket_from",
    "host_sdk_socket_from",
    "session_child_env_keys",
    "temp_dir_of",
]

AGENT_ID_ENV = "MEIVA_AGENT_ID"
MEIVA_HOME_ENV = "MEIVA_HOME"
MEIVA_PYTHON_ENV = "MEIVA_PYTHON"
MEIVA_PYTHON_EXECUTABLE_ENV = "MEIVA_PYTHON_EXECUTABLE"

# meiva:note
# The two Homebrew prefixes in precedence order: Apple Silicon installs under `/opt/homebrew`,
# an Intel Mac under `/usr/local`, and a host can carry both — the native one must win over the
# other architecture's. A non-login shell reads only `~/.zshenv`, where neither is on PATH, so a
# host that resolved `fd` for its login shell could not resolve it for `ssh host fd` (#6433).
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


HOST_PASSTHROUGH_KEYS = frozenset({"DISPLAY", "WAYLAND_DISPLAY", "HOME", "USER", "LOGNAME"})
NETWORK_PROXY_KEYS = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    }
)
# meiva:note
# The closed environment allowlist the host hands its harness children: basic process and proxy
# facts, never credentials. Harness-specific launch facts (`MEIVA_HOME`, `MEIVA_MACHINE_NAME`,
# `TZ`, `MEIVA_HOST_SDK_SOCKET`) are added by the launcher that knows them; credentials are read
# from the host credentials file named by `host.json`.
HARNESS_LAUNCH_ENV_KEYS = NETWORK_PROXY_KEYS | frozenset(
    {
        "HOME",
        "PATH",
        "USER",
        "LOGNAME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TMPDIR",
    }
)
# meiva:note
# The keys that name a temp root, in the order a POSIX tool reads them. The same order is why
# `child_env` copies all three non-empty into every child dict: a caller holding that child mapping
# can then name the directory its child will use instead of asking `tempfile` for this process's
# answer.
TEMP_DIR_KEYS: tuple[str, ...] = ("TMPDIR", "TEMP", "TMP")
_TEMP_DIR_KEYS = frozenset(TEMP_DIR_KEYS)


# meiva:note
# The temp root a given environment names, and /tmp when it names none: that last case is the POSIX
# fallback every tool reads when no key is set, so it is a constant here rather than a read of this
# process's own environment.
def temp_dir_of(environ: Mapping[str, str]) -> Path:
    for key in TEMP_DIR_KEYS:
        value = environ.get(key)
        if value:
            return Path(value)
    return Path("/tmp")  # noqa: S108


HOST_SDK_SOCKET_ENV = "MEIVA_HOST_SDK_SOCKET"
HOST_SCHEDULE_SDK_SOCKET_ENV = "MEIVA_HOST_SCHEDULE_SDK_SOCKET"
CHROME_MCP_SOCKET_ENV = "MEIVA_CHROME_MCP_SOCKET"
COMPUTER_MCP_SOCKET_ENV = "MEIVA_COMPUTER_MCP_SOCKET"

# meiva:note
# The web-search credentials the host hands to harness CLI and MH exec/SDK child environments
# (the names `meiva.web` reads). Their values come from the host credentials file named by
# `host.json`, never from the host launch environment.
WEB_CREDENTIAL_NAMES = frozenset({"BRAVE_API_KEY", "DEEPSEEK_API_KEY", "JINA_API_KEY"})


def host_sdk_socket_from(environ: Mapping[str, str]) -> str | None:
    return environ.get(HOST_SDK_SOCKET_ENV) or None


def host_schedule_sdk_socket_from(environ: Mapping[str, str]) -> str | None:
    return environ.get(HOST_SCHEDULE_SDK_SOCKET_ENV)


_SESSION_DELIVERY_KEYS = frozenset(
    {
        "PATH",
        MEIVA_PYTHON_ENV,
        MEIVA_PYTHON_EXECUTABLE_ENV,
        HOST_SDK_SOCKET_ENV,
        CHROME_MCP_SOCKET_ENV,
        COMPUTER_MCP_SOCKET_ENV,
    }
)

# meiva:note
# Credentials a session child never inherits, whatever its parent happens to carry (task #5864,
# 405 ruling 2026-10-30).
#
# A pty session's environment is the pty-sessions service's own environment plus the caller's
# overlay, so every secret the service inherits reaches every shell child - a schedule script, an
# agent shell, a watcher. Measured 2026-10-30 on the gateway home: a schedule script saw 107
# MEIVA_* keys including the cluster secret, the Cloudflare token, retired channel secrets and the
# redis passwords, none of which any schedule job reads.
#
# Rule: a credential this list names is read from the file that holds it, never carried in a
# child's environment. (The host delivers only the names a child needs in its launch spec, such as
# the web-search keys to harness/SDK children; the generic session child set stays credential-free.)
#
# `MEIVA_DB_URL` and `MEIVA_REDIS_URL` are deliberately NOT here: they also carry a password, but
# they are the operator's psql/redis-cli channel for a live session, and stripping them would
# break diagnosis on every host. They are the first candidates of the second step.
SESSION_CREDENTIAL_KEYS = frozenset(
    {
        "MEIVA_ALERTS_WEBHOOK_TOKEN",
        "MEIVA_CF_API_TOKEN",
        "MEIVA_CLUSTER_SECRET",
        "MEIVA_FEISHU_APP_SECRET",
        "MEIVA_REDIS_ADMIN_PASSWORD",
        "MEIVA_REDIS_PASSWORD",
        "MEIVA_TELEGRAM_BOT_TOKEN",
    }
)


# meiva:note
# The host-scoped environment keys a daemon/session child may inherit. These are the launch
# environment's per-host facts: the machine identity and capability flags, per-unit health ports,
# and the daemon/tool locations a session child needs. Cluster-scoped and agent-scoped values
# never ride a session child; the launcher delivers them instead.
HOST_SCOPE_ENV_KEYS = frozenset(
    {
        "MEIVA_AGENT_HOST_HEALTH_PORT",
        "MEIVA_AGENT_HOST_MEMORY_MAX_MB",
        "MEIVA_AGENT_HOST_MEMORY_SWAP_MAX_MB",
        "MEIVA_BROWSER_ORIGINS",
        "MEIVA_BROWSER_REACH_PROBE_INTERVAL_S",
        "MEIVA_BROWSER_REACH_TIMEOUT_S",
        "MEIVA_CHROME_BINARY",
        "MEIVA_CROSS_MACHINE_TRANSFER_BACKEND",
        "MEIVA_DATA_PLANE_HOST",
        "MEIVA_EMBEDDINGGEMMA_BIND_HOST",
        "MEIVA_EMBEDDINGGEMMA_CACHE_DIR",
        "MEIVA_EMBEDDINGGEMMA_DEVICE",
        "MEIVA_EMBEDDINGGEMMA_LITERT_PATH",
        "MEIVA_EMBEDDINGGEMMA_MAX_INPUT_LENGTH",
        "MEIVA_EMBEDDINGGEMMA_MODEL_PATH",
        "MEIVA_EMBEDDINGGEMMA_PYTHON",
        "MEIVA_EXEC_OOM_SCORE_ADJ",
        "MEIVA_FRONTEND_HEALTHCHECK_URL",
        "MEIVA_GATEWAY_HEALTH_URL",
        "MEIVA_GATEWAY_PIDFILE",
        "MEIVA_GATEWAY_PORT",
        "MEIVA_GATEWAY_URL",
        "MEIVA_HARNESS_HIDDEN_OOM_SCORE_ADJ",
        "MEIVA_HARNESS_OOM_SCORE_ADJ",
        "MEIVA_MACHINE_DESCRIPTION",
        "MEIVA_MACHINE_HOST",
        "MEIVA_MACHINE_NAME",
        "MEIVA_MACHINE_SERVE_AGENT_RUNNER",
        "MEIVA_MACHINE_SERVE_GATEWAY",
        "MEIVA_MEMORY_INDEXER_HEALTH_PORT",
        "MEIVA_MEMORY_RERANK_CANDIDATES",
        "MEIVA_MEMORY_RERANK_MODEL",
        "MEIVA_MEMORY_SEARCH_ACQUIRE_TIMEOUT_SECONDS",
        "MEIVA_MEMORY_SEARCH_BACKEND_DEADLINE_GRACE_SECONDS",
        "MEIVA_MEMORY_SEARCH_DATA_DIR",
        "MEIVA_MEMORY_SEARCH_DEADLINE_SECONDS",
        "MEIVA_MEMORY_SEARCH_MAX_BATCH_ROWS",
        "MEIVA_MEMORY_SEARCH_MAX_CONCURRENCY",
        "MEIVA_MEMORY_SEARCH_PIDFILE",
        "MEIVA_OPS_CONCURRENCY",
        "MEIVA_PERMISSIONS_HELPER_ARTIFACT_DIR",
        "MEIVA_PERMISSIONS_HELPER_ENABLED",
        "MEIVA_PERMISSIONS_HELPER_SPAWN",
        "MEIVA_PROJECT_ROOT",
        "MEIVA_REQUIRE_GITHUB_PR",
        "MEIVA_RESTORE_DRILL_IO_MIB_PER_S",
        "MEIVA_REWRITE_RETIRE_AFTER_FAILURES",
        "MEIVA_SERVICE_PATH",
    }
)


def session_child_env_keys() -> frozenset[str]:
    return (
        HOST_SCOPE_ENV_KEYS
        | {MEIVA_HOME_ENV}
        | HOST_PASSTHROUGH_KEYS
        | _TEMP_DIR_KEYS
        | NETWORK_PROXY_KEYS
        | _SESSION_DELIVERY_KEYS
        | WEB_CREDENTIAL_NAMES
    )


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
