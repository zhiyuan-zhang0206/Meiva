"""Cross-process data contract for the agent gateway: status enum + exceptions + error-wire protocol.

This module only defines types, no impl — agent process and gateway
communicate over HTTP; both ends must see the same definitions of
status / exception / wire-level reason.

- Impl (spawn / resurrection / fork-checkpoint copy) lives in
  `ops/agents/__init__.py`; gateway routes and local ops call it.
- On the agent process side, the SDK (`meiva.agents.*`) uniformly goes
  through HTTP to call gateway routes — no longer imports impl from
  this module, only imports types + exceptions to catch.

Error wire protocol:
- Gateway side catches `MeivaAgentError` subclasses -> response body
  `{"detail": str(exc), "reason": exc.reason}` + `exc.http_status`
- SDK side parses the response's `reason` field -> looks up
  `EXCEPTION_BY_REASON` to reconstruct the same exception type and
  raises to the caller (preserving the original message)
- `reason` is the wire string contract; a new error = new enum value +
  new exception class; both ends sync by importing. `tests/
  test_agent_error_wire_equivalence.py` parametrizes
  EXCEPTION_BY_REASON.values() to lock the end-to-end loop.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import ClassVar, Literal, Protocol


class AgentStatus(StrEnum):
    RUNNING = "running"
    IDLING = "idling"
    TERMINATED = "terminated"


class DefaultModelSource(StrEnum):
    CLUSTER = "cluster"
    CONFIG = "config"


class LivenessState(StrEnum):
    """Observed reachability, separate from agent lifecycle intent."""

    ONLINE = "online"
    OFFLINE = "offline"
    UNKNOWN = "unknown"


# meiva:note
# The runtime loop an agent runs on, fixed for the agent's whole life: `meiva` is
# the built-in runtime, the others run the loop on an external CLI. The model is a
# separate choice, `spawn(harness=...)` picks it, a fork keeps its source's, and
# `harness_availability()` reports what this machine can run.
# meiva:link base/agents/docs/harness/harness.md
class Harness(StrEnum):
    MEIVA = "meiva"
    CLAUDE_CODE = "claude_code"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"


# meiva:note
# Whether a harness's timeline is read from the CLI's own record file on demand rather than
# from native checkpoints. Every external harness (`claude_code`, `codex`, `antigravity`)
# reads from its CLI record; one owner answers for the gateway and runner read operations.
# meiva:link docs/decisions/agents/graph/2026-11-13-timeline-read-from-the-record.md
def reads_timeline_from_record(harness: str) -> bool:
    return harness in (Harness.CLAUDE_CODE.value, Harness.CODEX.value, Harness.ANTIGRAVITY.value)


# meiva:note
# How a harness bills the work it runs, as the user states it (2026-10-20): a
# subscription pays nothing per token, so a per-million-token price is not the
# cost of choosing it; an API harness is metered, so its rates are the decision.
# The frontend hides rates for `subscription` harnesses and shows them for `api`
# ones. Per harness, not per model: the same model costs differently depending on
# which loop runs it.
# meiva:link base/agents/docs/harness/harness.md
class HarnessBilling(StrEnum):
    API = "api"
    SUBSCRIPTION = "subscription"


HARNESS_BILLING: dict[Harness, HarnessBilling] = {
    Harness.MEIVA: HarnessBilling.API,
    Harness.CLAUDE_CODE: HarnessBilling.SUBSCRIPTION,
    Harness.CODEX: HarnessBilling.SUBSCRIPTION,
    Harness.ANTIGRAVITY: HarnessBilling.SUBSCRIPTION,
}
if set(HARNESS_BILLING) != set(Harness):
    raise RuntimeError(
        "harnesses without a billing answer: "
        f"{sorted(item.value for item in set(Harness) - set(HARNESS_BILLING))}"
    )

# meiva:note
# The harness names that bill by subscription, in the order the billing table declares them. A
# `llm_usage` row names the loop that ran the call in its `source`, so this tuple is what tells a
# subscription call from a metered one — one owner for the vocabulary the cost split and the
# ops dashboard both read.
# meiva:link base/agents/docs/harness/harness.md
SUBSCRIPTION_HARNESSES: tuple[str, ...] = tuple(
    harness.value
    for harness, billing in HARNESS_BILLING.items()
    if billing is HarnessBilling.SUBSCRIPTION
)


# meiva:note
# The billing mode of one `llm_usage.source`. A subscription harness pays nothing per token; every
# other source — the native loop, compaction, `web.fetch`, `understand`, a decision model, a batch
# or embedding caller — is metered API work, and an absent source is the native loop's own call.
# meiva:link base/agents/docs/harness/harness.md
def harness_billing_of_source(source: str | None) -> HarnessBilling:
    if source is None:
        return HarnessBilling.API
    try:
        harness = Harness(source)
    except ValueError:
        return HarnessBilling.API
    return HARNESS_BILLING[harness]


# meiva:note
# Return the parent agent id if spawner is 'agent:<positive-int>', else None.
def parse_spawner_agent_id(spawner: str | None) -> int | None:
    if not spawner or not spawner.startswith("agent:"):
        return None
    id_str = spawner.removeprefix("agent:")
    return int(id_str) if id_str.isdigit() and int(id_str) > 0 else None


# meiva:note
# Return True when a spawner starting with 'agent:' does not name a positive int.
def is_spawner_agent_id_malformed(spawner: str) -> bool:
    if not spawner.startswith("agent:"):
        return False
    return parse_spawner_agent_id(spawner) is None


# meiva:note
# A harness enters this set when a launcher that can start a session on it
# exists. Until then the runner refuses to wake a row born on it: recording an
# intent the platform cannot honour would make the stored value a claim about a
# runtime loop that is not actually running. Every external harness is here
# because the graph routes its turns to `harness_turn`, whose bridge opens an
# adapter session; removing a value retires its launcher and leaves rows born on
# it inert, which is the rollback.
# meiva:link base/agents/docs/harness/harness.md
LAUNCHABLE_HARNESSES: frozenset[Harness] = frozenset(
    (
        Harness.MEIVA,
        Harness.CLAUDE_CODE,
        Harness.CODEX,
        Harness.ANTIGRAVITY,
    )
)

DEFAULT_HARNESS = Harness.MEIVA


def coerce_harness(value: object) -> Harness:
    if value is None:
        return DEFAULT_HARNESS
    if isinstance(value, Harness):
        return value
    if isinstance(value, str):
        try:
            return Harness(value)
        except ValueError:
            legal = ", ".join(harness.value for harness in Harness)
            raise ValueError(f"unknown harness {value!r}; legal values: {legal}") from None
    legal = ", ".join(harness.value for harness in Harness)
    raise ValueError(f"unknown harness {value!r}; legal values: {legal}")


# meiva:note
# What a local probe can prove about one harness on one machine: `available` is
# installed and signed in, `unavailable` is missing or not signed in, and
# `unknown` is installed with a sign-in state this process cannot read — reported
# as unknown rather than guessed in either direction.
# meiva:link base/agents/docs/harness/harness.md
HarnessStatus = Literal["available", "unavailable", "unknown"]


# meiva:note
# One model option and its reasoning-effort ladder as reported live by an
# external harness CLI probe. `reasoning_effort_options` is empty when the CLI
# model accepts no effort control (`reasoning_effort_default` is then `None`).
# meiva:link base/agents/docs/harness/harness-models.md
@dataclass(frozen=True)
class ProbedHarnessModel:
    id: str
    reasoning_effort_options: tuple[str, ...] = ()
    reasoning_effort_default: str | None = None

    def __str__(self) -> str:
        if not self.reasoning_effort_options:
            return self.id
        levels = "/".join(self.reasoning_effort_options)
        default = (
            f", default={self.reasoning_effort_default}" if self.reasoning_effort_default else ""
        )
        return f"{self.id} ({levels}{default})"


class TerminationSource(StrEnum):
    """WHO/WHAT wrote `agents_meta.status='terminated'` — stamped by EVERY code path
    that writes it, so a corpse always records how it died.

    Meaningful only while status='terminated'; cleared to NULL on the
    terminated -> idling resurrect transition, so the mark is per-death.

    The write sites embed these as SQL literals (a terminated-write stamps status
    and source in ONE statement, so the pair can never come apart); this enum is
    the value-set source of truth, locked to the column's CHECK by
    `tests/contracts/test_db_check_enum_sync.py` and to the literals by
    `scripts/lint/termination_source.py`.
    """

    # meiva:note
    # Intentional — a terminate command ended the life: the user's will (force-kill, or a
    # terminate that found the pid already dead) and every terminate command the hosted
    # runtime applies, a self-terminate (`source='self'`) included
    # (`agent/ownership/hosted.py`).
    USER = "user"
    # meiva:note
    # Historical only — no code writes it now. It was the agent's own graceful
    # process-exit finalize (`mark_agent_exited_op`, retired); a self-terminate is
    # applied by `agent/ownership/hosted.py` like any terminate command and stamps
    # USER, whatever the command's source. Old rows keep it, so the column CHECK and
    # this enum still admit it; nothing may start writing it again.
    EXIT = "exit"
    # meiva:note
    # Involuntary — a restarter corpse reaper found a dead pid / stale unclaimed idling
    # row (OOM/SIGKILL/crash leaves no finally to run).
    REAPER = "reaper"
    # Involuntary — a launch that never confirmed: the launcher's confirm poll timed
    # out, or the child's own early-boot gates rejected the
    # boot before claiming its row (`agent/_starting.py` — schema mismatch or
    # placement mismatch). Both are "the wake never came up".
    LAUNCH_CONFIRM = "launch-confirm"
    # A framework-detected inconsistency in the row's OWN state killed it — not a
    # death anyone requested and not a launch that can be retried. No code writes
    # it now; historical rows keep it. The row's history is corrupt: ops inspects,
    # then resurrects by hand.
    INTEGRITY = "integrity"


class TerminateResult(StrEnum):
    ENQUEUED = "enqueued"
    ALREADY_TERMINATED = "already_terminated"


class ShellKillMode(StrEnum):
    """The home runner's verdict for killing one agent-owned shell session."""

    KILLED = "killed"
    ABSENT = "absent"


