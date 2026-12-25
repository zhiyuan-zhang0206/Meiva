# meiva:note
# The pure process-lifecycle owner: the closed ProcessKind/SidecarKind vocabulary, lifecycle
# columns for every process row, launchd unit policy, fd-limit policy and deploy tool timeout
# constants. Effect helpers that execute these plans live in `base/host/env/lifecycle.py`.
# meiva:link meiva_meta_harness/host/env/docs/registry.md

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from base.native_process.stop_timing import (
    NO_STOP_REQUEST_GRACE_S,
    STOP_BROWSER_COMPANION_GRACE_S,
    STOP_DEFAULT_GRACE_S,
    STOP_MCP_CLOSE_GRACE_S,
    STOP_REQUEST_GRACE_S,
    STOP_SCHEDULE_GRACE_S,
    STOP_SHORT_GRACE_S,
    STOP_TOOL_GRACE_S,
    STOP_UNIT_GRACE_S,
)

__all__ = [
    "DEPLOY_GIT_TIMEOUT_S",
    "DEPLOY_PREFLIGHT_TIMEOUT_S",
    "DEPLOY_TIMEOUTS",
    "DEPLOY_UV_PNPM_TIMEOUT_S",
    "EXTERNAL_HARNESSES",
    "INTERACTIVE_UNIT_KEYS",
    "PROCESS_LIFECYCLES",
    "SERVICE_UNIT_LIFECYCLE",
    "WORKLOAD_NICE",
    "DeployOperation",
    "FdLimit",
    "Group",
    "Lifecycle",
    "ProcessKind",
    "SidecarKind",
    "SpawnPlan",
    "StopPlan",
    "StopReason",
    "StopRequest",
    "StopSpec",
    "StopTarget",
    "TimeoutPolicy",
    "UnitPolicy",
    "deploy_timeout_s",
    "fd_limit",
    "lifecycle_for",
    "spawn_plan",
    "stop_plan",
    "unit_lifecycle",
]


class ProcessKind(StrEnum):
    HOST = "host"
    DEPLOY = "deploy"
    DEPLOY_CHILD = "deploy_child"
    MEIVA_HARNESS = "meiva_harness"
    EXEC_CHILD = "exec_child"
    SDK_PROCESS = "sdk_process"
    EXTERNAL_CLI = "external_cli"
    EXTERNAL_PROBE = "external_probe"
    SCHEDULE = "schedule"
    SCHEDULE_JOB = "schedule_job"
    AGENT_SHELL = "agent_shell"
    WEB = "web"
    SIDECAR = "sidecar"
    PERMISSIONS_HELPER = "permissions_helper"
    HELPER_CHILD = "helper_child"
    MCP_WRAPPER = "mcp_wrapper"
    MCP_CHILD = "mcp_child"
    CHROME = "chrome"
    BROWSER_COMPANION = "browser_companion"
    TOOL = "tool"
    SHELL_COMMAND = "shell_command"
    DESKTOP = "desktop"


class SidecarKind(StrEnum):
    BROWSER = "browser"
    COMPUTER_MCP = "computer-mcp"
    MCP_DAEMON = "mcp-daemon"
    PTY_SESSIONS = "pty-sessions"
    MEMORY_INDEXER = "memory-indexer"
    MEMORY_SEARCH = "memory-search"


# The external harnesses the environment recipes and probe/schedule-job rows are parameterized by.
EXTERNAL_HARNESSES: Final[tuple[str, ...]] = ("claude_code", "codex", "antigravity")


class Group(StrEnum):
    OWN_SESSION = "own_session"
    OWN_GROUP = "own_group"
    INHERIT = "inherit"
    UNIT_GROUP = "unit_group"
    SDK_OWNED = "sdk_owned"
    PTY_SESSION = "pty_session"
    EXTERNAL = "external"


class StopRequest(StrEnum):
    NONE = "none"
    STDIN_EOF = "stdin_eof"
    SDK_CLOSE = "sdk_close"
    PTY_CLOSE = "pty_close"


class StopTarget(StrEnum):
    GROUP = "group"
    PID = "pid"
    OBSERVED_TREE = "observed_tree"


class StopReason(StrEnum):
    STOP = "stop"
    CANCEL = "cancel"
    TIMEOUT = "timeout"


