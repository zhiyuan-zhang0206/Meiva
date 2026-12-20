# meiva:note
# The one process-environment owner: every host-launched or host-spawned process kind has a closed
# recipe row in the table below, and the builder copies only that row's OS keys and validated launch
# facts. No child copies its parent's environment and no credential value ever rides a child
# environment. `base/host/credentials.py` owns the strict file reader; Meiva-owned children read the
# file in place, and external CLIs receive zero credential environment and have their own ambient
# auth/config-dir variables removed or blanked.
#
# The closed `ProcessKind` vocabulary and the process-lifecycle columns (`Lifecycle`) are
# owned by `base/host/env/process_lifecycle.py`; effect helpers execute those plans in
# `base/host/env/lifecycle.py`.
# meiva:link docs/conventions/data/reachability-and-credentials.md

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Final

from base.host.env import process_lifecycle as _process_lifecycle
from base.host.env.agent_env import (
    AGENT_ID_ENV,
    CHROME_MCP_SOCKET_ENV,
    COMPUTER_MCP_SOCKET_ENV,
    GATEWAY_URL_ENV,
    HOST_NAME_ENV,
    HOST_SCHEDULE_SDK_SOCKET_ENV,
    HOST_SDK_SOCKET_ENV,
    MEIVA_HOME_ENV,
    MEIVA_PYTHON_ENV,
    MEIVA_PYTHON_EXECUTABLE_ENV,
    SCHEDULE_ID_ENV,
    SCHEDULED_FOR_ENV,
)
from base.host.env.credential_contract import CREDENTIAL_NAMES
from base.host.env.harness_paths import harness_child_path, harness_unit_path
from base.host.env.process_lifecycle import (
    DEPLOY_GIT_TIMEOUT_S,
    DEPLOY_PREFLIGHT_TIMEOUT_S,
    DEPLOY_TIMEOUTS,
    DEPLOY_UV_PNPM_TIMEOUT_S,
    EXTERNAL_HARNESSES,
    DeployOperation,
    DurableRecord,
    FdLimit,
    Group,
    HostDeath,
    Lifecycle,
    RestartOwner,
    SpawnPlan,
    StdioTarget,
    StopPlan,
    StopReason,
    StopRequest,
    StopSpec,
    StopTarget,
    TimeoutPolicy,
    UnitPolicy,
    deploy_timeout_s,
    fd_limit,
    lifecycle_for,
    spawn_plan,
    stop_plan,
    unit_lifecycle,
)
from base.paths.home import home_from_env
from base.paths.host_home import HOST_HOME_ENV, host_home

__all__ = [
    "BASE_OS_KEYS",
    "DEPLOY_GIT_TIMEOUT_S",
    "DEPLOY_PREFLIGHT_TIMEOUT_S",
    "DEPLOY_TIMEOUTS",
    "DEPLOY_UV_PNPM_TIMEOUT_S",
    "EXTERNAL_HARNESSES",
    "EXTERNAL_OS_KEYS",
    "FORBIDDEN_ENV_NAMES",
    "NETWORK_PROXY_KEYS",
    "DeployOperation",
    "DurableRecord",
    "FdLimit",
    "Group",
    "HostDeath",
    "Lifecycle",
    "ProcessHomes",
    "ProcessRecipe",
    "RestartOwner",
    "SpawnPlan",
    "StdioTarget",
    "StopPlan",
    "StopReason",
    "StopRequest",
    "StopSpec",
    "StopTarget",
    "TimeoutPolicy",
    "UnitPolicy",
    "agent_auth_env_names",
    "closed_cli_environment",
    "deploy_timeout_s",
    "external_cli_base_environment",
    "fd_limit",
    "lifecycle_for",
    "probe_environment",
    "process_environment",
    "spawn_plan",
    "stop_plan",
    "unit_lifecycle",
    "with_launch_facts",
]


# ── OS-mechanics keys ────────────────────────────────────────────────────────