class ShellSessionKillTiming(StrEnum):
    """When a terminate request applies its shell-session cleanup."""

    NOW = "now"
    AT_EXIT = "at_exit"


class RestartResult(StrEnum):
    ENQUEUED = "enqueued"
    ALREADY_TERMINATED = "already_terminated"


class InterruptResult(StrEnum):
    INTERRUPTED = "interrupted"
    NOT_RUNNING = "not_running"


class ResurrectResult(StrEnum):
    SPAWNED = "spawned"
    ALREADY_ALIVE = "already_alive"


class ErrorReason(StrEnum):
    """Error identifiers on the SDK <-> Gateway HTTP wire.

    The response body's `reason` field uses these values; SDK looks up
    EXCEPTION_BY_REASON to reconstruct the matching exception type and
    raise to the caller. New wire errors must simultaneously add an
    enum value + an MeivaAgentError subclass.

    **Not all ResurrectError / ForkError subclasses go on the wire** —
    `ResurrectAlreadyAlive` is caught locally by the resurrect
    endpoint and turned into an idempotent 200 + `status='already_alive'`;
    the SDK returns `ResurrectResult.ALREADY_ALIVE` from that status string
    (it never raises the exception) and does not take the reason channel.
    So it is not an MeivaAgentError subclass and is not in this enum.
    """

    AGENT_NOT_FOUND = "agent_not_found"
    FORK_SOURCE_EMPTY = "fork_source_empty"
    FORK_CHECKPOINT_NOT_FOUND = "fork_checkpoint_not_found"
    MACHINE_NOT_REGISTERED = "machine_not_registered"
    SPAWN_TARGET_NOT_AGENT_RUNNER = "spawn_target_not_agent_runner"
    MACHINE_PAUSED = "machine_paused"
    CROSS_MACHINE_GATEWAY_UNAVAILABLE = "cross_machine_gateway_unavailable"
    AGENT_LAUNCH_FAILED = "agent_launch_failed"
    INDEXER_UNAVAILABLE = "indexer_unavailable"
    CHANNEL_NOT_CONFIGURED = "channel_not_configured"
    INVALID_MODEL_CONFIG = "invalid_model_config"
    FORK_CONFIG_CHANGE_NOT_ALLOWED = "fork_config_change_not_allowed"
    FORK_HARNESS_MISMATCH = "fork_harness_mismatch"
    HARNESS_NOT_LAUNCHABLE = "harness_not_launchable"