class FdLimit(StrEnum):
    INHERIT = "inherit"
    DAEMON_FD_LIMIT = "daemon_fd_limit"


class TimeoutPolicy(StrEnum):
    NONE = "none"
    CALLER = "caller"


class UnitPolicy(StrEnum):
    NONE = "none"
    SERVICE = "service"
    DEPLOY = "deploy"
    PERMISSIONS_HELPER = "permissions_helper"


# Per-command deploy ceilings. Detached rollouts survive their invoking shell and use the
# deadlines of their individual stages.
DEPLOY_PREFLIGHT_TIMEOUT_S: Final[float] = 60.0
DEPLOY_GIT_TIMEOUT_S: Final[float] = 300.0
DEPLOY_UV_PNPM_TIMEOUT_S: Final[float] = 1800.0
# Lower scheduling priority for agent workloads so CPU bursts do not starve the Interactive
# control plane (HOST, WEB, sidecars, and probes) under heavy load.
WORKLOAD_NICE: Final[int] = 10
_MAX_NICE = 19
_SIGTERM = 15
_SIGKILL = 9
_SIGINT = 2


class DeployOperation(StrEnum):
    PREFLIGHT = "preflight"
    GIT = "git"
    UV_PNPM = "uv_pnpm"


DEPLOY_TIMEOUTS: Final[Mapping[DeployOperation, float]] = MappingProxyType(
    {
        DeployOperation.PREFLIGHT: DEPLOY_PREFLIGHT_TIMEOUT_S,
        DeployOperation.GIT: DEPLOY_GIT_TIMEOUT_S,
        DeployOperation.UV_PNPM: DEPLOY_UV_PNPM_TIMEOUT_S,
    }
)


def deploy_timeout_s(operation: DeployOperation | str) -> float:
    """The owner ceiling for one deploy operation; unknown operations fail fast."""
    try:
        resolved = (
            operation if isinstance(operation, DeployOperation) else DeployOperation(operation)
        )
    except ValueError:
        raise ValueError(f"unknown deploy operation: {operation!r}") from None
    return DEPLOY_TIMEOUTS[resolved]


def _positive_signal(name: str, value: int | None) -> None:
    if value is not None and (type(value) is not int or value <= 0 or value > 64):
        raise ValueError(f"{name} must be a positive signal number, got {value!r}")


def _non_negative_seconds(name: str, value: float) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or value < 0
    ):
        raise ValueError(f"{name} must be a non-negative finite number of seconds, got {value!r}")


@dataclass(frozen=True, slots=True)
class StopSpec:
    """How one process kind is asked to stop, signalled, escalated and reaped."""

    request: StopRequest = StopRequest.NONE
    request_grace_s: float = NO_STOP_REQUEST_GRACE_S
    signal: int = _SIGTERM
    grace_s: float = STOP_DEFAULT_GRACE_S
    kill_signal: int = _SIGKILL
    kill_wait_s: float = 5.0
    target: StopTarget = StopTarget.GROUP
    cancel_signal: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.request, StopRequest):
            raise ValueError(f"unknown stop request: {self.request!r}")  # noqa: TRY004
        if not isinstance(self.target, StopTarget):
            raise ValueError(f"unknown stop target: {self.target!r}")  # noqa: TRY004
        _non_negative_seconds("request_grace_s", self.request_grace_s)
        _non_negative_seconds("grace_s", self.grace_s)
        _non_negative_seconds("kill_wait_s", self.kill_wait_s)
        _positive_signal("signal", self.signal)
        _positive_signal("kill_signal", self.kill_signal)
        _positive_signal("cancel_signal", self.cancel_signal)


@dataclass(frozen=True, slots=True)
class Lifecycle:
    """One process kind's lifecycle columns; every row's values are explicit and unambiguous."""

    group: Group
    stop: StopSpec
    timeout: TimeoutPolicy = TimeoutPolicy.CALLER
    fd_limit: FdLimit = FdLimit.INHERIT
    unit_policy: UnitPolicy = UnitPolicy.NONE
    nice: int | None = None

    def __post_init__(self) -> None:
        _check_field("process group", self.group, Group)
        _check_field("timeout policy", self.timeout, TimeoutPolicy)
        _check_field("fd limit", self.fd_limit, FdLimit)
        _check_field("unit policy", self.unit_policy, UnitPolicy)
        _check_nice(self.nice)
        _validate_lifecycle_rules(self)