# meiva:note
# The non-secret process-mechanics keys every closed recipe may copy when the launcher carries them:
# temp roots, timezone, locale, the account identity, display sockets, TLS bundle and the machine's
# proxy spellings. PATH is handled by the row's `path` policy, HOME is always the supplied user home.
TEMP_DIR_KEYS: Final[tuple[str, ...]] = ("TMPDIR", "TEMP", "TMP")
NETWORK_PROXY_KEYS: Final[frozenset[str]] = frozenset(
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
OS_PASSTHROUGH_KEYS: Final[frozenset[str]] = frozenset(
    {"DISPLAY", "WAYLAND_DISPLAY", "USER", "LOGNAME", "SSH_AUTH_SOCK"}
)
BASE_OS_KEYS: Final[frozenset[str]] = (
    frozenset(TEMP_DIR_KEYS)
    | frozenset(
        {
            "TZ",
            "LANG",
            "LC_ALL",
            "LC_CTYPE",
            "SSL_CERT_FILE",
            "REQUESTS_CA_BUNDLE",
        }
    )
    | OS_PASSTHROUGH_KEYS
    | NETWORK_PROXY_KEYS
)
# meiva:note
# Provider CLI login state and desktop/XDG settings live under these keys (finding 5); external
# CLI/probe rows copy them so a Linux/desktop CLI sees the same login and settings as the user's
# own shell.
XDG_DBUS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "DBUS_SESSION_BUS_ADDRESS",
    }
)
EXTERNAL_OS_KEYS: Final[frozenset[str]] = BASE_OS_KEYS | XDG_DBUS_KEYS


@dataclass(frozen=True, slots=True)
class ProcessHomes:
    """The three distinct homes every recipe takes as values: account, host and Meiva."""

    user_home: Path
    host_home: Path
    meiva_home: Path

    @classmethod
    def from_environment(cls, environ: Mapping[str, str], *, user_home: Path) -> ProcessHomes:
        return cls(
            user_home=user_home,
            host_home=host_home(environ, user_home=user_home),
            meiva_home=home_from_env(environ, user_home=user_home),
        )


class PathMode(StrEnum):
    UNCHANGED = "unchanged"
    HARNESS_CHILD = "harness_child"
    UNIT = "unit"


class CredentialSourceKind(StrEnum):
    NONE = "none"
    HOST_FILE = "host_file"
    ARGV_PATH = "argv_path"


class FactKind(StrEnum):
    OPTIONAL_PORT = "optional_port"
    TEXT = "text"
    PATH = "path"
    PATH_LIST = "path_list"
    INTEGER = "integer"


@dataclass(frozen=True, slots=True)
class LaunchFact:
    name: str
    fact_kind: FactKind = FactKind.TEXT
    required: bool = True


# meiva:note
# How one external CLI treats its own ambient-auth and config-dir variables. `blank` is for CLIs
# that read presence as absence-or-set and whose SDK merges the parent environment under the given
# mapping (Claude: an empty value means unset); `remove` is for CLIs whose child sees only the
# explicit mapping and for which an empty variable still counts as present (Codex, Antigravity).
@dataclass(frozen=True, slots=True)
class AgentAuthEnv:
    blank: tuple[str, ...] = ()
    remove: tuple[str, ...] = ()
    closes_parent: bool = False

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.blank, *self.remove)))


# meiva:note
# The per-CLI ambient-auth and config-dir override names (finding 5). Antigravity's list is verified
# from its shipped CLI strings: GEMINI_API_KEY / GOOGLE_API_KEY select API-key mode, ADC mode is
# selected by GOOGLE_APPLICATION_CREDENTIALS plus AGY_ADC_AUTH, and GOOGLE_GEMINI_BASE_URL redirects
# that API-key client.
AGENT_AUTH_ENV: Final[Mapping[str, AgentAuthEnv]] = MappingProxyType(
    {
        "claude_code": AgentAuthEnv(
            blank=(
                "ANTHROPIC_API_KEY",
                "ANTHROPIC_AUTH_TOKEN",
                "CLAUDE_CODE_OAUTH_TOKEN",
                "ANTHROPIC_CUSTOM_HEADERS",
                "ANTHROPIC_WORKSPACE_ID",
                "CLAUDE_CONFIG_DIR",
                "CLAUDECODE",
            ),
            closes_parent=True,
        ),
        "codex": AgentAuthEnv(
            remove=(
                "OPENAI_API_KEY",
                "CODEX_API_KEY",
                "CODEX_ACCESS_TOKEN",
                "CODEX_HOME",
            )
        ),
        "antigravity": AgentAuthEnv(
            remove=(
                "GEMINI_API_KEY",
                "GOOGLE_API_KEY",
                "GOOGLE_APPLICATION_CREDENTIALS",
                "AGY_ADC_AUTH",
                "GOOGLE_GEMINI_BASE_URL",
            )
        ),
    }
)
_EMPTY_AUTH_ENV: Final[Mapping[str, AgentAuthEnv]] = MappingProxyType({})
_AUTH_ENV_NAMES: Final[frozenset[str]] = frozenset(
    name for rule in AGENT_AUTH_ENV.values() for name in rule.names
)
# meiva:note
# Environment-carried names that may never be emitted by the closed builder: every allowlisted
# credential, every external CLI ambient-auth/config-dir override, and the retired cluster secret
# still present on old hosts/plists.
FORBIDDEN_ENV_NAMES: Final[frozenset[str]] = (
    frozenset(CREDENTIAL_NAMES) | _AUTH_ENV_NAMES | frozenset({"MEIVA_CLUSTER_SECRET"})
)