class MeivaAgentError(Exception):
    """Root of **wire-encoded** agent gateway errors — the
    gateway uses one `@app.exception_handler(MeivaAgentError)` to map to
    an HTTP response, and the SDK looks up `EXCEPTION_BY_REASON` to
    reconstruct.

    Concrete subclasses must set `reason: ClassVar[ErrorReason]` +
    `http_status: ClassVar[int]`. Marker parent classes like
    `ResurrectError` / `ForkError` are not subclasses — they mark
    catch groups and do not carry wire fields (concrete subclasses use
    multiple inheritance to inherit marker + MeivaAgentError together).

    `__init_subclass__` enforces ClassVars at class-declaration time; the
    literal `EXCEPTION_BY_REASON` table at the module end lists every
    subclass, and the import-time check below fails when a subclass or an
    `ErrorReason` is missing from it.
    """

    reason: ClassVar[ErrorReason]
    http_status: ClassVar[int]

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        # `reason` / `http_status` are wire contracts; if a subclass
        # forgets to set them = the wire protocol has a hole. Fail at
        # import time, do not wait until first raise to AttributeError.
        # Use `cls.__dict__` rather than `hasattr` to prevent "subclass
        # inherits a parent ClassVar placeholder declaration" from
        # being misjudged as already set.
        if "reason" not in cls.__dict__:
            raise TypeError(
                f"{cls.__name__} inheriting MeivaAgentError must set `reason: ClassVar[ErrorReason]`"
            )
        if "http_status" not in cls.__dict__:
            raise TypeError(
                f"{cls.__name__} inheriting MeivaAgentError must set `http_status: ClassVar[int]`"
            )