def _check_nice(value: int | None) -> None:
    if value is not None and (type(value) is not int or value < 0 or value > _MAX_NICE):
        raise ValueError(f"nice must be None or an integer in 0..{_MAX_NICE}, got {value!r}")


def _check_field(name: str, value: object, expected: type[StrEnum]) -> None:
    if not isinstance(value, expected):
        raise ValueError(f"unknown {name}: {value!r}")  # noqa: TRY004


def _validate_lifecycle_rules(lifecycle: Lifecycle) -> None:
    shares_group = lifecycle.group in (Group.INHERIT, Group.UNIT_GROUP)
    if shares_group and lifecycle.stop.target is StopTarget.GROUP:
        raise ValueError(
            f"{lifecycle.group.value} processes share a parent/unit group and may not stop the group"
        )


@dataclass(frozen=True, slots=True)
class SpawnPlan:
    """The spawn columns of one kind: session and group ownership come only from the table."""

    kind: ProcessKind
    lifecycle: Lifecycle
    start_new_session: bool
    own_group: bool

    @property
    def group(self) -> Group:
        return self.lifecycle.group

    @property
    def fd_limit(self) -> FdLimit:
        return self.lifecycle.fd_limit

    @property
    def timeout(self) -> TimeoutPolicy:
        return self.lifecycle.timeout

    @property
    def nice(self) -> int | None:
        return self.lifecycle.nice


@dataclass(frozen=True, slots=True)
class StopPlan:
    """The effective stop columns for a kind and reason (cancel may choose another signal)."""

    kind: ProcessKind
    reason: StopReason
    request: StopRequest
    request_grace_s: float
    signal: int
    grace_s: float
    kill_signal: int
    kill_wait_s: float
    target: StopTarget


@dataclass(frozen=True, slots=True)
class _Options:
    timeout: TimeoutPolicy = TimeoutPolicy.CALLER
    fd_limit: FdLimit = FdLimit.INHERIT
    unit_policy: UnitPolicy = UnitPolicy.NONE
    nice: int | None = None


_DEFAULT_OPTIONS = _Options()
_WORKLOAD_OPTIONS = _Options(nice=WORKLOAD_NICE)


def _stop(
    signal_number: int = _SIGTERM,
    grace_s: float = STOP_DEFAULT_GRACE_S,
    target: StopTarget = StopTarget.PID,
) -> StopSpec:
    return StopSpec(signal=signal_number, grace_s=grace_s, target=target)


def _lifecycle(
    group: Group,
    stop: StopSpec,
    options: _Options = _DEFAULT_OPTIONS,
) -> Lifecycle:
    return Lifecycle(
        group=group,
        stop=stop,
        timeout=options.timeout,
        fd_limit=options.fd_limit,
        unit_policy=options.unit_policy,
        nice=options.nice,
    )


def _unit(
    *,
    fd_limit: FdLimit = FdLimit.INHERIT,
    unit_policy: UnitPolicy = UnitPolicy.SERVICE,
) -> Lifecycle:
    return _lifecycle(
        Group.UNIT_GROUP,
        _stop(_SIGTERM, STOP_UNIT_GRACE_S, StopTarget.PID),
        _Options(
            fd_limit=fd_limit,
            unit_policy=unit_policy,
        ),
    )


_EXTERNAL_KINDS: Final[frozenset[ProcessKind]] = frozenset(
    {ProcessKind.EXTERNAL_CLI, ProcessKind.EXTERNAL_PROBE}
)


def _external_cli(harness: str) -> Lifecycle:
    if harness == "claude_code":
        return _lifecycle(
            Group.SDK_OWNED,
            replace(
                _stop(_SIGTERM, STOP_DEFAULT_GRACE_S, StopTarget.OBSERVED_TREE),
                request=StopRequest.SDK_CLOSE,
                request_grace_s=STOP_REQUEST_GRACE_S,
            ),
            _WORKLOAD_OPTIONS,
        )
    if harness == "codex":
        return _lifecycle(
            Group.INHERIT,
            replace(
                _stop(_SIGTERM, STOP_DEFAULT_GRACE_S, StopTarget.OBSERVED_TREE),
                request=StopRequest.STDIN_EOF,
                request_grace_s=STOP_REQUEST_GRACE_S,
            ),
            _WORKLOAD_OPTIONS,
        )
    return _lifecycle(
        Group.OWN_SESSION,
        replace(
            _stop(_SIGTERM, STOP_DEFAULT_GRACE_S, StopTarget.GROUP),
            request=StopRequest.STDIN_EOF,
            request_grace_s=STOP_REQUEST_GRACE_S,
        ),
        _WORKLOAD_OPTIONS,
    )