# ── Launch fact declarations ─────────────────────────────────────────────────

_INTEGER_FACT = FactKind.INTEGER
_PATH_FACT = FactKind.PATH
_PATH_LIST_FACT = FactKind.PATH_LIST
_TOOL_FACTS = (
    LaunchFact(AGENT_ID_ENV, _INTEGER_FACT, required=False),
    LaunchFact(HOST_SDK_SOCKET_ENV, _PATH_FACT, required=False),
    LaunchFact(CHROME_MCP_SOCKET_ENV, _PATH_FACT, required=False),
    LaunchFact(COMPUTER_MCP_SOCKET_ENV, _PATH_FACT, required=False),
    LaunchFact(MEIVA_PYTHON_ENV, _PATH_FACT, required=False),
    LaunchFact(MEIVA_PYTHON_EXECUTABLE_ENV, _PATH_FACT, required=False),
)
_AGY_RUNTIME_FACTS = (
    LaunchFact("MEIVA_AGY_GEN_ID", required=False),
    LaunchFact("ANTIGRAVITY_SERVER_CSRF_TOKEN", required=False),
)


# ── Recipe rows ──────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ProcessRecipe:
    """One row of the closed process-environment table.

    The row is the extension point for process-lifecycle columns: the later lifecycle PR adds
    fields here with defaults (grace, stop target, signal policy, ...) without changing the shape
    of the environment columns below.
    """

    os_keys: frozenset[str]
    path_mode: PathMode
    launch_facts: tuple[LaunchFact, ...] = ()
    host_home_env: str | None = None
    meiva_home_env: str | None = None
    credential_source: CredentialSourceKind = CredentialSourceKind.NONE
    # Per-harness ambient-auth/config-dir handling for external CLI and probe rows.
    agent_auth_env: Mapping[str, AgentAuthEnv] = field(default=_EMPTY_AUTH_ENV)
    fixed_env: tuple[tuple[str, str], ...] = ()

    def facts_from_environment(self, environ: Mapping[str, str]) -> dict[str, str]:
        """Select the declared facts from an existing launch environment."""
        return {
            fact.name: environ[fact.name] for fact in self.launch_facts if environ.get(fact.name)
        }


_BASE = BASE_OS_KEYS
_EXTERNAL = EXTERNAL_OS_KEYS

_DEPLOY_CHILD_RECIPE = ProcessRecipe(
    os_keys=_BASE,
    path_mode=PathMode.UNCHANGED,
    launch_facts=(
        LaunchFact("PYTHONPATH", _PATH_LIST_FACT, required=False),
        LaunchFact("UV_CACHE_DIR", _PATH_FACT, required=False),
        LaunchFact("UV_PROJECT_ENVIRONMENT", _PATH_FACT, required=False),
        LaunchFact("NODE_ENV", required=False),
        LaunchFact("NEXT_TELEMETRY_DISABLED", required=False),
        LaunchFact(GATEWAY_URL_ENV, required=False),
        LaunchFact("MEIVA_TURBOPACK_ROOT", _PATH_FACT, required=False),
        LaunchFact("NEXT_PUBLIC_GATEWAY_PORT", FactKind.OPTIONAL_PORT, required=False),
        LaunchFact("GIT_ALTERNATE_OBJECT_DIRECTORIES", _PATH_LIST_FACT, required=False),
        LaunchFact("GIT_INDEX_FILE", _PATH_FACT, required=False),
        LaunchFact("GIT_AUTHOR_NAME", required=False),
        LaunchFact("GIT_AUTHOR_EMAIL", required=False),
        LaunchFact("GIT_AUTHOR_DATE", required=False),
        LaunchFact("GIT_COMMITTER_NAME", required=False),
        LaunchFact("GIT_COMMITTER_EMAIL", required=False),
        LaunchFact("GIT_COMMITTER_DATE", required=False),
    ),
    host_home_env=HOST_HOME_ENV,
    meiva_home_env=MEIVA_HOME_ENV,
)