# Wire note: AgentNotFound is wire-encoded and re-exported as `meiva.agents.AgentNotFound`.
# ResurrectAlreadyAlive is NOT wire-encoded — the resurrect endpoint locally turns
# it into an idempotent 200 status='already_alive'. The dedicated resurrect endpoint
# (POST /api/agents/{id}/resurrect) is retained — the frontend button + SDK use it;
# auto-resurrect in the chat-delivery path additionally covers the "no message" case.
class ResurrectError(Exception): ...


class ForkError(Exception):
    """Marker parent class for exceptions `spawn(fork_from=...)` may
    raise — for broad catch.

    Concrete subclasses: `ForkSourceEmpty` (source has no forkable checkpoint or provider session) /
    `ForkCheckpointNotFound` (explicit checkpoint id does not exist on
    source) / `ForkConfigChangeNotAllowed` (fork tried to change the
    source's config beyond skill additions). All wire-encoded. The SDK
    re-exports as `meiva.agents.X`.
    """


class AgentNotFound(ResurrectError, MeivaAgentError):  # noqa: N818 — style consistent with FileNotFoundError
    reason = ErrorReason.AGENT_NOT_FOUND
    http_status = 404


# Not an MeivaAgentError subclass — the resurrect endpoint catches locally and
# returns 200 {"status":"already_alive"} (idempotent UX); the SDK client maps
# that string to ResurrectResult.ALREADY_ALIVE (it never raises this exception),
# so the path never takes the wire reason / handler.
class ResurrectAlreadyAlive(ResurrectError): ...  # noqa: N818


class ForkSourceEmpty(ForkError, MeivaAgentError):  # noqa: N818 — style consistent with ENOENT
    """The source has no usable checkpoint or External session available to fork."""

    reason = ErrorReason.FORK_SOURCE_EMPTY
    http_status = 409


class ForkCheckpointNotFound(ForkError, MeivaAgentError):  # noqa: N818
    """The `fork_checkpoint` id does not exist on the source agent —
    typo / already cleaned / crossed agents. The SDK's internal
    resolve-latest does not trigger this; only manual ckpt id does.
    """

    reason = ErrorReason.FORK_CHECKPOINT_NOT_FOUND
    http_status = 409