def _probe() -> Lifecycle:
    return _lifecycle(
        Group.OWN_SESSION,
        _stop(_SIGTERM, STOP_SHORT_GRACE_S, StopTarget.GROUP),
    )


def _schedule_job() -> Lifecycle:
    return _lifecycle(
        Group.INHERIT,
        _stop(_SIGTERM, STOP_SHORT_GRACE_S, StopTarget.OBSERVED_TREE),
        _WORKLOAD_OPTIONS,
    )


def _sidecar(sidecar: SidecarKind) -> Lifecycle:
    fd_limit = FdLimit.DAEMON_FD_LIMIT if sidecar is SidecarKind.PTY_SESSIONS else FdLimit.INHERIT
    return _unit(fd_limit=fd_limit)


def _normalized_table() -> dict[tuple[ProcessKind, str | None], Lifecycle]:
    rows: dict[tuple[ProcessKind, str | None], Lifecycle] = {
        (ProcessKind.HOST, None): _unit(fd_limit=FdLimit.DAEMON_FD_LIMIT),
        (ProcessKind.DEPLOY, None): _unit(unit_policy=UnitPolicy.DEPLOY),
        (ProcessKind.DEPLOY_CHILD, None): _lifecycle(
            Group.INHERIT,
            _stop(_SIGTERM, STOP_DEFAULT_GRACE_S, StopTarget.OBSERVED_TREE),
        ),
        (ProcessKind.MEIVA_HARNESS, None): _lifecycle(
            Group.INHERIT,
            replace(
                _stop(_SIGTERM, STOP_SHORT_GRACE_S, StopTarget.OBSERVED_TREE),
                request=StopRequest.STDIN_EOF,
                request_grace_s=STOP_REQUEST_GRACE_S,
            ),
            _WORKLOAD_OPTIONS,
        ),
        (ProcessKind.EXEC_CHILD, None): _lifecycle(
            Group.OWN_SESSION,
            replace(
                _stop(_SIGTERM, STOP_SHORT_GRACE_S, StopTarget.GROUP),
                cancel_signal=_SIGINT,
            ),
            _WORKLOAD_OPTIONS,
        ),
        (ProcessKind.SDK_PROCESS, None): _lifecycle(
            Group.INHERIT,
            _stop(_SIGTERM, STOP_DEFAULT_GRACE_S, StopTarget.PID),
        ),
        (ProcessKind.SCHEDULE_JOB, None): _schedule_job(),
        (ProcessKind.SCHEDULE, None): _lifecycle(
            Group.OWN_SESSION,
            _stop(_SIGKILL, STOP_SCHEDULE_GRACE_S, StopTarget.GROUP),
            _WORKLOAD_OPTIONS,
        ),
        (ProcessKind.AGENT_SHELL, None): _lifecycle(
            Group.PTY_SESSION,
            replace(
                _stop(_SIGTERM, STOP_DEFAULT_GRACE_S, StopTarget.GROUP),
                request=StopRequest.PTY_CLOSE,
                kill_wait_s=3.0,
            ),
            _WORKLOAD_OPTIONS,
        ),
        (ProcessKind.WEB, None): _unit(),
        (ProcessKind.PERMISSIONS_HELPER, None): _unit(unit_policy=UnitPolicy.PERMISSIONS_HELPER),
        (ProcessKind.HELPER_CHILD, None): _lifecycle(
            Group.OWN_SESSION,
            _stop(_SIGTERM, STOP_SHORT_GRACE_S, StopTarget.GROUP),
        ),
        (ProcessKind.MCP_WRAPPER, None): _lifecycle(
            Group.INHERIT,
            _stop(_SIGTERM, STOP_DEFAULT_GRACE_S, StopTarget.PID),
        ),
        (ProcessKind.MCP_CHILD, None): _lifecycle(
            Group.SDK_OWNED,
            replace(
                _stop(_SIGTERM, STOP_DEFAULT_GRACE_S, StopTarget.GROUP),
                request=StopRequest.SDK_CLOSE,
                request_grace_s=STOP_MCP_CLOSE_GRACE_S,
            ),
        ),
        (ProcessKind.CHROME, None): _lifecycle(
            Group.OWN_SESSION,
            _stop(_SIGTERM, STOP_TOOL_GRACE_S, StopTarget.OBSERVED_TREE),
        ),
        (ProcessKind.BROWSER_COMPANION, None): _lifecycle(
            Group.UNIT_GROUP,
            _stop(_SIGTERM, STOP_BROWSER_COMPANION_GRACE_S, StopTarget.PID),
        ),
        (ProcessKind.TOOL, None): _lifecycle(
            Group.INHERIT,
            _stop(_SIGTERM, STOP_TOOL_GRACE_S, StopTarget.OBSERVED_TREE),
        ),
        (ProcessKind.SHELL_COMMAND, None): _lifecycle(
            Group.OWN_GROUP,
            _stop(_SIGTERM, STOP_TOOL_GRACE_S, StopTarget.GROUP),
            _WORKLOAD_OPTIONS,
        ),
        (ProcessKind.DESKTOP, None): _lifecycle(
            Group.EXTERNAL,
            _stop(_SIGTERM, STOP_DEFAULT_GRACE_S, StopTarget.PID),
        ),
    }
    rows.update(
        {
            (ProcessKind.EXTERNAL_CLI, harness): _external_cli(harness)
            for harness in EXTERNAL_HARNESSES
        }
    )
    rows.update({(ProcessKind.EXTERNAL_PROBE, harness): _probe() for harness in EXTERNAL_HARNESSES})
    rows.update(
        {(ProcessKind.SIDECAR, sidecar.value): _sidecar(sidecar) for sidecar in SidecarKind}
    )
    return rows