_EXTERNAL_PROBE_RECIPE = ProcessRecipe(
    os_keys=_EXTERNAL,
    path_mode=PathMode.HARNESS_CHILD,
    host_home_env=HOST_HOME_ENV,
    meiva_home_env=MEIVA_HOME_ENV,
    agent_auth_env=AGENT_AUTH_ENV,
)

_BASE_RECIPE = ProcessRecipe(
    os_keys=_BASE,
    path_mode=PathMode.UNCHANGED,
    host_home_env=HOST_HOME_ENV,
    meiva_home_env=MEIVA_HOME_ENV,
)

PROCESS_RECIPES: Final[Mapping[_process_lifecycle.ProcessKind, ProcessRecipe]] = MappingProxyType(
    {
        _process_lifecycle.ProcessKind.HOST: ProcessRecipe(
            os_keys=_EXTERNAL,
            path_mode=PathMode.UNCHANGED,
            launch_facts=(LaunchFact(HOST_NAME_ENV),),
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
            credential_source=CredentialSourceKind.HOST_FILE,
        ),
        _process_lifecycle.ProcessKind.DEPLOY: ProcessRecipe(
            os_keys=_BASE,
            path_mode=PathMode.UNCHANGED,
            launch_facts=(LaunchFact("PYTHONPATH", _PATH_LIST_FACT),),
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
        ),
        _process_lifecycle.ProcessKind.DEPLOY_CHILD: _DEPLOY_CHILD_RECIPE,
        _process_lifecycle.ProcessKind.DEPLOY_DETACHED: _DEPLOY_CHILD_RECIPE,
        _process_lifecycle.ProcessKind.MEIVA_HARNESS: ProcessRecipe(
            os_keys=_BASE,
            path_mode=PathMode.UNCHANGED,
            launch_facts=(
                LaunchFact(HOST_NAME_ENV),
                LaunchFact("TZ"),
                LaunchFact(HOST_SDK_SOCKET_ENV, _PATH_FACT, required=False),
            ),
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
            credential_source=CredentialSourceKind.HOST_FILE,
        ),
        _process_lifecycle.ProcessKind.EXEC_CHILD: ProcessRecipe(
            os_keys=_BASE | frozenset({"VIRTUAL_ENV"}),
            path_mode=PathMode.UNCHANGED,
            launch_facts=(
                LaunchFact(AGENT_ID_ENV, _INTEGER_FACT, required=False),
                LaunchFact("MEIVA_PROCESS_PROFILE"),
                LaunchFact("MEIVA_EXEC_REQUEST_FILE", _PATH_FACT),
                LaunchFact("MEIVA_EXEC_RESULT_FILE", _PATH_FACT),
                LaunchFact(HOST_SDK_SOCKET_ENV, _PATH_FACT, required=False),
            ),
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
            credential_source=CredentialSourceKind.HOST_FILE,
        ),
        _process_lifecycle.ProcessKind.SDK_PROCESS: ProcessRecipe(
            os_keys=_EXTERNAL,
            path_mode=PathMode.UNCHANGED,
            launch_facts=_TOOL_FACTS,
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
            credential_source=CredentialSourceKind.HOST_FILE,
        ),
        _process_lifecycle.ProcessKind.EXTERNAL_CLI: ProcessRecipe(
            os_keys=_EXTERNAL,
            path_mode=PathMode.HARNESS_CHILD,
            launch_facts=(*_TOOL_FACTS, *_AGY_RUNTIME_FACTS),
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
            agent_auth_env=AGENT_AUTH_ENV,
        ),
        _process_lifecycle.ProcessKind.EXTERNAL_PROBE: _EXTERNAL_PROBE_RECIPE,
        _process_lifecycle.ProcessKind.SCHEDULE_JOB: ProcessRecipe(
            os_keys=_EXTERNAL,
            path_mode=PathMode.HARNESS_CHILD,
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
        ),
        _process_lifecycle.ProcessKind.SCHEDULE: ProcessRecipe(
            os_keys=_EXTERNAL,
            path_mode=PathMode.UNCHANGED,
            launch_facts=(
                LaunchFact(HOST_NAME_ENV),
                LaunchFact("TZ"),
                LaunchFact(HOST_SCHEDULE_SDK_SOCKET_ENV, _PATH_FACT),
                LaunchFact("PYTHONPATH", _PATH_LIST_FACT),
                LaunchFact(SCHEDULE_ID_ENV, _INTEGER_FACT),
                LaunchFact(SCHEDULED_FOR_ENV),
            ),
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
            credential_source=CredentialSourceKind.HOST_FILE,
        ),
        _process_lifecycle.ProcessKind.AGENT_SHELL: ProcessRecipe(
            os_keys=_BASE,
            path_mode=PathMode.HARNESS_CHILD,
            launch_facts=(
                *_TOOL_FACTS,
                LaunchFact("TERM", required=False),
                LaunchFact("VIRTUAL_ENV", _PATH_FACT, required=False),
            ),
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
            credential_source=CredentialSourceKind.HOST_FILE,
            fixed_env=(("TERM", "xterm-256color"),),
        ),
        _process_lifecycle.ProcessKind.WEB: ProcessRecipe(
            os_keys=_BASE,
            path_mode=PathMode.UNIT,
            launch_facts=(
                LaunchFact(GATEWAY_URL_ENV),
                LaunchFact("MEIVA_WEB_RELEASE", required=False),
            ),
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
            fixed_env=(("NODE_ENV", "production"), ("NEXT_TELEMETRY_DISABLED", "1")),
        ),
        _process_lifecycle.ProcessKind.SIDECAR: ProcessRecipe(
            os_keys=_BASE,
            path_mode=PathMode.UNIT,
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
        ),
        _process_lifecycle.ProcessKind.PERMISSIONS_HELPER: ProcessRecipe(
            os_keys=_BASE,
            path_mode=PathMode.UNIT,
            launch_facts=(
                LaunchFact("MEIVA_PERMISSIONS_HELPER_SOCKET", _PATH_FACT),
                LaunchFact("MEIVA_PERMISSIONS_HELPER_RUN_DIR", _PATH_FACT),
            ),
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
        ),
        _process_lifecycle.ProcessKind.MCP_DAEMON: ProcessRecipe(
            os_keys=_BASE,
            path_mode=PathMode.UNCHANGED,
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
            credential_source=CredentialSourceKind.HOST_FILE,
        ),
        _process_lifecycle.ProcessKind.MCP_WRAPPER: ProcessRecipe(
            os_keys=_BASE,
            path_mode=PathMode.UNCHANGED,
            launch_facts=_TOOL_FACTS,
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
        ),
        _process_lifecycle.ProcessKind.HELPER_CHILD: _BASE_RECIPE,
        _process_lifecycle.ProcessKind.MCP_CHILD: ProcessRecipe(
            os_keys=_BASE | {"SHELL", "TERM"},
            path_mode=PathMode.UNCHANGED,
            launch_facts=(LaunchFact("CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS", required=False),),
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
        ),
        _process_lifecycle.ProcessKind.EXTERNAL_BRIDGE: ProcessRecipe(
            os_keys=_BASE,
            path_mode=PathMode.UNIT,
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
            fixed_env=(("PYTHONUNBUFFERED", "1"),),
        ),
        _process_lifecycle.ProcessKind.TOOL: ProcessRecipe(
            os_keys=_BASE | frozenset({"VIRTUAL_ENV"}),
            path_mode=PathMode.UNCHANGED,
            launch_facts=_TOOL_FACTS,
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
            credential_source=CredentialSourceKind.HOST_FILE,
        ),
        _process_lifecycle.ProcessKind.CHROME: _BASE_RECIPE,
        _process_lifecycle.ProcessKind.BROWSER_COMPANION: _BASE_RECIPE,
        _process_lifecycle.ProcessKind.SSH_TUNNEL: ProcessRecipe(
            os_keys=_BASE | {"SSH_AUTH_SOCK"},
            path_mode=PathMode.UNCHANGED,
            host_home_env=HOST_HOME_ENV,
            meiva_home_env=MEIVA_HOME_ENV,
        ),
        _process_lifecycle.ProcessKind.DESKTOP: ProcessRecipe(
            os_keys=_BASE,
            path_mode=PathMode.UNCHANGED,
            host_home_env=HOST_HOME_ENV,
            credential_source=CredentialSourceKind.HOST_FILE,
        ),
    }
)