class ForkConfigChangeNotAllowed(ForkError, MeivaAgentError):  # noqa: N818 — state description, same style as AgentNotFound
    """A fork may not change the source agent's config.

    A fork runs the source agent's effective config so the inherited
    context keeps its cached prefix. The only sanctioned change is
    ADDING skills to `skills_to_inject_into_system_prompt` /
    `skills_to_expand_at_start` (loaded at the context tail). Everything
    else — model, effort, removals — is rejected here; change the fork
    after it exists via restart(config_overlay=...) instead.
    """

    reason = ErrorReason.FORK_CONFIG_CHANGE_NOT_ALLOWED
    http_status = 400


# meiva:note
# A fork may not change the harness it runs on or fork an external harness: it
# continues a native meiva agent's identity. Asking to fork an external harness
# or onto an external harness is refused here rather than silently accepted.
# meiva:link base/agents/docs/harness/harness.md
class ForkHarnessMismatch(ForkError, MeivaAgentError, ValueError):  # noqa: N818
    reason = ErrorReason.FORK_HARNESS_MISMATCH
    http_status = 400


# meiva:note
# A harness no launcher can start refuses the birth itself: the row would record
# a runtime loop that can never run, so the agent could not run until someone
# switched it onto another loop. Raising before the row
# exists is what keeps every stored value a claim about a loop that can start.
# meiva:link base/agents/docs/harness/harness.md
class HarnessNotLaunchable(MeivaAgentError):  # noqa: N818
    reason = ErrorReason.HARNESS_NOT_LAUNCHABLE
    http_status = 400


class GatewayUnavailable(Exception):  # noqa: N818 — state description, no Error suffix, same style as AgentNotFound
    """SDK-only: gateway HTTP unreachable (connect / read / pool /
    write timeout, connection refused, DNS failure, protocol error,
    etc.).

    Meiva is localhost-only; gateway is a hard dependency of the agent
    gateway and must be up before spawn / resurrect /
    send_message. This does not go into
    `EXCEPTION_BY_REASON` — it never appears in a gateway response
    body (the response never arrives). SDK `gateway_client` raises
    this to the caller on the `httpx.TransportError` family (general
    network-layer failure); the agent decides whether to retry / exit.
    """


class MachineNotRegistered(MeivaAgentError):  # noqa: N818 — state description, same style as AgentNotFound
    """During cross-machine spawn the target machine has not registered
    itself yet, or the machine name is misspelled.

    Gateway-side `gateway/agents.py:spawn_agent` raises when
    `base/cluster/machines.py:lookup` finds no row; propagated to the SDK
    via the wire protocol.
    """

    reason = ErrorReason.MACHINE_NOT_REGISTERED
    http_status = 404


class SpawnTargetNotAgentRunner(MeivaAgentError):  # noqa: N818 — state description, same style as AgentNotFound
    """The spawn target machine is registered but does not carry the
    agent-runner capability, so it cannot run agents (e.g. a gateway-only
    host).

    Pass a machine that runs agents — see `meiva.agents.list_machines()`.
    """

    reason = ErrorReason.SPAWN_TARGET_NOT_AGENT_RUNNER
    http_status = 400


class MachinePaused(MeivaAgentError):  # noqa: N818 — state description, same style as AgentNotFound
    """The spawn target machine is registered but is currently PAUSED
    (`meiva cluster pause` — operator-set latch, migration 20260814T182039):
    it is temporarily pulled out of the cluster (e.g. the owner is away for a
    week and disconnected it), so its ops server may be unreachable and its
    agents have been terminated.

    Resume it first (`meiva cluster resume <name>` on the gateway), then spawn.
    """

    reason = ErrorReason.MACHINE_PAUSED
    http_status = 409


# Cluster routing (multihost): SDK calls from an agent-runner target the
# gateway directly (no local gateway on agent-runner); transport-layer
# unreachability surfaces as CrossMachineGatewayUnavailable. IndexerUnavailable
# is the gateway *backend* (gemini embedding / memory-search service) being truly unreachable.
# Kept as a comment, not docstring — the docstring renders into every agent's
# SDK docs, where this cross-machine routing note would be noise.
class IndexerUnavailable(MeivaAgentError):  # noqa: N818
    """The semantic-search backend is unreachable; the notes themselves
    are still readable as plain files."""

    reason = ErrorReason.INDEXER_UNAVAILABLE
    http_status = 503