PROCESS_LIFECYCLES: Final[MappingProxyType[tuple[ProcessKind, str | None], Lifecycle]] = (
    MappingProxyType(_normalized_table())
)


def _expected_keys() -> set[tuple[ProcessKind, str | None]]:
    expected: set[tuple[ProcessKind, str | None]] = set()
    for kind in ProcessKind:
        if kind in _EXTERNAL_KINDS:
            expected.update((kind, harness) for harness in EXTERNAL_HARNESSES)
        elif kind is ProcessKind.SIDECAR:
            expected.update((kind, sidecar.value) for sidecar in SidecarKind)
        else:
            expected.add((kind, None))
    return expected


if set(PROCESS_LIFECYCLES) != _expected_keys():
    missing = sorted(str(key) for key in _expected_keys() - set(PROCESS_LIFECYCLES))
    extra = sorted(str(key) for key in set(PROCESS_LIFECYCLES) - _expected_keys())
    raise RuntimeError(f"process lifecycle table mismatch: missing={missing}, extra={extra}")


def _kind_of(kind: ProcessKind | str) -> ProcessKind:
    if isinstance(kind, ProcessKind):
        return kind
    try:
        return ProcessKind(kind)
    except ValueError:
        raise ValueError(f"unknown process kind: {kind!r}") from None


def _variant_of(kind: ProcessKind, *, harness: object, sidecar: object) -> str | None:
    if kind in _EXTERNAL_KINDS:
        if harness is None:
            raise ValueError(f"{kind.value} requires an external harness")
        if not isinstance(harness, str):
            raise TypeError(f"unknown external harness: {harness!r}")
        if harness not in EXTERNAL_HARNESSES:
            raise ValueError(f"unknown external harness: {harness!r}")
        if sidecar is not None:
            raise ValueError(f"sidecar applies only to the sidecar recipe, not {kind.value}")
        return harness
    if kind is ProcessKind.SIDECAR:
        if not isinstance(sidecar, SidecarKind):
            raise ValueError(f"sidecar recipe requires a known sidecar kind, got {sidecar!r}")
        if harness is not None:
            raise ValueError(
                f"harness applies only to external CLI/probe recipes, not {kind.value}"
            )
        return sidecar.value
    if harness is not None:
        raise ValueError(f"harness applies only to external CLI/probe recipes, not {kind.value}")
    if sidecar is not None:
        raise ValueError(f"sidecar applies only to the sidecar recipe, not {kind.value}")
    return None