_SIDECAR_CREDENTIALS: Final[Mapping[_process_lifecycle.SidecarKind, CredentialSourceKind]] = (
    MappingProxyType(
        {
            _process_lifecycle.SidecarKind.EMBEDDINGGEMMA: CredentialSourceKind.ARGV_PATH,
            _process_lifecycle.SidecarKind.MEMORY_INDEXER: CredentialSourceKind.ARGV_PATH,
            _process_lifecycle.SidecarKind.MEMORY_SEARCH: CredentialSourceKind.ARGV_PATH,
        }
    )
)


# ── Validation helpers ───────────────────────────────────────────────────────


def _require_absolute(name: str, path: Path) -> Path:
    if not isinstance(path, Path) or not path.is_absolute():
        raise ValueError(f"process environment {name} must be an absolute path, got {path!r}")
    return path


def _normalized_fact(fact: LaunchFact, raw: object) -> str:
    if not isinstance(raw, str):
        raise TypeError(f"launch fact {fact.name} must be a string")
    if fact.fact_kind is FactKind.OPTIONAL_PORT and raw == "":
        return raw
    value = raw.strip()
    if not value:
        raise ValueError(f"launch fact {fact.name} must not be blank")
    if fact.fact_kind is FactKind.PATH:
        if not Path(value).is_absolute():
            raise ValueError(f"launch fact {fact.name} must be an absolute path, got {raw!r}")
    elif fact.fact_kind is FactKind.PATH_LIST:
        entries = value.split(os.pathsep)
        if any(not Path(entry).is_absolute() for entry in entries):
            raise ValueError(
                f"launch fact {fact.name} must be a list of absolute paths, got {raw!r}"
            )
    elif fact.fact_kind in (FactKind.INTEGER, FactKind.OPTIONAL_PORT) and not (
        value.isascii() and value.isdigit()
    ):
        raise ValueError(f"launch fact {fact.name} must be an integer, got {raw!r}")
    return value