class ChannelNotConfigured(MeivaAgentError):  # noqa: N818 — state description, no Error suffix, same style as AgentNotFound
    """The push channel is not configured or its backend is unavailable.

    Decide for yourself whether to fall back to another notification path.
    """

    reason = ErrorReason.CHANNEL_NOT_CONFIGURED
    http_status = 503


class CrossMachineGatewayUnavailable(MeivaAgentError):  # noqa: N818
    """A cross-machine work-row dispatch could not complete — the target
    machine's runner did not pick up the row within the timeout, or the
    target machine reported an unrecognized failure.

    Pairs with `GatewayUnavailable` (SDK -> gateway HTTP unreachable);
    this one is wire-encoded because the gateway is still
    alive and can return a normal response to the SDK. The SDK reconstructs
    this exception for the caller, clearly distinguishing from "the
    gateway itself is unreachable" (one cluster node down vs the entire
    gateway down).
    """

    reason = ErrorReason.CROSS_MACHINE_GATEWAY_UNAVAILABLE
    http_status = 502


class AgentLaunchFailed(MeivaAgentError):  # noqa: N818
    """A committed agent exists but its runner launch was not acknowledged.

    Retry by `agent_id` through `retry_launch_path`; never retry the create POST.
    The state is the gateway's latest read, or `unknown` if that read failed.
    """

    reason = ErrorReason.AGENT_LAUNCH_FAILED
    http_status = 502

    def __init__(
        self,
        detail: str,
        *,
        agent_id: int | None = None,
        state: dict[str, object] | None = None,
        retry_launch_path: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.agent_id = agent_id
        self.state = state
        self.retry_launch_path = retry_launch_path


class InvalidModelConfig(MeivaAgentError):  # noqa: N818 — state description, same style as AgentNotFound
    """The model config (llm_model) in the spawn request or cluster defaults
    is invalid — model name unknown or its provider's API key is not configured.

    Set the required key in ~/.meiva/.env or override llm_model in the spawn
    config to a model whose provider key is available.
    """

    reason = ErrorReason.INVALID_MODEL_CONFIG
    http_status = 400


# Reverse lookup table from wire reason -> exception class; used by
# SDK `raise_from_response`. A new wire error = add an enum value + an
# MeivaAgentError subclass with the two ClassVars + one row here; the check
# below fails at import time when a row, a subclass or an enum value is missing.
# gateway/http/middleware/tests/test_agent_error_wire_equivalence.py parametrizes this dict to
# lock the end-to-end loop.
EXCEPTION_BY_REASON: dict[ErrorReason, type[MeivaAgentError]] = {
    ErrorReason.AGENT_NOT_FOUND: AgentNotFound,
    ErrorReason.FORK_SOURCE_EMPTY: ForkSourceEmpty,
    ErrorReason.FORK_CHECKPOINT_NOT_FOUND: ForkCheckpointNotFound,
    ErrorReason.MACHINE_NOT_REGISTERED: MachineNotRegistered,
    ErrorReason.SPAWN_TARGET_NOT_AGENT_RUNNER: SpawnTargetNotAgentRunner,
    ErrorReason.MACHINE_PAUSED: MachinePaused,
    ErrorReason.CROSS_MACHINE_GATEWAY_UNAVAILABLE: CrossMachineGatewayUnavailable,
    ErrorReason.AGENT_LAUNCH_FAILED: AgentLaunchFailed,
    ErrorReason.INDEXER_UNAVAILABLE: IndexerUnavailable,
    ErrorReason.CHANNEL_NOT_CONFIGURED: ChannelNotConfigured,
    ErrorReason.INVALID_MODEL_CONFIG: InvalidModelConfig,
    ErrorReason.FORK_CONFIG_CHANGE_NOT_ALLOWED: ForkConfigChangeNotAllowed,
    ErrorReason.FORK_HARNESS_MISMATCH: ForkHarnessMismatch,
    ErrorReason.HARNESS_NOT_LAUNCHABLE: HarnessNotLaunchable,
}


def _wire_subclasses(root: type[MeivaAgentError]) -> set[type[MeivaAgentError]]:
    found: set[type[MeivaAgentError]] = set()
    for sub in root.__subclasses__():
        found.add(sub)
        found |= _wire_subclasses(sub)
    return found


# Completeness check: the table must cover every ErrorReason and every
# MeivaAgentError subclass, each under its own reason. Otherwise "enum added
# but class missing" / "class added but row missing" — wire protocol has a
# hole; fail at import time. Use raise (not assert) because ruff S101 +
# python -O strips asserts; this contract check must run in prod too.
if (
    set(EXCEPTION_BY_REASON) != set(ErrorReason)
    or any(reason is not cls.reason for reason, cls in EXCEPTION_BY_REASON.items())
    or set(EXCEPTION_BY_REASON.values()) != _wire_subclasses(MeivaAgentError)
):
    raise RuntimeError(
        f"ErrorReason, MeivaAgentError subclasses and EXCEPTION_BY_REASON are inconsistent — "
        f"reasons without a row: {set(ErrorReason) - set(EXCEPTION_BY_REASON)}; "
        f"rows without a reason: {set(EXCEPTION_BY_REASON) - set(ErrorReason)}; "
        f"subclasses without a row: "
        f"{_wire_subclasses(MeivaAgentError) - set(EXCEPTION_BY_REASON.values())}"
    )


Category = Literal["audit", "telemetry", "log"]
Level = Literal["debug", "info", "warning", "error", "critical"]


# meiva:note
# One event in the unified stream — OTel LogRecord semantics (events = logs
# with names), the shape the event stream carries.
@dataclass(frozen=True)
class Event:
    ts: datetime
    trace_id: str | None
    span_id: str | None
    agent_id: int | None
    machine: str
    cluster: str
    process: str
    category: Category
    event_name: str
    level: Level
    source: str
    target_agent_id: int | None
    attributes: dict[str, object] = field(default_factory=dict[str, object])
    deployed_sha: str = ""


# meiva:note
# What a producer of events must offer the emitter: take one event. The pipeline satisfies it; a
# module that cannot import the pipeline (the exec child's cold path) types a producer with it.
class EventSink(Protocol):
    def enqueue(self, event: Event) -> object: ...


# meiva:note
# One call's retained receipt admission, released after its final event.
class SdkCaptureAdmission(Protocol):
    # meiva:note
    # Append an eligible event to this call's original receipt.
    def capture(self, event: Event) -> Event: ...

    def capture_failed(self) -> None:
        """Fence the original receipt after an event could not be captured."""
        ...

    def release(self) -> None:
        """Release admitted work and seal only when its original owner drains."""
        ...


# meiva:note
# Deferred publication of a settled turn's fatal failure diagnostics.
class TurnFailureReport(Protocol):
    def __call__(self) -> Awaitable[None]: ...


# meiva:note
# Scoped checkpoint reader factory bound to one admitted turn's recovery scope.
class ReconstructionScope[SaverT](Protocol):
    def reader(self) -> SaverT: ...


# meiva:note
# Lifecycle of the event publisher owned by one hosted turn invocation.
class DrivenEventPublisher(Protocol):
    def start(self, task_group: asyncio.TaskGroup, /) -> Awaitable[object]: ...

    def aclose(self) -> Awaitable[object]: ...


# meiva:note
# Context surface required by the hosted invocation publisher driver.
class DrivenContext(Protocol):
    @property
    def event_publisher(self) -> DrivenEventPublisher | None: ...


@dataclass(frozen=True, slots=True)
class ResumeState:
    accepted_input_watermark: int
    answered_input_watermark: int = 0

    def __post_init__(self) -> None:
        if not 0 <= self.answered_input_watermark <= self.accepted_input_watermark:
            raise ValueError("runtime watermarks must form an ordered cut")


@dataclass(frozen=True, slots=True)
class SubmissionBatch[T]:
    inputs: tuple[T, ...]
    accepted_input_watermark: int

    def __post_init__(self) -> None:
        if not self.inputs or self.accepted_input_watermark < 0:
            raise ValueError("runtime submission requires inputs and a valid watermark")