def lifecycle_for(
    kind: ProcessKind | str,
    *,
    harness: str | None = None,
    sidecar: SidecarKind | None = None,
) -> Lifecycle:
    resolved = _kind_of(kind)
    variant = _variant_of(resolved, harness=harness, sidecar=sidecar)
    try:
        return PROCESS_LIFECYCLES[(resolved, variant)]
    except KeyError:
        raise ValueError(
            f"no process lifecycle row for {resolved.value} variant {variant!r}"
        ) from None


def spawn_plan(
    kind: ProcessKind | str,
    *,
    harness: str | None = None,
    sidecar: SidecarKind | None = None,
) -> SpawnPlan:
    """The spawn plan for one process kind.

    Only OWN_SESSION asks the OS for a new session, and only OWN_GROUP for a new group in the
    launcher's session.
    """
    resolved = _kind_of(kind)
    lifecycle = lifecycle_for(resolved, harness=harness, sidecar=sidecar)
    return SpawnPlan(
        kind=resolved,
        lifecycle=lifecycle,
        start_new_session=lifecycle.group is Group.OWN_SESSION,
        own_group=lifecycle.group is Group.OWN_GROUP,
    )


def stop_plan(
    kind: ProcessKind | str,
    reason: StopReason | str = StopReason.STOP,
    *,
    harness: str | None = None,
    sidecar: SidecarKind | None = None,
) -> StopPlan:
    """The effective stop plan for a kind and reason; cancel may swap the stop signal."""
    resolved = _kind_of(kind)
    try:
        resolved_reason = reason if isinstance(reason, StopReason) else StopReason(reason)
    except ValueError:
        raise ValueError(f"unknown stop reason: {reason!r}") from None
    lifecycle = lifecycle_for(resolved, harness=harness, sidecar=sidecar)
    stop = lifecycle.stop
    signal_number = (
        stop.cancel_signal
        if resolved_reason is StopReason.CANCEL and stop.cancel_signal is not None
        else stop.signal
    )
    return StopPlan(
        kind=resolved,
        reason=resolved_reason,
        request=stop.request,
        request_grace_s=stop.request_grace_s,
        signal=signal_number,
        grace_s=stop.grace_s,
        kill_signal=stop.kill_signal,
        kill_wait_s=stop.kill_wait_s,
        target=stop.target,
    )


def fd_limit(
    kind: ProcessKind | str,
    *,
    harness: str | None = None,
    sidecar: SidecarKind | None = None,
) -> FdLimit:
    """The open-file soft-limit policy: only HOST and pty-sessions ask for 10240 today."""
    return lifecycle_for(kind, harness=harness, sidecar=sidecar).fd_limit


SERVICE_UNIT_LIFECYCLE: Final[Mapping[str, object]] = MappingProxyType(
    {"KeepAlive": True, "RunAtLoad": True, "ThrottleInterval": 5, "ExitTimeOut": 30}
)


# For jobs that answer the user directly: without a ProcessType macOS throttles a job's CPU and
# I/O. The processes such a job starts inherit it.
INTERACTIVE_UNIT_KEYS: Final[Mapping[str, object]] = MappingProxyType(
    {"ProcessType": "Interactive"}
)


def unit_lifecycle(
    kind: ProcessKind | str,
    *,
    harness: str | None = None,
    sidecar: SidecarKind | None = None,
) -> dict[str, object]:
    """The canonical LaunchAgent lifecycle keys for one unit kind."""
    resolved = _kind_of(kind)
    policy = lifecycle_for(resolved, harness=harness, sidecar=sidecar).unit_policy
    if policy is UnitPolicy.SERVICE:
        answers_user = resolved in (ProcessKind.HOST, ProcessKind.WEB)
        return {**SERVICE_UNIT_LIFECYCLE, **(INTERACTIVE_UNIT_KEYS if answers_user else {})}
    if policy is UnitPolicy.DEPLOY:
        return {"KeepAlive": False, "RunAtLoad": True}
    if policy is UnitPolicy.PERMISSIONS_HELPER:
        return {"RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}}
    raise ValueError(f"{resolved.value} is not a launchd unit kind")