def _resolve_harness(harness: object, *, required: bool) -> AgentAuthEnv | None:
    if harness is None:
        if required:
            raise ValueError("external CLI/probe recipes require an external harness")
        return None
    if not isinstance(harness, str):
        raise TypeError(f"unknown harness: {harness!r}")
    rule = AGENT_AUTH_ENV.get(harness)
    if rule is None:
        raise ValueError(f"unknown external harness: {harness!r}")
    return rule


def _external_harness_rule(harness: object) -> AgentAuthEnv:
    rule = _resolve_harness(harness, required=True)
    if rule is None:
        raise ValueError("external CLI/probe recipes require an external harness")
    return rule


def _recipe_for(
    kind: _process_lifecycle.ProcessKind | str, *, harness: object, sidecar: object
) -> tuple[ProcessRecipe, AgentAuthEnv | None]:
    if isinstance(kind, _process_lifecycle.ProcessKind):
        resolved = kind
    else:
        try:
            resolved = _process_lifecycle.ProcessKind(kind)
        except ValueError:
            raise ValueError(f"unknown process kind: {kind!r}") from None
    recipe = PROCESS_RECIPES[resolved]
    external = resolved in (
        _process_lifecycle.ProcessKind.EXTERNAL_CLI,
        _process_lifecycle.ProcessKind.EXTERNAL_PROBE,
    )
    rule = _resolve_harness(harness, required=external)
    if not external and harness is not None:
        raise ValueError(
            f"harness applies only to external CLI/probe recipes, not {resolved.value}"
        )
    if resolved is _process_lifecycle.ProcessKind.SIDECAR:
        if not isinstance(sidecar, _process_lifecycle.SidecarKind):
            raise ValueError(f"sidecar recipe requires a known sidecar kind, got {sidecar!r}")
        overrides = _SIDECAR_CREDENTIALS.get(sidecar)
        if overrides is not None:
            recipe = ProcessRecipe(
                os_keys=recipe.os_keys,
                path_mode=recipe.path_mode,
                launch_facts=recipe.launch_facts,
                host_home_env=recipe.host_home_env,
                meiva_home_env=recipe.meiva_home_env,
                credential_source=overrides,
                agent_auth_env=recipe.agent_auth_env,
                fixed_env=recipe.fixed_env,
            )
    elif sidecar is not None:
        raise ValueError(f"sidecar applies only to the sidecar recipe, not {resolved.value}")
    return recipe, rule


def _path_value(
    kind: _process_lifecycle.ProcessKind,
    mode: PathMode,
    environ: Mapping[str, str],
    user_home: Path,
) -> str | None:
    inherited = environ.get("PATH")
    if mode is PathMode.UNCHANGED:
        return inherited if inherited and inherited.strip() else None
    if mode is PathMode.HARNESS_CHILD:
        return harness_child_path(path_env=inherited, home=user_home)
    leading = tuple(
        entry for entry in (inherited or "").split(os.pathsep) if entry and entry.strip()
    )
    return harness_unit_path(
        leading=leading, home=user_home, what=f"{kind.value} process environment"
    )


# ── Builder contract ─────────────────────────────────────────────────────────


def process_environment(
    kind: _process_lifecycle.ProcessKind,
    *,
    environ: Mapping[str, str],
    homes: ProcessHomes,
    launch_facts: Mapping[str, str] | None = None,
    harness: str | None = None,
    sidecar: _process_lifecycle.SidecarKind | None = None,
) -> dict[str, str]:
    """Build the closed environment for one process kind.

    Copies only the row's OS keys and fixed values from the launcher, sets HOME from the validated
    account home, injects the separate host/Meiva-home fields the row coordinates, and validates
    every declared launch fact. Unknown kinds/harnesses/sidecars/facts, blank or non-absolute
    facts, and any credential-named result raise ValueError.
    """
    recipe, _rule = _recipe_for(kind, harness=harness, sidecar=sidecar)
    return _assemble(
        kind,
        recipe,
        environ=environ,
        homes=homes,
        launch_facts=launch_facts,
    )


def _validated_launch_facts(
    kind: _process_lifecycle.ProcessKind,
    recipe: ProcessRecipe,
    launch_facts: Mapping[str, str] | None,
) -> dict[str, str]:
    facts = {} if launch_facts is None else dict(launch_facts)
    declared = {fact.name: fact for fact in recipe.launch_facts}
    unknown = sorted(set(facts) - set(declared))
    if unknown:
        raise ValueError(f"unknown launch fact(s) for {kind.value}: {unknown}")
    for name, fact in declared.items():
        if fact.required and name not in facts:
            raise ValueError(f"missing required launch fact {name} for {kind.value}")
    return {name: _normalized_fact(declared[name], raw) for name, raw in facts.items()}


def _environment_base(
    kind: _process_lifecycle.ProcessKind,
    recipe: ProcessRecipe,
    environ: Mapping[str, str],
    homes: ProcessHomes,
) -> dict[str, str]:
    user_home = _require_absolute("user_home", homes.user_home)
    host_home = _require_absolute("host_home", homes.host_home)
    meiva_home = _require_absolute("meiva_home", homes.meiva_home)
    environment: dict[str, str] = {}
    for name in sorted(recipe.os_keys):
        value = environ.get(name)
        if value is not None and value.strip():
            environment[name] = value
    for name, value in recipe.fixed_env:
        environment[name] = value
    path_value = _path_value(kind, recipe.path_mode, environ, user_home)
    if path_value is not None:
        environment["PATH"] = path_value
    environment["HOME"] = str(user_home)
    if recipe.host_home_env is not None:
        environment[recipe.host_home_env] = str(host_home)
    if recipe.meiva_home_env is not None:
        environment[recipe.meiva_home_env] = str(meiva_home)
    return environment


def _assemble(
    kind: _process_lifecycle.ProcessKind,
    recipe: ProcessRecipe,
    *,
    environ: Mapping[str, str],
    homes: ProcessHomes,
    launch_facts: Mapping[str, str] | None,
) -> dict[str, str]:
    facts = _validated_launch_facts(kind, recipe, launch_facts)
    if kind is _process_lifecycle.ProcessKind.AGENT_SHELL:
        environ = {"LANG": "en_US.UTF-8", **environ}
        executable = facts.get(MEIVA_PYTHON_EXECUTABLE_ENV)
        if executable is not None:
            environ["PATH"] = os.pathsep.join(
                (str(Path(executable).parent), environ.get("PATH", ""))
            )
    environment = _environment_base(kind, recipe, environ, homes)
    environment.update(facts)
    forbidden = set(environment) & FORBIDDEN_ENV_NAMES
    if forbidden:
        raise ValueError(f"process environment for {kind.value} cannot carry {sorted(forbidden)}")
    return environment


def external_cli_base_environment(
    *,
    environ: Mapping[str, str],
    homes: ProcessHomes,
    launch_facts: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The shared auth-variable-free EXTERNAL_CLI environment for one host.

    A host builds this once and derives every session's and probe's closed environment from it; the
    command still has to pass the exact harness to build one because the per-harness
    `agent_auth_env` table is part of the recipe. This helper exists so a host can hold one shared
    OS/home view for all external CLIs and probes while the auth closure stays per harness.
    """
    recipe = PROCESS_RECIPES[_process_lifecycle.ProcessKind.EXTERNAL_CLI]
    return _assemble(
        _process_lifecycle.ProcessKind.EXTERNAL_CLI,
        recipe,
        environ=environ,
        homes=homes,
        launch_facts=launch_facts,
    )


def with_launch_facts(
    kind: _process_lifecycle.ProcessKind,
    environment: Mapping[str, str],
    launch_facts: Mapping[str, str],
    *,
    harness: str | None = None,
    sidecar: _process_lifecycle.SidecarKind | None = None,
) -> dict[str, str]:
    """Add already-declared launch facts to a table-built environment.

    Used for per-call envelope facts (exec child request/result paths, runtime markers) where the
    launcher has a base environment built earlier; every fact is validated against the kind's
    recipe and no credential name can be introduced.
    """
    recipe, _rule = _recipe_for(kind, harness=harness, sidecar=sidecar)
    declared = {fact.name: fact for fact in recipe.launch_facts}
    result = dict(environment)
    forbidden = set(result) & FORBIDDEN_ENV_NAMES
    if forbidden:
        raise ValueError(f"launch fact environment for {kind.value} carries {sorted(forbidden)}")
    for name, raw in launch_facts.items():
        fact = declared.get(name)
        if fact is None:
            raise ValueError(f"unknown launch fact {name!r} for {kind.value}")
        result[name] = _normalized_fact(fact, raw)
    return result


def closed_cli_environment(
    harness: str,
    *,
    parent: Mapping[str, str],
    recipe: Mapping[str, str],
) -> dict[str, str]:
    """Close a built EXTERNAL_CLI/EXTERNAL_PROBE recipe against the live parent environment.

    Claude's SDK spawns the CLI with `{**os.environ, **options.env}`, so every parent key outside
    the recipe is emitted as a blank entry; its own auth/config variables are always blank. Codex
    and Antigravity receive an explicit child environment and read presence as set, so their
    auth/config variables are removed. In every case no host credential value can survive.
    """
    rule = _external_harness_rule(harness)
    result = dict(recipe)
    if rule.closes_parent:
        for name in parent:
            if name not in result and name not in rule.blank and name not in rule.remove:
                result[name] = ""
    for name in rule.blank:
        result[name] = ""
    for name in rule.remove:
        _ = result.pop(name, None)
    # The closure may add only empty blanks for parent keys; any non-empty credential value is a bug
    # in the recipe/closure boundary and fails fast.
    leaked = sorted(name for name in FORBIDDEN_ENV_NAMES if result.get(name, "") != "")
    if leaked:
        raise ValueError(
            f"closed CLI environment for {harness} carries credential values: {leaked}"
        )
    return result


def probe_environment(
    harness: str,
    *,
    environ: Mapping[str, str],
    homes: ProcessHomes,
) -> dict[str, str]:
    """Build and close one external probe's environment from the launcher's environment."""
    recipe = process_environment(
        _process_lifecycle.ProcessKind.EXTERNAL_PROBE,
        environ=environ,
        homes=homes,
        launch_facts={},
        harness=harness,
    )
    return closed_cli_environment(harness, parent=environ, recipe=recipe)


def agent_auth_env_names(harness: str) -> tuple[str, ...]:
    """The ambient-auth/config-dir names for one external CLI (for log redaction etc.)."""
    return _external_harness_rule(harness).names
